"""共振：五盏灯 + 综合概率 + 市场情绪。

算法借鉴 GitHub 上的 OrangesHuang/Resonance（同频）。它没有开源许可证，这里没拷它的
代码，是照它公开文档和阈值、按本项目的数据重新实现的。跟它不一样的地方：
- 方向因子（逆市护盘、超额收益、指数趋势）拿 ETF 自己跟踪的指数当参照（config 的
  indexes），它是所有 ETF 都拿沪深300 比。对沪深300 那 4 只是一回事
- 涨跌幅一律按前收盘算（它的日线用的是开盘到收盘）
- 盘中量能用本项目"历史同一时点累计成交额中位数"的倍数，不用它的 U 型曲线估算全天量

五盏灯（A 股配色：红 = 风险/出货，绿 = 机会/吸筹，灰 = 不明显）：
  价格位置    60 日高低区间里的位置            ≥70 红，≤40 绿
  份额流向    份额变化映射成 0–100 的概率      ≤30 红，≥65 绿；低位（≤50）流出翻绿（洗盘），
                                              高位（≥70）申购翻红（诱多）
  吸筹/出货   综合概率                          ≤35 红，≥45 绿
  成交额热度  两市成交额 5 日均值的 60 日分位    ≥80 红（过热），≤20 绿（冷清）
  融资杠杆    两市融资余额的 60 日分位          ≥80 红，≤20 绿
同色 ≥3 盏 → 共振：红 = 危险共振，绿 = 机会共振，否则中性。

份额和融资都是 T+1 公布，所以最新一天这两盏常常还是灰的（没数据），第二天补上。
"""

from __future__ import annotations

import math

RED, GREEN, GRAY = "red", "green", "gray"
LIGHTS = [
    ("price", "价格位置"),
    ("share", "份额流向"),
    ("composite", "吸筹/出货"),
    ("turnover", "成交额热度"),
    ("margin", "融资杠杆"),
]

POSITION_WINDOW, POSITION_LOW, POSITION_HIGH = 60, 40.0, 70.0
VOLUME_MA, VOLUME_ACTIVE = 20, 1.5         # 量比 = 当日量 / 20 日均量（含当日）；≥1.5 算放量
SHARE_RED, SHARE_GREEN = 30.0, 65.0
SHARE_LOW_FLIP_PP, SHARE_HIGH_FLIP_PP = 50.0, 70.0
SHARE_WINDOW = 10                          # 份额双基准：当日 vs 昨日、当日 vs 前 10 日均值
COMPOSITE_RED, COMPOSITE_GREEN = 35.0, 45.0
SIGNAL_HIGH, SIGNAL_MID = 70.0, 50.0
PCT_WINDOW, PCT_MIN_PTS, PCT_HIGH, PCT_LOW = 60, 20, 80.0, 20.0
TURNOVER_MA = 5
VERDICT_N = 3

# 综合概率分层门控的参数
GATE_FLOOR, GATE_SPAN = 0.3, 0.7           # 量能置信度：没量时保留 30% 方向偏离，放量再加 70%
GATE_PP_VOL = 20.0                         # 价格位置 × 量能 交互项的最大调节
GATE_AGREE, GATE_CONFLICT = 15.0, 25.0     # 份额跟方向一致加分 / 矛盾扣分（扣得更狠）

# 量比 → 量能概率、份额日变化% → 份额概率：分段线性（端点外取端点值）
VOL_CURVE = [(0, 0), (0.5, 5), (1.0, 17), (1.3, 35), (1.5, 55), (2.0, 80), (3.0, 95),
             (5.0, 98), (10.0, 100)]
SHARE_CURVE = [(-10, 0), (-5, 5), (-1, 15), (0, 30), (1, 45), (3, 65), (5, 80), (10, 95)]


def _interp(x: float, curve: list[tuple[float, float]]) -> float:
    if x <= curve[0][0]:
        return float(curve[0][1])
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return float(curve[-1][1])


def volume_prob(vr: float) -> float:
    return _interp(vr, VOL_CURVE)


def share_prob(delta_pct: float | None) -> float | None:
    return None if delta_pct is None else _interp(delta_pct, SHARE_CURVE)


def share_prob_dual(delta_pct: float | None, shares: float | None,
                    prev: list[float]) -> float | None:
    """当日 vs 昨日、当日 vs 前 10 日均值，两个概率取高的（Resonance 原版做法）。

    效果是不对称的：申购一天就能亮绿灯，赎回要单日和 10 日都是流出才亮红灯。
    连续几天的温和申购（每天 +1%）在"vs 10 日均值"下会被放大成明显信号。
    """
    sp1 = share_prob(delta_pct)
    if sp1 is None or shares is None or len(prev) < 3:
        return sp1
    avg = sum(prev) / len(prev)
    if avg <= 0:
        return sp1
    return max(sp1, share_prob((shares - avg) / avg * 100))


def price_position(highs: list[float], lows: list[float], close: float) -> float | None:
    """收盘价在区间 [最低, 最高] 里的位置，0–100。"""
    if not highs:
        return None
    hi, lo = max(highs), min(lows)
    if hi <= lo:
        return 50.0
    return max(0.0, min(100.0, (close - lo) / (hi - lo) * 100))


def direction_prob(chg: float, idx_chg: float, t5_etf: float, t5_idx: float,
                   pp: float | None) -> float:
    """方向概率 0–100：越高越像有人在托 / 吸筹。四个子因子加权后，高位跟涨打折。

    - 逆市护盘 40%：指数在跌、ETF 还在涨，最像护盘
    - 超额收益 30%：ETF 5 日收益比指数高多少
    - 指数趋势 20%：指数 5 日跌得越多，越可能是底部护盘
    - 基线 10%：常数 35
    """
    low = pp is not None and pp <= 50
    if chg > 0.3 and t5_idx < -1:
        f1 = 95.0
    elif chg > 0 and idx_chg < -0.5:
        f1 = 85.0
    elif chg > 0 and idx_chg > 0.5:
        # 大涨日跟涨：低位、前 5 天还在跌 → 反弹启动；高位跟涨 → 小心冲顶
        f1 = 65.0 if (low and t5_etf < 0) else 35.0
    elif chg < -1 and idx_chg < -1:
        f1 = 10.0
    else:
        f1 = 45.0

    gap = t5_etf - t5_idx
    f2 = next(v for lim, v in ((3, 95), (2, 85), (1.2, 75), (0.6, 60), (-0.6, 40), (-math.inf, 15))
              if gap > lim)
    f3 = next(v for lim, v in ((-4, 95), (-2, 80), (0, 55), (3, 30), (math.inf, 10)) if t5_idx < lim)
    raw = f1 * 0.4 + f2 * 0.3 + f3 * 0.2 + 35 * 0.1

    # 指数大涨日只在高位打折：低位跟着大涨是反弹启动，打折会误杀底部信号
    if not low:
        for lim, k in ((2.0, 0.80), (1.5, 0.85), (1.0, 0.90), (0.5, 0.95)):
            if idx_chg > lim:
                raw *= k
                break
    return raw


def composite_prob(vp: float, dp: float, sp: float | None, pp: float | None) -> float:
    """综合概率：方向定基调，量能定置信度，价格位置和份额做验证。

    1. 基调 = 方向概率偏离 50 的程度
    2. 量能越大，越保留这个偏离；没量时收缩到 30%
    3. 低位放量加分（吸筹证据），高位放量减分（出货证据）
    4. 份额验证，按价格位置区别对待：
       - 申购：越低位越可信，到 50% 位置归零，再往上反而扣分（高位申购像诱多），
         95% 以上扣双倍
       - 低位赎回：当洗盘看，赎回越狠越加分
       - 高位赎回：放大成出货证据
       加分最多 15，扣分最多 25（矛盾比一致更要紧）
    """
    conf = vp / 100
    signal = 50 + (dp - 50) * (GATE_FLOOR + GATE_SPAN * conf)
    if pp is not None:
        signal -= (pp - 50) / 50 * conf * GATE_PP_VOL
    if sp is not None:
        dev = (sp - 50) / 50
        if pp is None:
            scale = 1.0
        elif dev > 0:
            scale = (1 - pp / 50) * (2 if pp >= 95 else 1)
        elif pp <= 50:
            dev, scale = (50 - sp) / 50, (50 - pp) / 50
        else:
            scale = 0.5 + pp / 100
        amp = dev * scale
        signal += amp * (GATE_AGREE if amp > 0 else GATE_CONFLICT)
    return max(0.0, min(100.0, signal))


def trade_direction(pp: float | None, vr: float | None) -> str:
    """放量时看位置：低位放量 = 吸筹，高位放量 = 出货；缩量不判。"""
    if pp is None or vr is None or vr < VOLUME_ACTIVE:
        return "NEUTRAL"
    if pp <= POSITION_LOW:
        return "ACCUMULATE"
    if pp >= POSITION_HIGH:
        return "DISTRIBUTE"
    return "NEUTRAL"


DIRECTION_CN = {"ACCUMULATE": "吸筹", "DISTRIBUTE": "出货", "NEUTRAL": "中性"}


def signal_level(cp: float) -> str:
    return "HIGH" if cp >= SIGNAL_HIGH else "MID" if cp >= SIGNAL_MID else "LOW"


# ---------------------------------------------------------------------------
# 市场情绪：分位
# ---------------------------------------------------------------------------

def pct_rank(window: list[float], cur: float) -> float:
    below = sum(1 for v in window if v < cur)
    equal = sum(1 for v in window if v == cur)
    return (below + 0.5 * equal) / len(window) * 100


def rolling_pct(dates: list[str], values: list[float | None],
                window: int = PCT_WINDOW, min_pts: int = PCT_MIN_PTS) -> dict[str, float]:
    """每天的值在最近 window 个值（含当天）里的分位。"""
    out = {}
    for i, (d, v) in enumerate(zip(dates, values)):
        if v is None:
            continue
        w = [x for x in values[max(0, i - window + 1): i + 1] if x is not None]
        if len(w) >= min_pts:
            out[d] = pct_rank(w, v)
    return out


def market_series(store) -> dict:
    """两市成交额（5 日均值）和融资余额的逐日分位，外加情绪分区。"""
    t_rows = store.conn.execute(
        "SELECT date, sh_amount + sz_amount FROM market_turnover ORDER BY date").fetchall()
    m_rows = store.conn.execute(
        "SELECT date, fin_balance, fin_buy FROM market_margin ORDER BY date").fetchall()

    t_dates = [r[0] for r in t_rows]
    t_vals = [r[1] for r in t_rows]
    t_ma = [sum(t_vals[i - TURNOVER_MA + 1: i + 1]) / TURNOVER_MA if i >= TURNOVER_MA - 1 else None
            for i in range(len(t_vals))]
    tp = rolling_pct(t_dates, t_ma)
    m_dates = [r[0] for r in m_rows]
    mp = rolling_pct(m_dates, [r[1] for r in m_rows])

    turnover = {d: {"amount": v, "ma5": ma} for d, v, ma in zip(t_dates, t_vals, t_ma)}
    margin = {}
    prev = None
    for d, bal, buy in m_rows:
        margin[d] = {"balance": bal, "buy": buy, "net": (bal - prev) if prev else None}
        prev = bal
    return {"tp": tp, "mp": mp, "turnover": turnover, "margin": margin}


def zone(tp: float | None, mp: float | None) -> str | None:
    """情绪分区：两个分位各自 ≥80 记 +1、≤20 记 −1，加起来 ≥1 危险，≤−1 安全。"""
    if tp is None or mp is None:
        return None
    score = sum(1 if p >= PCT_HIGH else -1 if p <= PCT_LOW else 0 for p in (tp, mp))
    return "危险区" if score >= 1 else "安全区" if score <= -1 else "中性区"


# ---------------------------------------------------------------------------
# 五盏灯
# ---------------------------------------------------------------------------

def lights(pp, sp, cp, tp, mp) -> dict[str, str]:
    def band(v, red_at, green_at, high_is_red=True):
        if v is None:
            return GRAY
        if high_is_red:
            return RED if v >= red_at else GREEN if v <= green_at else GRAY
        return RED if v <= red_at else GREEN if v >= green_at else GRAY

    share = band(sp, SHARE_RED, SHARE_GREEN, high_is_red=False)
    if pp is not None:
        if share == RED and pp <= SHARE_LOW_FLIP_PP:
            share = GREEN   # 低位流出：更像洗盘，之后反而多是上涨
        elif share == GREEN and pp >= SHARE_HIGH_FLIP_PP:
            share = RED     # 高位申购：更像诱多 / 接盘
    return {
        "price": band(pp, POSITION_HIGH, POSITION_LOW),
        "share": share,
        "composite": band(cp, COMPOSITE_RED, COMPOSITE_GREEN, high_is_red=False),
        "turnover": band(tp, PCT_HIGH, PCT_LOW),
        "margin": band(mp, PCT_HIGH, PCT_LOW),
    }


def verdict(states: dict[str, str]) -> tuple[int, int, str]:
    red = sum(1 for s in states.values() if s == RED)
    green = sum(1 for s in states.values() if s == GREEN)
    v = "危险共振" if red >= VERDICT_N else "机会共振" if green >= VERDICT_N else "中性"
    return red, green, v


def evidence(day: dict) -> dict[str, str]:
    """每盏灯的判定依据（一句话），网页上鼠标移上去看。"""
    def f(v, nd=1):
        return "-" if v is None else f"{v:.{nd}f}"

    pp, sp, cp = day.get("pp"), day.get("sp"), day.get("cp")
    out = {
        "price": (f"收盘 {f(day.get('close'), 3)} 在近 60 日区间 [{f(day.get('lo60'), 3)}, "
                  f"{f(day.get('hi60'), 3)}] 的 {f(pp)}% 处；≥70 高位（红），≤40 低位（绿）"),
        "share": ("份额数据还没出（交易所 T+1 公布）" if sp is None else
                  f"份额日变化 {f(day.get('share_pct'), 2)}% → 概率 {f(sp, 0)}"
                  f"（跟前 10 日均值比取高的）；≤30 净赎回（红），≥65 净申购（绿）；"
                  f"低位流出翻绿、高位申购翻红，当前位置 {f(pp, 0)}%"),
        "composite": (f"综合概率 {f(cp, 0)}：量比 {f(day.get('vr'), 2)} → 量能 {f(day.get('vp'), 0)}，"
                      f"方向 {f(day.get('dp'), 0)}（当日 {f(day.get('chg'), 2)}%，指数 "
                      f"{f(day.get('idx_chg'), 2)}%，5 日超额 {f(day.get('gap5'), 2)}%）"
                      f"；≤35 出货（红），≥45 吸筹（绿）；{DIRECTION_CN[day.get('td', 'NEUTRAL')]}"),
        "turnover": ("两市成交额数据不足" if day.get("tp") is None else
                     f"两市成交额 5 日均值 {f((day.get('t_ma5') or 0) / 1e8, 0)} 亿，"
                     f"在近 60 日里的 {f(day.get('tp'), 0)}% 分位；≥80 过热（红），≤20 冷清（绿）"),
        "margin": ("融资数据还没出（T+1 公布）" if day.get("mp") is None else
                   f"两市融资余额 {f((day.get('fin_balance') or 0) / 1e8, 0)} 亿，在近 60 日里的 "
                   f"{f(day.get('mp'), 0)}% 分位；≥80 杠杆过热（红），≤20 杠杆低位（绿）"),
    }
    return out


# ---------------------------------------------------------------------------
# 逐日计算
# ---------------------------------------------------------------------------

def _load_daily(store, code: str) -> list[dict]:
    return [
        {"date": d, "open": o, "high": h, "low": lo, "close": c, "volume": v, "amount": a}
        for d, o, h, lo, c, v, a in store.conn.execute(
            "SELECT date, open, high, low, close, volume, amount FROM etf_daily "
            "WHERE code=? AND close > 0 ORDER BY date", (code,))
    ]


def _load_index(store, code: str | None) -> dict[str, float]:
    if not code:
        return {}
    return dict(store.conn.execute(
        "SELECT date, close FROM index_daily WHERE code=? ORDER BY date", (code,)).fetchall())


def compute_etf(cfg, store, code: str, market: dict, share_rows: list[dict] | None = None,
                since: str | None = None) -> list[dict]:
    """一只 ETF 的逐日因子和五盏灯（升序）。since 之前的日子只用来预热窗口。"""
    bars = _load_daily(store, code)
    idx = _load_index(store, cfg.index_of(code))
    shares = {r["date"]: r for r in (share_rows or [])}
    share_dates = sorted(shares)
    share_pos = {d: k for k, d in enumerate(share_dates)}
    out = []
    for i, b in enumerate(bars):
        if i < VOLUME_MA - 1:
            continue
        d = b["date"]
        win = bars[max(0, i - POSITION_WINDOW + 1): i + 1]
        vols = [x["volume"] for x in bars[i - VOLUME_MA + 1: i + 1]]
        ma = sum(vols) / len(vols)
        vr = b["volume"] / ma if ma else None
        hi, lo = max(x["high"] for x in win), min(x["low"] for x in win)
        pp = price_position([hi], [lo], b["close"])
        prev_close = bars[i - 1]["close"]
        chg = (b["close"] / prev_close - 1) * 100
        t5_etf = (b["close"] / bars[i - 4]["close"] - 1) * 100
        i_now, i_prev, i_5 = (idx.get(bars[j]["date"]) for j in (i, i - 1, i - 4))
        if i_now and i_prev and i_5:
            idx_chg = (i_now / i_prev - 1) * 100
            t5_idx = (i_now / i_5 - 1) * 100
        else:
            idx_chg = t5_idx = 0.0  # 没有指数数据时方向因子退化成只看 ETF 自己

        sh = shares.get(d)
        share_pct = sp = None
        if sh and sh.get("d_shares") is not None and sh.get("shares"):
            prev_sh = sh["shares"] - sh["d_shares"]
            if prev_sh > 0:
                share_pct = sh["d_shares"] / prev_sh * 100
                k = share_pos[d]
                prev_list = [shares[x]["shares"] for x in share_dates[max(0, k - SHARE_WINDOW): k]]
                sp = share_prob_dual(share_pct, sh["shares"], prev_list)

        vp = volume_prob(vr or 0)
        dp = direction_prob(chg, idx_chg, t5_etf, t5_idx, pp)
        cp = composite_prob(vp, dp, sp, pp)
        td = trade_direction(pp, vr)
        tp, mp = market["tp"].get(d), market["mp"].get(d)
        if since and d < since:
            continue
        st = lights(pp, sp, cp, tp, mp)
        red, green, v = verdict(st)
        out.append({
            "date": d, "close": b["close"], "open": b["open"], "chg": chg, "vr": vr, "vp": vp,
            "pp": pp, "hi60": hi, "lo60": lo, "idx_chg": idx_chg, "t5_etf": t5_etf, "t5_idx": t5_idx,
            "gap5": t5_etf - t5_idx, "share_pct": share_pct, "sp": sp, "dp": dp, "cp": cp,
            "level": signal_level(cp), "td": td, "tp": tp, "mp": mp,
            "t_ma5": (market["turnover"].get(d) or {}).get("ma5"),
            "fin_balance": (market["margin"].get(d) or {}).get("balance"),
            "states": st, "red": red, "green": green, "verdict": v,
        })
    return out


def compute_all(cfg, store, since: str | None = None) -> dict:
    """全部启用标的的逐日共振，外加市场情绪序列。网页和报告都走这里。"""
    market = market_series(store)
    codes = [e.code for e in cfg.active]
    flows = store.share_flows(codes)
    etfs = {c: compute_etf(cfg, store, c, market, flows.get(c), since) for c in codes}
    return {"market": market, "etfs": etfs}


def intraday_context(cfg, store) -> dict:
    """盘中每轮都要用的"截至昨天"的东西：最近的日线、跟踪指数收盘、昨天那行共振。

    开盘前（换日时）准备一次。盘中库里没有今天的日线（收盘前不写），所以这些正好截至昨天。
    """
    res = compute_all(cfg, store)
    idx_cache: dict[str, dict] = {}
    ctx = {}
    for code, rows in res["etfs"].items():
        ic = cfg.index_of(code)
        if ic not in idx_cache:
            idx_cache[ic] = _load_index(store, ic)
        ctx[code] = {"hist": _load_daily(store, code)[-POSITION_WINDOW:], "idx": ic,
                     "idx_hist": idx_cache[ic], "last": rows[-1] if rows else None}
    return ctx


def intraday(hist: list[dict], idx_hist: dict[str, float], snap: dict, idx_snap: dict | None,
             amount_ratio: float | None, last_day: dict | None) -> dict | None:
    """盘中：拿实时价补上"今天"那根，重算位置、方向、综合概率和溢价。

    hist：截至昨天的日线（升序）；last_day：昨天算好的那行（份额概率、两个分位沿用它，
    都是 T+1 数据，盘中不会变）；amount_ratio：本项目的盘中放量倍数，替代日线量比。
    """
    if snap.get("date"):
        # 正常盘中库里没有今天的日线；万一有（比如收盘后又重建过），别把今天算两遍
        hist = [h for h in hist if h["date"] < snap["date"]]
    if not hist or not snap.get("price") or not snap.get("prev_close"):
        return None
    price = snap["price"]
    win = hist[-(POSITION_WINDOW - 1):]
    highs = [x["high"] for x in win] + [snap.get("high") or price]
    lows = [x["low"] for x in win] + [snap.get("low") or price]
    pp = price_position(highs, lows, price)
    chg = (price / snap["prev_close"] - 1) * 100
    t5_etf = (price / hist[-4]["close"] - 1) * 100 if len(hist) >= 4 else 0.0

    idx_chg, t5_idx, premium = 0.0, 0.0, None
    if idx_snap and idx_snap.get("price") and idx_snap.get("prev_close"):
        idx_chg = (idx_snap["price"] / idx_snap["prev_close"] - 1) * 100
        past = [idx_hist.get(x["date"]) for x in hist[-4:]]
        if len(past) == 4 and past[0]:
            t5_idx = (idx_snap["price"] / past[0] - 1) * 100
        # 溢价：拿指数涨幅推一个"净值"，ETF 价格高出来的部分。国家队在二级市场扫货
        # 时 ETF 常被买出溢价（跟踪误差、分红会带来零点几的偏差，看变化比看绝对值有用）
        nav = snap["prev_close"] * (1 + idx_chg / 100)
        premium = (price / nav - 1) * 100 if nav else None

    sp = last_day.get("sp") if last_day else None
    vp = volume_prob(amount_ratio or 0)
    dp = direction_prob(chg, idx_chg, t5_etf, t5_idx, pp)
    cp = composite_prob(vp, dp, sp, pp)
    tp = last_day.get("tp") if last_day else None
    mp = last_day.get("mp") if last_day else None
    st = lights(pp, sp, cp, tp, mp)
    red, green, v = verdict(st)
    return {"pp": pp, "cp": cp, "dp": dp, "vp": vp, "td": trade_direction(pp, amount_ratio),
            "premium": premium, "idx_chg": idx_chg, "states": st, "red": red, "green": green,
            "verdict": v}

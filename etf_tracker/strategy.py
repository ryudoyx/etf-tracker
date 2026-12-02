"""买卖点策略 + 回测。规则来自 Resonance（同频）公开文档里的"V1 量价记忆"。

买入（空仓时；前提是当天"吸筹" = 低位放量，位置 ≤40 且量比 ≥1.5）：
  1. 位置 ≤40 + 份额概率 ≥65                      价格低位 + 份额净申购
  2. 位置 ≤40 + 两市成交额分位 ≤10                  价格低位 + 市场极冷
  3. 位置 ≤10 + 综合概率 >60                        价格极低位 + 综合概率高
卖出（持仓时）：
  出货确认日 = 当天"出货"（高位放量）+ 位置 ≥80 + 融资分位 ≥90，逐日累计
  持有满 10 天 + 当天出货 + 确认次数 ≥ 卖出门槛 → 卖
  卖出门槛（"量价记忆"）：极冷市买入（走规则 2）→ 1 次；否则 max(2, ⌈2 + 买入日量比 × 0.55⌉)
  —— 放量买入说明筹码换手充分，要更多次出货确认才离场

中证1000 按文档里 512100 那套改参数：位置上限 25、份额门槛 50、极低位不看综合概率，
加"单日跌 ≥5% 的吸筹日"和"跌 ≥3% + 放量 + 位置 ≤35 的恐慌接筹"两条买入；卖出改看
量比 ≥1.3（不看融资）、位置 ≥75、最短持有 5 天、卖出后 3 天内不再买。文档里还有
"集群后右侧确认"和"巨量流出卖出"两条，写得不够具体，没有实现。其他组都用通用规则。

跟 Resonance 不一样的地方：它按信号当天收盘价成交，但份额和融资是 T+1 公布的，
当天收盘时还拿不到，那样回测等于偷看了第二天的数据。这里默认按信号**第二个交易日开盘价**成交，额外延迟一天检查 T+1 数据影响
（fill="close" 可改成次日收盘）。所以收益会比它自己公布的保守。

它自己的文档也说了：每只 ETF 只有 4–7 笔交易，参数是照历史案例校准的，统计上说明
不了多少。这里只是把规则实现出来、在本地数据上复盘，不构成任何买卖建议。
"""

from __future__ import annotations

import math

from .resonance import DIRECTION_CN

START = "2024-10-08"  # Resonance 的策略起点：924 之后算另一个市场

DEFAULT = dict(
    buy_pp_max=40.0, share_min=65.0, cold_tp=10.0, extreme_pp=10.0, extreme_cp=60.0,
    sell_pp=80.0, sell_mp=90.0, sell_vr=None, min_hold=10, base=2, cooldown=0,
    crash_chg=None, panic=None,
)
PARAMS = {
    "ZZ1000": dict(DEFAULT, buy_pp_max=25.0, share_min=50.0, extreme_cp=None,
                   sell_pp=75.0, sell_mp=None, sell_vr=1.3, min_hold=5, cooldown=3,
                   crash_chg=-5.0, panic=(-3.0, 1.5, 35.0)),
}


def params_for(group: str) -> dict:
    return PARAMS.get(group, DEFAULT)


def buy_reason(r: dict, p: dict) -> str | None:
    """这一天满足哪条买入规则，都不满足返回 None。"""
    pp, sp, cp, tp = r.get("pp"), r.get("sp"), r.get("cp"), r.get("tp")
    acc = r.get("td") == "ACCUMULATE"
    if p["crash_chg"] is not None and acc and r["chg"] <= p["crash_chg"]:
        return f"暴跌抄底（单日 {r['chg']:.1f}% + 吸筹）"
    if p["panic"] and pp is not None:
        chg_max, vr_min, pp_max = p["panic"]
        if r["chg"] <= chg_max and (r.get("vr") or 0) >= vr_min and pp <= pp_max:
            return f"恐慌接筹（{r['chg']:.1f}% + 量比 {r['vr']:.1f} + 位置 {pp:.0f}）"
    if not acc or pp is None or pp > p["buy_pp_max"]:
        return None
    if sp is not None and sp >= p["share_min"]:
        return f"价格低位 + 份额净申购 + 吸筹（位置 {pp:.0f}，份额 {sp:.0f}）"
    if tp is not None and tp <= p["cold_tp"]:
        return f"价格低位 + 吸筹 + 成交额极冷（位置 {pp:.0f}，成交额分位 {tp:.0f}）"
    if pp <= p["extreme_pp"] and (p["extreme_cp"] is None or (cp or 0) > p["extreme_cp"]):
        return f"价格极低位 + 吸筹（位置 {pp:.0f}，综合 {cp:.0f}）"
    return None


def is_distribute_confirm(r: dict, p: dict) -> bool:
    """出货确认日：高位放量出货，再加融资过热（或量比）确认。"""
    pp, mp, vr = r.get("pp"), r.get("mp"), r.get("vr") or 0
    if r.get("td") != "DISTRIBUTE" or pp is None or pp < p["sell_pp"]:
        return False
    if p["sell_mp"] is not None and (mp is None or mp < p["sell_mp"]):
        return False
    if p["sell_vr"] is not None and vr < p["sell_vr"]:
        return False
    return True


def run(rows: list[dict], group: str, start: str = START, fill: str = "open",
        execution_delay: int = 2, cost_bp: float = 2.0) -> dict:
    """在逐日共振行（resonance.compute_etf 的输出）上跑策略并回测。

    信号在 i 日收盘后才能算（还要等 T+1 的份额、融资），所以在 i+1 日按开盘价（或收盘价）
    成交。最后一天出的信号挂成 pending，等下一个交易日。
    """
    if execution_delay < 1 or cost_bp < 0 or cost_bp >= 10000:
        raise ValueError("执行延迟至少一个交易日，单边成本必须在 [0,10000) bp")
    cost = cost_bp / 10000
    p = params_for(group)
    rows = [r for r in rows if r["date"] >= start]
    trades, rounds, nav = [], [], []
    holding = False
    hold_days = dist_count = threshold = 0
    last_sell_i = -10**9
    pending_due = None
    pending = None       # (action, reason, signal_date, extra)
    entry = None         # (fill_date, fill_price)
    strat = bh = 1.0
    in_days = 0

    for i, r in enumerate(rows):
        px_open = r["open"] or r["close"]
        fill_px = px_open if fill == "open" else r["close"]
        prev_close = rows[i - 1]["close"] if i else None

        # 1) 先执行昨天挂的单
        if pending and i >= pending_due:
            action, reason, sig_date, extra = pending
            pending = None
            if action == "BUY":
                holding, hold_days, dist_count = True, 0, 0
                threshold = extra
                entry = (r["date"], fill_px)
                trades.append({"date": r["date"], "signal_date": sig_date, "action": "BUY",
                               "price": fill_px, "reason": reason, "threshold": threshold})
                strat *= (1-cost) * r["close"] / fill_px          # 成交价到收盘这一段
            else:
                ret = (fill_px / entry[1] * (1-cost)**2 - 1) * 100
                rounds.append({"buy_date": entry[0], "buy": entry[1], "sell_date": r["date"],
                               "sell": fill_px, "ret": ret, "days": hold_days})
                trades.append({"date": r["date"], "signal_date": sig_date, "action": "SELL",
                               "price": fill_px, "reason": reason, "ret": ret})
                if prev_close:
                    strat *= (1-cost) * fill_px / prev_close      # 昨收到成交价这一段
                holding, entry, last_sell_i = False, None, i
        elif holding and prev_close:
            strat *= r["close"] / prev_close

        if prev_close:
            bh *= r["close"] / prev_close
        if holding:
            in_days += 1
            if entry[0] != r["date"]:
                hold_days += 1                          # 成交当天不算持有天数
        nav.append((r["date"], strat, bh))

        # Historical disclosure timestamps are unavailable: use a conservative
        # extra trading day by default; this is not point-in-time proof.
        if pending:
            continue
        # 2) 用今天收盘后的因子出信号，按 execution_delay 执行
        if not holding:
            if i - last_sell_i < p["cooldown"]:
                continue
            reason = buy_reason(r, p)
            if reason:
                cold = reason.startswith("价格低位 + 吸筹 + 成交额极冷")
                vr = r.get("vr") or 0
                thr = 1 if cold else max(p["base"], math.ceil(p["base"] + vr * 0.55))
                pending = ("BUY", reason, r["date"], thr)
                pending_due = i + execution_delay
        else:
            if is_distribute_confirm(r, p):
                dist_count += 1
            if (hold_days >= p["min_hold"] and r.get("td") == "DISTRIBUTE"
                    and dist_count >= threshold):
                pending_due = i + execution_delay
                pending = ("SELL", f"出货确认 {dist_count}/{threshold} 次（位置 {r['pp']:.0f}，"
                                   f"{DIRECTION_CN['DISTRIBUTE']}）", r["date"], None)

    peak, mdd = 1.0, 0.0
    for _, s, _ in nav:
        peak = max(peak, s)
        mdd = min(mdd, s / peak - 1)
    wins = sum(1 for x in rounds if x["ret"] > 0)
    last = rows[-1] if rows else None
    return {
        "group": group,
        "trades": trades,
        "rounds": rounds,
        "nav": nav,
        "pending": ({"action": pending[0], "reason": pending[1], "signal_date": pending[2]}
                    if pending else None),
        "holding": ({"since": entry[0], "price": entry[1],
                     "ret": (last["close"] / entry[1] - 1) * 100, "dist": dist_count,
                     "threshold": threshold} if holding and entry and last else None),
        "metrics": {
            "start": rows[0]["date"] if rows else None,
            "end": last["date"] if last else None,
            "ret": (strat - 1) * 100,
            "bh": (bh - 1) * 100,
            "mdd": mdd * 100,
            "rounds": len(rounds),
            "wins": wins,
            "exposure": in_days / len(rows) * 100 if rows else 0.0,
            "fill": fill,
            "execution_delay": execution_delay, "cost_bp": cost_bp,
            "availability": "T+2执行的保守延迟检验；历史公布时间未验证" if execution_delay >= 2 else "T+1对照；历史公布时间未验证",
        },
    }


def portfolio(results: dict[str, dict]) -> dict:
    """等权组合：每只 ETF 一份资金，按各自信号进出（没仓位就拿现金），净值取平均。"""
    series = [dict((d, (s, b)) for d, s, b in res["nav"]) for res in results.values() if res["nav"]]
    if not series:
        return {"nav": [], "ret": 0.0, "bh": 0.0, "mdd": 0.0}
    dates = sorted(set().union(*series))
    last = [(1.0, 1.0)] * len(series)
    nav = []
    for d in dates:
        last = [s.get(d, prev) for s, prev in zip(series, last)]
        nav.append((d, sum(x[0] for x in last) / len(last), sum(x[1] for x in last) / len(last)))
    peak, mdd = 1.0, 0.0
    for _, s, _ in nav:
        peak = max(peak, s)
        mdd = min(mdd, s / peak - 1)
    return {"nav": nav, "ret": (nav[-1][1] - 1) * 100, "bh": (nav[-1][2] - 1) * 100, "mdd": mdd * 100}

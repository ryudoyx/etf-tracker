"""成交量分析。

关注三件事：
1. 放量倍数 —— 当日成交额 / 过去 20 日均额。国家队进场最直接的痕迹。
2. 尾盘集中度 —— 14:30 后的成交额占比。汇金类资金习惯尾盘扫，占比抬升是信号。
3. 组内同步性 —— 同指数的几只 ETF 同日一起放量，比单只放量更像"一篮子扫货"，
   单只放量常常只是某个大户或套利盘。
"""

from __future__ import annotations

import pandas as pd

from .config import Config
from .fmt import pad
from .realtime import day_complete
from .store import Store

MA_WINDOW = 20
TAIL_START = "14:30:00"


def volume_ratio(df: pd.DataFrame, value_col: str = "amount") -> pd.DataFrame:
    """给每个标的算滚动均值和放量倍数。"""
    df = df.sort_values(["code", "date"]).copy()
    g = df.groupby("code", observed=True)[value_col]
    # 均值不含当日，避免当日自己把基准抬上去
    df["ma"] = g.transform(lambda s: s.shift(1).rolling(MA_WINDOW, min_periods=5).mean())
    df["ratio"] = df[value_col] / df["ma"]
    return df


def section_daily(cfg: Config, store: Store, days: int):
    since = (pd.Timestamp.today() - pd.Timedelta(days=days * 2 + 40)).strftime("%Y-%m-%d")
    df = store.daily_df(since=since)
    if df.empty:
        print("日线库是空的，先跑 bootstrap。")
        return None

    # 有成交额用成交额，没有就退回成交量（份额变动会让成交量不可比，所以优先额）
    value_col = "amount" if df["amount"].notna().sum() > len(df) * 0.5 else "volume"
    unit = "亿元" if value_col == "amount" else "万股"
    df = df[df[value_col].notna()]
    df = volume_ratio(df, value_col)

    last_date = df["date"].max()
    today = df[df["date"] == last_date].copy()
    today["name"] = today["code"].map(cfg.name_of)
    today["group"] = today["code"].map(cfg.group_of)
    today = today.sort_values("ratio", ascending=False)

    print(f"\n{'=' * 78}")
    print(f"日线放量  截至 {last_date}   基准 = 前 {MA_WINDOW} 个交易日均值（{unit}）")
    print("=" * 78)
    scale = 1e8 if value_col == "amount" else 1e4
    print(pad("代码", 11) + pad("名称", 24) + pad("当日", 10, ">")
          + pad("均值", 10, ">") + pad("放量", 9, ">") + pad("涨跌%", 9, ">"))
    print("-" * 78)
    for _, r in today.iterrows():
        chg = "-"
        prev = df[(df["code"] == r["code"]) & (df["date"] < last_date)]["close"]
        if len(prev):
            chg = f"{(r['close'] / prev.iloc[-1] - 1) * 100:+.2f}"
        ratio = f"{r['ratio']:.2f}x" if pd.notna(r["ratio"]) else "-"
        ma = f"{r['ma'] / scale:.2f}" if pd.notna(r["ma"]) else "-"
        print(pad(r["code"], 11) + pad(r["name"], 24)
              + pad(f"{r[value_col] / scale:.2f}", 10, ">") + pad(ma, 10, ">")
              + pad(ratio, 9, ">") + pad(chg, 9, ">"))

    # 组内同步性
    print("\n组内同步放量（同组齐放量比单只放量更像一篮子扫货）")
    print("-" * 78)
    grp = today.groupby("group", observed=True)["ratio"]
    summary = grp.agg(["median", "min", "count"]).sort_values("median", ascending=False)
    for g, r in summary.iterrows():
        if r["count"] < 2:
            continue
        flag = "  ← 全组齐放量" if r["min"] > 1.3 else ""
        print(f"  {g:<8} {int(r['count'])} 只   中位放量 {r['median']:5.2f}x   "
              f"最低 {r['min']:5.2f}x{flag}")

    n_hot = int((today["ratio"] > 1.5).sum())
    print(f"\n  当日放量 >1.5x 的标的：{n_hot} / {len(today)}"
          + ("   ← 面上普涨量，更像系统性买盘" if n_hot >= len(today) * 0.6 else ""))
    return last_date


def section_intraday(cfg: Config, store: Store, freq: int, date: str | None):
    df = store.intraday_df(freq)
    if df.empty:
        print(f"\n{freq} 分钟数据是空的，先跑 bootstrap 或 daily。")
        return
    if df["amount"].isna().all():
        print(f"\n{freq} 分钟数据没有成交额，跳过分时分析。")
        return

    target = date or df["date"].max()
    day = df[df["date"] == target].copy()
    if day.empty:
        print(f"\n库里没有 {target} 的 {freq} 分钟数据。")
        return

    day["time"] = day["dt"].str[11:19]

    # --- 尾盘集中度：当日 vs 库里其他交易日 ---
    df["time"] = df["dt"].str[11:19]
    df["tail_amt"] = df["amount"].where(df["time"] > TAIL_START, 0.0)
    per_day = (
        df.groupby(["code", "date"], observed=True)
        .agg(total=("amount", "sum"), tail=("tail_amt", "sum"), n_bars=("dt", "size"),
             first=("time", "min"), last=("time", "max"))
        .reset_index()
    )
    per_day["tail_pct"] = per_day["tail"] / per_day["total"] * 100

    # 源返回的是"最近 N 根"，窗口头一天常常是从盘中截断的半天，直接算尾盘占比
    # 会被严重高估；盘中抓取留下的半天则缺收盘段、会被低估。不完整的交易日必须剔掉。
    ok = day_complete(per_day["n_bars"], per_day["first"], per_day["last"], freq)
    incomplete = per_day[~ok]
    per_day = per_day[ok]
    if per_day.empty:
        print(f"\n{freq} 分钟数据里没有完整交易日，跳过分时分析。")
        return
    if target not in set(per_day["date"]):
        print(f"\n{target} 的 {freq} 分钟数据不完整（当天可能还没收盘），跳过。")
        return

    print(f"\n{'=' * 78}")
    print(f"分时结构  {target}   粒度 {freq} 分钟   尾盘 = {TAIL_START} 之后")
    note = f"（历史均值取库里其余 {per_day['date'].nunique() - 1} 个完整交易日"
    if not incomplete.empty:
        note += f"，已剔除 {incomplete['date'].nunique()} 个不完整日"
    print(note + "）")
    print("=" * 78)
    print(pad("代码", 11) + pad("名称", 24) + pad("全天(亿)", 11, ">")
          + pad("尾盘占比", 11, ">") + pad("历史均值", 11, ">") + pad("偏离", 9, ">"))
    print("-" * 78)

    cur = per_day[per_day["date"] == target].set_index("code")
    hist = (
        per_day[per_day["date"] != target]
        .groupby("code", observed=True)["tail_pct"]
        .mean()
    )
    out = cur.join(hist.rename("base"))
    out["dev"] = out["tail_pct"] - out["base"]
    for code, r in out.sort_values("dev", ascending=False).iterrows():
        b = f"{r['base']:.1f}%" if pd.notna(r["base"]) else "-"
        d = f"{r['dev']:+.1f}" if pd.notna(r["dev"]) else "-"
        print(pad(code, 11) + pad(cfg.name_of(code), 24)
              + pad(f"{r['total'] / 1e8:.2f}", 11, ">")
              + pad(f"{r['tail_pct']:.1f}%", 11, ">")
              + pad(b, 11, ">") + pad(d, 9, ">"))

    # --- 当日分钟级异常放量时点 ---
    print(f"\n当日成交额最集中的时点（全标的合计，{freq} 分钟）")
    print("-" * 78)
    by_time = day.groupby("time", observed=True)["amount"].sum().sort_values(ascending=False)
    tot = by_time.sum()
    for t, v in by_time.head(8).items():
        bar = "█" * max(1, int(v / by_time.max() * 32))
        print(f"  {t[:5]}  {v / 1e8:7.2f} 亿  {v / tot * 100:5.1f}%  {bar}")


def section_shares(cfg: Config, store: Store):
    """份额变化（交易所 T+1 公布）：国家队申赎最直接的痕迹。"""
    from . import shares as sh

    summ = sh.summary(cfg, store)
    if not summ["date"]:
        print("\n份额库是空的，先跑 backfill-shares。")
        return
    hot = {h["group"] for h in sh.abnormal_groups(summ, cfg.share_alert_min, cfg.share_alert_mult)}

    def yi(v):
        return "-" if v is None else f"{v / 1e8:+.1f}"

    print(f"\n{'=' * 78}")
    print(f"份额变化  份额日 {summ['date']}   估算申赎 = 份额变化 × 当日成交均价（亿元）")
    print("=" * 78)
    print(pad("组", 10) + pad("当日", 10, ">") + pad("近5日", 10, ">")
          + pad("近20日", 10, ">") + pad("常态", 9, ">"))
    print("-" * 78)
    for g in summ["groups"]:
        base = "-" if g["base"] is None else f"{g['base'] / 1e8:.1f}"
        flag = "  ← 远超常态" if g["group"] in hot else ""
        print(pad(f"{g['group']}({g['n']})", 10) + pad(yi(g["flow"]), 10, ">")
              + pad(yi(g["flow5"]), 10, ">") + pad(yi(g["flow20"]), 10, ">")
              + pad(base, 9, ">") + flag)

    print()
    print(pad("代码", 11) + pad("名称", 24) + pad("份额(亿份)", 11, ">")
          + pad("日变化", 9, ">") + pad("当日", 9, ">") + pad("近20日", 9, ">"))
    print("-" * 78)
    for c in summ["codes"]:
        shares = "-" if c["shares"] is None else f"{c['shares'] / 1e8:.2f}"
        dsh = "-" if c["d_shares"] is None else f"{c['d_shares'] / 1e8:+.2f}"
        print(pad(c["code"], 11) + pad(c["name"], 24) + pad(shares, 11, ">")
              + pad(dsh, 9, ">") + pad(yi(c["flow"]), 9, ">") + pad(yi(c["flow20"]), 9, ">")
              + (f"  ({c['note']})" if c["note"] else ""))


def section_resonance(cfg: Config, store: Store):
    """五盏灯共振 + 市场情绪 + 策略状态（算法来自 Resonance，见 resonance.py / strategy.py）。"""
    from . import resonance as rs
    from . import strategy as stg

    res = rs.compute_all(cfg, store)
    mk = res["market"]
    if not mk["turnover"]:
        print("\n共振要的市场数据还没有，先跑 backfill-market。")
        return
    t_last, m_last = max(mk["turnover"]), max(mk["margin"]) if mk["margin"] else None
    tp, mp = mk["tp"].get(t_last), mk["mp"].get(m_last)

    def f0(v):
        return "-" if v is None else f"{v:.0f}"

    print(f"\n{'=' * 78}")
    print(f"共振 · 五盏灯   市场情绪：{rs.zone(tp, mp) or '-'}（两市成交额分位 {f0(tp)}，"
          f"融资分位 {f0(mp)}，融资截至 {m_last}）")
    print("=" * 78)
    dot = {"red": "红", "green": "绿", "gray": "·"}
    print(pad("代码", 11) + pad("名称", 22) + pad("价 份 吸 额 融", 16) + pad("判定", 10)
          + pad("综合", 6, ">") + "  策略")
    print("-" * 78)
    for code, rows in res["etfs"].items():
        if not rows:
            continue
        r = rows[-1]
        run = stg.run(rows, cfg.group_of(code))
        st = "空仓"
        if run["holding"]:
            h = run["holding"]
            st = f"持仓 {h['since']} 起 {h['ret']:+.1f}%"
        if run["pending"]:
            st = f"待{'买入' if run['pending']['action'] == 'BUY' else '卖出'}"
        print(pad(code, 11) + pad(cfg.name_of(code), 22)
              + pad(" ".join(dot[r["states"][k]] for k, _ in rs.LIGHTS), 16)
              + pad(r["verdict"], 10) + pad(f0(r["cp"]), 6, ">") + "  " + st)
    print("（份额、融资是 T+1 公布的，最新一天这两盏常是「·」；详情用 resonance --code 看）")


def run(cfg: Config, store: Store, *, days: int = 60, freq: int = 5, date: str | None = None):
    section_daily(cfg, store, days)
    section_shares(cfg, store)
    section_resonance(cfg, store)
    section_intraday(cfg, store, freq, date)
    print()

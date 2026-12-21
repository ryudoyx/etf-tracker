"""固定跟踪篮子的估算申赎。只读现有库，不推断投资者身份。"""
from __future__ import annotations

import statistics

# 扩容前的固定样本，便于对照旧图的历史口径。
ORIGINAL = frozenset("sh510300 sh510310 sz159919 sh510330 sh510050 sh510500 "
                     "sh512100 sh512050 sh588000 sz159915".split())


def build(cfg, store, basket="all", days=0):
    if basket == "original":
        etfs = [e for e in cfg.etfs if e.code in ORIGINAL]
    else:
        etfs = [e for e in cfg.active if basket == "all" or e.group == basket]
    benchmark = "sh000300" if basket in ("all", "original") else cfg.indexes[basket]
    codes = [e.code for e in etfs]
    result = {"basket": basket, "benchmark": benchmark, "members": [{"code": e.code, "name": e.name} for e in etfs],
              "rows": [], "start": None, "last_complete": None,
              "min_yi": cfg.share_alert_min / 1e8, "mult": cfg.share_alert_mult}
    if not codes:
        return result
    fl = store.share_flows(codes)
    by_code = {code: {r["date"]: r for r in fl.get(code, [])} for code in codes}
    prev_dates = {code: {rows[i]["date"]: rows[i-1]["date"] for i in range(1, len(rows))}
                  for code in codes for rows in [fl.get(code, [])]}
    index = list(store.conn.execute(
        "SELECT date, close FROM index_daily WHERE code=? ORDER BY date", (benchmark,)))
    # 完整日必须每只都有相邻交易日份额、当日价格；合并日经原算法核实后按零流量。
    daily = []
    for i, (date, close) in enumerate(index):
        missing, values, splits = [], [], []
        for code in codes:
            r = by_code[code].get(date)
            if (not i or not r or prev_dates[code].get(date) != index[i-1][0]
                    or r.get("pending") or (r.get("flow") is None and not r.get("split"))):
                missing.append(code)
            else:
                values.append(0.0 if r.get("split") else r["flow"] / 1e8)
                if r.get("split"):
                    splits.append(code)
        daily.append({"date": date, "index": close, "flow": sum(values) if not missing else None,
                      "missing": missing, "splits": splits})
    start = next((i for i, r in enumerate(daily) if r["flow"] is not None), None)
    if start is None:
        return result
    daily = daily[start:]
    # 只用此前连续 60 个完整交易日，阈值不包含当天，不用未来数据。
    for i, r in enumerate(daily):
        prev = daily[max(0, i-60):i]
        vals = [abs(p["flow"]) for p in prev if p["flow"] is not None]
        threshold = max(result["min_yi"], statistics.median(vals) * result["mult"]) if len(vals) == 60 else None
        r["threshold"] = threshold
        r["abnormal"] = threshold is not None and r["flow"] is not None and r["flow"] >= threshold
    if days:
        daily = daily[-days:]
    total, interrupted = 0.0, False
    for r in daily:
        if r["flow"] is None:
            interrupted = True
        if not interrupted:
            total += r["flow"]
            result["last_complete"] = r["date"]
        r["cumulative"] = None if interrupted else total
    result.update(rows=daily, start=daily[0]["date"],
                  incomplete_days=sum(r["flow"] is None for r in daily),
                  latest_index_date=daily[-1]["date"])
    return result

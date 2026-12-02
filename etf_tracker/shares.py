"""交易所公布的 ETF 每日份额 → 申赎方向和估算金额。

国家队（汇金等）主要通过申购宽基 ETF 入市，申赎直接体现在份额上。这比成交量更直接：
成交量里混着套利盘和大户换手，份额只在申购/赎回时才变。GitHub 上的同类项目
（Resonance、etf-national-tracker、national-team-position 等）都把它当核心信号。

- 上交所：query.sse.com.cn 按日期取，一次返回全部沪市 ETF，TOT_VOL 单位万份，历史随便翻
- 深交所：fund.szse.cn 的 fund_jjgm 报表，按代码 + 日期段取，每页约 20 条，单位万份
- 份额是 T+1 披露：D 日收盘后的份额，交易所 D+1 才给

估算申赎金额 = 份额变化 × 当日成交均价（成交额 / 成交量）。这不是基金公司公布的
官方申赎数据，只用来比方向和力度；份额变化里也混着非国家队的申赎。
"""

from __future__ import annotations

import datetime as dt
import re
import time

import requests

SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SZSE_URL = "https://fund.szse.cn/api/report/ShowReport/data"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 份额一天变了 30% 以上、价格又反向变了同样比例，就是拆分/合并，不是申赎
SPLIT_JUMP = 0.30


def _session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # 交易所官网，走 Clash 反而容易被重置
    s.headers["User-Agent"] = UA
    return s


_S = _session()


def _num(v) -> float | None:
    """'1,944,845.49' → 1944845.49；深交所的字段偶尔带 HTML 标签。"""
    if v is None:
        return None
    v = re.sub(r"<[^>]+>|,", "", str(v)).strip()
    try:
        return float(v)
    except ValueError:
        return None


def fetch_sse(date: str, codes: list[str], timeout: int = 15) -> dict[str, float]:
    """上交所某一天的份额。返回 {sh510300: 份}；那天没数据（非交易日/还没披露）返回空。"""
    r = _S.get(
        SSE_URL,
        params={
            "isPagination": "true", "pageHelp.pageSize": "10000", "pageHelp.pageNo": "1",
            "pageHelp.beginPage": "1", "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
            "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L", "STAT_DATE": date,
        },
        headers={"Referer": "https://www.sse.com.cn/"},
        timeout=timeout,
    )
    r.raise_for_status()
    want = {c[2:]: c for c in codes if c.startswith("sh")}
    out = {}
    for row in r.json().get("result", []):
        code = want.get(row.get("SEC_CODE"))
        vol = _num(row.get("TOT_VOL"))
        if code and vol is not None and str(row.get("STAT_DATE", ""))[:10] == date:
            out[code] = vol * 1e4  # 万份 → 份
    return out


def fetch_szse(code: str, start: str, end: str, timeout: int = 15,
               sleep: float = 0.3) -> dict[str, float]:
    """深交所单只 ETF 在 [start, end] 的每日份额。返回 {YYYY-MM-DD: 份}。

    单次查询窗口太长会被截断（约 110 个交易日），长历史由调用方分段。
    """
    out: dict[str, float] = {}
    page = 1
    while True:
        r = _S.get(
            SZSE_URL,
            params={"SHOWTYPE": "JSON", "CATALOGID": "fund_jjgm", "TABKEY": "tab1",
                    "txtDm": code[2:], "txtStart": start, "txtEnd": end, "PAGENO": page},
            headers={"Referer": "https://fund.szse.cn/marketdata/fundslist/index.html"},
            timeout=timeout,
        )
        r.raise_for_status()
        j = r.json()
        tab = j[0] if isinstance(j, list) else j
        for row in tab.get("data", []):
            day, size = str(row.get("size_date", ""))[:10], _num(row.get("current_size"))
            if day and size is not None:
                out[day] = size * 1e4  # 万份 → 份
        pages = int((tab.get("metadata") or {}).get("pagecount") or 1)
        if page >= pages or not tab.get("data"):
            break
        page += 1
        time.sleep(sleep)
    return out


def szse_windows(start: str, end: str, days: int = 120):
    """把长区间切成不超过 days 个自然日的小段（深交所单次最多给约 110 个交易日）。"""
    a = dt.date.fromisoformat(start)
    b = dt.date.fromisoformat(end)
    while a <= b:
        c = min(b, a + dt.timedelta(days=days - 1))
        yield a.isoformat(), c.isoformat()
        a = c + dt.timedelta(days=1)


def flows(rows: list[dict]) -> list[dict]:
    """给按日期升序的一只 ETF 的 [{date, shares, close, next_close, vwap}] 算每日份额变化和估算申赎。

    - d_shares：份额比上一个有数据的交易日多了多少（份）
    - flow：d_shares × 当日成交均价（元），没有均价就用收盘价
    - split：这一天是拆分/合并，d_shares/flow 置空，不算申赎
    - pending：份额跳了 30% 以上、但下一个交易日的价格还没有，暂时判断不了是不是合并，
      先不算申赎（免得合并当天报一条几百亿的"赎回"），下次抓到价格再判

    拆分/合并 = 份额跳变，价格在当天或下一个交易日反向跳同样比例。要看下一天，是因为
    交易所份额和新浪价格常差一天：510310 在 2024-09-20 份额减半，价格 9/23 才翻倍。
    两年历史里超过 30% 的跳变只有 3 次，另外两次（512050 刚上市、512100 2026-07-13）
    价格都没反向动，是真申购。
    """
    out, prev = [], None
    for r in rows:
        r = dict(r, d_shares=None, flow=None, split=False, pending=False)
        if prev and prev.get("shares") and r.get("shares"):
            ratio = r["shares"] / prev["shares"]
            if abs(ratio - 1) > SPLIT_JUMP:
                px = [b / a for a, b in ((prev.get("close"), r.get("close")),
                                         (r.get("close"), r.get("next_close"))) if a and b]
                if any(abs(ratio * p - 1) < 0.05 for p in px):
                    r["split"] = True
                elif not r.get("next_close"):
                    r["pending"] = True
            if not (r["split"] or r["pending"]):
                r["d_shares"] = r["shares"] - prev["shares"]
                price = r.get("vwap") or r.get("close")
                r["flow"] = r["d_shares"] * price if price else None
        out.append(r)
        prev = r
    return out


def summary(cfg, store, base_days: int = 60) -> dict:
    """最近一个份额日：每只和每组的份额变化、估算申赎、近 5/20 日累计、"常态"。

    常态 = 该组前 base_days 个交易日 |日申赎| 的中位数。用中位数，是因为申赎很偏：
    平时一天几亿，国家队进出一天几百亿（2025-04-08 沪深300组 +536 亿，
    2026-01-28 -974 亿），均值会被这几天拉歪。
    """
    import statistics

    codes = [e.code for e in cfg.active]
    since = (dt.date.today() - dt.timedelta(days=base_days * 2 + 30)).isoformat()
    fl = store.share_flows(codes, since=since)
    last = max((rows[-1]["date"] for rows in fl.values() if rows), default=None)
    if not last:
        return {"date": None, "codes": [], "groups": []}

    def tail_sum(vals, n):
        vals = [v for v in vals[-n:] if v is not None]
        return sum(vals) if vals else None

    items, by_group = [], {}
    for code, rows in fl.items():
        flows_ = [r["flow"] for r in rows]
        cur = rows[-1] if rows[-1]["date"] == last else None
        items.append({
            "code": code, "name": cfg.name_of(code), "group": cfg.group_of(code),
            "shares": cur["shares"] if cur else None,
            "d_shares": cur["d_shares"] if cur else None,
            "flow": cur["flow"] if cur else None,
            "note": ("拆分/合并" if cur and cur["split"] else
                     "待确认" if cur and cur["pending"] else "" if cur else "当日无数据"),
            "flow5": tail_sum(flows_, 5), "flow20": tail_sum(flows_, 20),
        })
        g = by_group.setdefault(cfg.group_of(code), {})
        for r in rows:
            if r["flow"] is not None:
                g[r["date"]] = g.get(r["date"], 0.0) + r["flow"]

    groups = []
    def split_flows(members):
        values = [item["flow"] for item in members if item["flow"] is not None]
        return {"subscriptions": sum(v for v in values if v > 0) if values else None,
                "redemptions": sum(-v for v in values if v < 0) if values else None,
                "covered": len(values)}

    for g, series in by_group.items():
        days = sorted(series)
        hist = [abs(series[d]) for d in days if d < last][-base_days:]
        groups.append({
            "group": g,
            **split_flows([item for item in items if item["group"] == g]),
            "flow": series.get(last),
            "flow5": sum(series[d] for d in days[-5:]),
            "flow20": sum(series[d] for d in days[-20:]),
            "base": statistics.median(hist) if len(hist) >= 20 else None,
            "n": sum(1 for e in cfg.active if e.group == g),
        })
    order = {e.code: i for i, e in enumerate(cfg.active)}
    items.sort(key=lambda x: order.get(x["code"], 99))
    groups.sort(key=lambda x: -abs(x["flow"] or 0))
    return {"date": last, "codes": items, "groups": groups, **split_flows(items)}


def abnormal_groups(summ: dict, min_amount: float, mult: float) -> list[dict]:
    """当天申赎超过"常态 × mult"且不少于 min_amount（元）的组。

    2 年回测：min 20 亿、4 倍，平均每月几次，2025-04-07/08 的救市和 2026-01 的
    大额赎回都在里面。
    """
    out = []
    for g in summ["groups"]:
        f, base = g["flow"], g["base"]
        if f is None or base is None:
            continue
        if abs(f) >= max(min_amount, mult * base):
            out.append(dict(g, mult=abs(f) / base if base else None))
    return out


def alert_text(date: str, hits: list[dict]) -> str:
    """一个份额日一条告警，把异常的组都列上。开头的日期也用来去重。"""
    parts = []
    for h in hits:
        way = "净申购" if h["flow"] > 0 else "净赎回"
        parts.append(f"{h['group']} {way} {abs(h['flow']) / 1e8:.0f} 亿"
                     f"（常态 {h['base'] / 1e8:.0f} 亿，{h['mult']:.0f} 倍）")
    return f"{date} 份额异动：" + "；".join(parts)

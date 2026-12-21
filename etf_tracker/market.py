"""市场层面的数据：各 ETF 跟踪指数的日线、两市成交额、两市融资余额。

共振（resonance.py）五盏灯里，"成交额热度"和"融资杠杆"看的是全市场；方向因子
（逆市护盘、超额收益、指数趋势）和盘中溢价，拿 ETF 自己跟踪的指数当参照。

- 指数日线：新浪 KLineData，跟 ETF 日线同一个接口，一次最多 1023 根（约 4 年）
- 两市成交额：通达信的上证综指（000001）+ 深证综指（399106）日线成交额。这两个指数
  覆盖沪深全部股票，成交额跟交易所公布的全市场成交金额基本一致。一次 800 根
- 两市融资余额：东财数据中心（沪深北合计，一页 500 天），T+1 公布。东财不通时退回
  交易所官网：上交所一次取一段，深交所一天一个请求（沪深合计，不含北交所，差约 0.3%）

单位一律元。
"""

from __future__ import annotations

import datetime as dt
import re
import time

import requests

from . import sources

EM_MARGIN_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
SSE_MARGIN_URL = "https://query.sse.com.cn/marketdata/tradedata/queryMargin.do"
SZSE_MARGIN_URL = "https://www.szse.cn/api/report/ShowReport/data"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 上证综指 + 深证综指 = 两市全部股票的成交额
TURNOVER_INDEXES = ((1, "000001"), (0, "399106"))


def _session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # 国内站点，走 Clash 反而容易被重置
    s.headers["User-Agent"] = UA
    return s


_S = _session()


def fetch_index_daily(code: str, datalen: int = 30, **kw) -> list[sources.Bar]:
    """指数日线（sh000300 这种新浪代码）。成交额字段新浪不给，这里也用不上。"""
    if code in {"sh932000", "sh931643"}:
        today = dt.date.today()
        params = dict(indexCode=code[2:], startDate=(today-dt.timedelta(days=datalen*2)).strftime("%Y%m%d"),
                      endDate=today.strftime("%Y%m%d"))
        resp = _S.get("https://www.csindex.com.cn/csindex-home/perf/index-perf",
                      params=params, timeout=kw.get("timeout", 15))
        resp.raise_for_status()
        bars = [sources.Bar(code, dt.datetime.strptime(r["tradeDate"], "%Y%m%d").date().isoformat(),
                            float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), 0, None)
                for r in resp.json()["data"] if r["indexCode"] == code[2:] and r.get("close")]
        if not bars:
            raise ValueError(f"中证指数未返回 {code}")
        return sorted(bars, key=lambda b: b.dt)[-datalen:]
    return sources.fetch_daily(code, datalen=datalen, **kw)


def fetch_turnover(api, days: int = 30, before: str | None = None) -> list[tuple[str, float, float]]:
    """两市成交额 [(date, 沪市, 深市)]，从最近往回取 days 个交易日（通达信单次 800 根）。

    before：只要这一天之前的（盘中取数时排除今天那根还没走完的）。
    """
    by_date: dict[str, list] = {}
    for slot, (market, code) in enumerate(TURNOVER_INDEXES):
        bars, start = [], 0
        while start < days:
            n = min(800, days - start)
            chunk = api.get_index_bars(9, market, code, start, n)  # 9 = 日线
            if not chunk:
                break
            bars = chunk + bars
            start += len(chunk)
            if len(chunk) < n:
                break
        for b in bars:
            day = b["datetime"][:10]
            if before and day >= before:
                continue
            by_date.setdefault(day, [None, None])[slot] = float(b["amount"])
    return sorted((d, v[0], v[1]) for d, v in by_date.items() if v[0] and v[1])


def fetch_margin_em(pages: int | None = 1, sleep: float = 0.5) -> list[tuple[str, float, float]]:
    """东财两融汇总（沪深北合计）[(date, 融资余额, 融资买入额)]，按日期倒序一页 500 天。

    pages=None 取全部（2010 年起约 3400 天、7 页）。东财给的单位是亿元。
    """
    out, page = [], 1
    while True:
        r = _S.get(
            EM_MARGIN_URL,
            params={"reportName": "RPTA_WEB_MARGIN_DAILYTRADE",
                    "columns": "STATISTICS_DATE,FIN_BALANCE,FIN_BUY_AMT",
                    "pageNumber": page, "pageSize": 500,
                    "sortColumns": "STATISTICS_DATE", "sortTypes": "-1"},
            headers={"Referer": "https://data.eastmoney.com/"},
            timeout=15,
        )
        r.raise_for_status()
        res = r.json().get("result") or {}
        for row in res.get("data") or []:
            fb, buy = row.get("FIN_BALANCE"), row.get("FIN_BUY_AMT")
            if fb:
                out.append((str(row["STATISTICS_DATE"])[:10], fb * 1e8, buy * 1e8 if buy else None))
        if not res or page >= int(res.get("pages") or 1) or (pages and page >= pages):
            break
        page += 1
        time.sleep(sleep)
    if not out:
        raise RuntimeError("东财两融接口返回空")
    return out


def _num(v) -> float | None:
    try:
        return float(re.sub(r"<[^>]+>|,", "", str(v)))
    except (TypeError, ValueError):
        return None


def fetch_margin_exchanges(start: str, end: str, sleep: float = 0.3) -> list[tuple[str, float, float]]:
    """东财不通时的退路：上交所 + 深交所官网，沪深合计 [(date, 融资余额, 融资买入额)]。

    上交所一次取一段；深交所只能一天一个请求，所以只适合补最近几天。
    """
    r = _S.get(
        SSE_MARGIN_URL,
        params={"isPagination": "true", "beginDate": start.replace("-", ""),
                "endDate": end.replace("-", ""), "tabType": "", "stockCode": "",
                "pageHelp.pageSize": "5000", "pageHelp.pageNo": "1", "pageHelp.beginPage": "1",
                "pageHelp.cacheSize": "1", "pageHelp.endPage": "5"},
        headers={"Referer": "https://www.sse.com.cn/"},
        timeout=15,
    )
    r.raise_for_status()
    sse = {}
    for row in r.json().get("result") or []:
        d = str(row.get("opDate", ""))
        if len(d) == 8 and row.get("rzye"):
            sse[f"{d[:4]}-{d[4:6]}-{d[6:]}"] = (float(row["rzye"]), _num(row.get("rzmre")))
    out = []
    for d in sorted(sse):
        rr = _S.get(SZSE_MARGIN_URL,
                    params={"SHOWTYPE": "JSON", "CATALOGID": "1837_xxpl", "txtDate": d},
                    headers={"Referer": "https://www.szse.cn/disclosure/margin/margin/index.html"},
                    timeout=15)
        rr.raise_for_status()
        data = (rr.json() or [{}])[0].get("data") or []
        if data:
            sz_bal, sz_buy = _num(data[0].get("jrrzye")), _num(data[0].get("jrrzmr"))
            if sz_bal:
                sh_bal, sh_buy = sse[d]
                buy = (sh_buy or 0) + (sz_buy or 0) * 1e8 if sh_buy or sz_buy else None
                out.append((d, sh_bal + sz_bal * 1e8, buy))  # 深交所单位亿元
        time.sleep(sleep)
    return out


def recent_start(days: int) -> str:
    return (dt.date.today() - dt.timedelta(days=days)).isoformat()

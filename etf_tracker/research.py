"""观察池、期指连续行情和收盘放量事件研究。"""
from collections import defaultdict
from datetime import datetime
import json
import math
import re
from statistics import mean, median

import requests

from .board_flow import CHINA

NAMES = dict(HS300="沪深300", SZ50="上证50", ZZ500="中证500", ZZ1000="中证1000",
             ZZ2000="中证2000", KC50="科创50", KC100="科创100", A500="中证A500",
             CYB="创业板指", CYB50="创业板50", SC50="科创创业50", SZ100="深证100")
FUTURES = dict(IM="sh000852", IC="sh000905", IF="sh000300", IH="sh000016")
HORIZONS = (1, 3, 5, 10)


def candidates(cfg, records):
    known = {e.code[2:] for e in cfg.etfs}
    aliases = {**{v: k for k, v in NAMES.items()}, "创业板": "CYB", "双创50": "SC50",
               "科创板50": "KC50", "A500": "A500", "深100": "SZ100", "科创创业": "SC50"}
    result = []
    for code, _, name, *_ in records:
        if code in known or not re.fullmatch(r"(?:15|5[1689])\d{4}", code):
            continue
        prefix, sep, issuer = name.partition("ETF")
        if sep and prefix in aliases and not re.search("增强|联接|等权|红利|低波|ESG|策略", issuer):
            result.append(dict(code=code, name=name, group=aliases[prefix]))
            known.add(code)
    return result


def refresh(cfg, store):
    import akshare as ak

    today = datetime.now(CHINA)
    errors = []
    try:
        r = requests.get("https://fund.eastmoney.com/js/fundcode_search.js", timeout=10)
        r.raise_for_status()
        records = json.loads(r.content.decode("utf8").split("=", 1)[1].strip().rstrip(";"))
        if len(records) < 1000:
            raise ValueError("基金清单不完整")
        store.set_setting("pool_review", dict(day=str(today.date()), rows=candidates(cfg, records)))
    except Exception as exc:
        errors.append(f"观察池 {exc}")
    try:
        df = ak.futures_main_sina(symbol="IM0", start_date="20220722", end_date=today.strftime("%Y%m%d"))
        prices = {str(d)[:10]: float(p) for d, p in zip(df["日期"], df["收盘价"])
                  if float(p) > 0 and math.isfinite(float(p)) and
                  (str(d)[:10] < str(today.date()) or (str(d)[:10] == str(today.date()) and today.hour >= 15))}
        if len(prices) < 30:
            raise ValueError("连续行情不足")
        store.set_setting("im_history", {**store.get_setting("im_history", {}), **prices})
    except Exception as exc:
        errors.append(f"IM日线 {exc}")
    return errors


def parse_basis(text, day):
    fields = {k: v.split(",") for k, v in re.findall(r'hq_str_(\w+)="([^"]+)"', text)}
    rows = []
    for symbol, spot in FUTURES.items():
        try:
            f, s = fields["nf_"+symbol+"0"], fields[spot]
            if f[36] != day or s[30] != day:
                continue
            clocks = [min(900, int(t[:2])*60+int(t[3:5])) for t in (f[37], s[31])]
            if abs(clocks[0]-clocks[1]) > 1:
                continue
            price, index = float(f[3]), float(s[3])
            if not all(math.isfinite(v) and v > 0 for v in (price, index)):
                continue
            rows.append(dict(symbol=symbol, clock=f[37][:5], price=price, spot=index,
                             points=price-index, pct=(price/index-1)*100,
                             oi=int(float(f[6])), delta=int(float(f[6])-float(f[15]))))
        except (ValueError, IndexError, KeyError, OverflowError):
            continue
    return rows


def basis():
    symbols = ["nf_"+s+"0" for s in FUTURES] + list(FUTURES.values())
    r = requests.get("https://hq.sinajs.cn/list="+",".join(symbols),
                     headers={"Referer": "https://finance.sina.com.cn/"}, timeout=5)
    r.raise_for_status()
    day = str(datetime.now(CHINA).date())
    return dict(day=day, rows=parse_basis(r.content.decode("gb18030", "replace"), day))


def study(days, amounts, prices, threshold=1.8):
    # 固定成员，要求此前20个交易日逐只齐全。保留缺失日期，禁止跨缺口前移收益。
    events = []
    for i in range(20, len(days)):
        day = days[i]
        ratios = []
        for series in amounts:
            window = [series.get(d) for d in days[i-20:i+1]]
            if not all(v is not None and v > 0 for v in window):
                break
            ratios.append(window[-1] / median(window[:-1]))
        if not ratios or len(ratios) != len(amounts):
            continue
        hot = sum(x >= threshold for x in ratios)
        if hot < 2 or hot * 2 < len(ratios):
            continue
        returns = {}
        for n in HORIZONS:
            if i+n < len(days) and all(prices.get(d) for d in days[i:i+n+1]):
                returns[n] = (prices[days[i+n]] / prices[day]-1)*100
        events.append(dict(day=day, hot=hot, ratio=median(ratios), returns=returns))
    stats = []
    for n in HORIZONS:
        values = [r["returns"][n] for r in events if n in r["returns"]]
        stats.append(dict(n=n, count=len(values), avg=mean(values) if values else None,
                          median=median(values) if values else None,
                          win=100*sum(v > 0 for v in values)/len(values) if values else None))
    return dict(events=events[::-1], stats=stats)


def reports(cfg, store):
    prices = store.get_setting("im_history", {})
    days = [r[0] for r in store.conn.execute(
        "SELECT date FROM index_daily WHERE code='sh000300' ORDER BY date DESC LIMIT 251")][::-1]
    series = defaultdict(dict)
    for c, d, a in store.conn.execute("SELECT code,date,amount FROM etf_daily WHERE date>=?", (days[0] if days else "",)):
        series[c][d] = a
    groups = {}
    for group in cfg.indexes:
        items = [series[e.code] for e in cfg.active if e.group == group]
        if len(items) >= 2:
            groups[group] = dict(study(days, items, prices), size=len(items))
    return dict(groups=groups, last=max(prices, default=None), start=days[20] if len(days)>20 else None,
                end=days[-1] if days else None, review=store.get_setting("pool_review"))

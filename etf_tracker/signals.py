"""收盘异动特征与事后验证。信号不读取份额、未来行情或期指收益。"""
from collections import defaultdict
from datetime import datetime
from statistics import median, mean
from pathlib import Path
import json
from tempfile import NamedTemporaryFile

from .board_flow import CHINA
from .research import HORIZONS

KINDS = ("逆势承接", "持续放量", "一般放量", "常态")
LOOKBACK = 20


def classify(ratios, market, recovery, previous):
    hot = sum(x >= 1.8 for x in ratios)
    breadth = hot / len(ratios)
    ratio = median(ratios)
    unusual = hot >= 2 and breadth >= .5
    parts = [
        min(35, max(0, (ratio - 1) * 35 / 1.5)),
        breadth * 30,
        min(20, max(0, -market * 10)),
        15 * min(1, max(0, recovery)),
    ]
    kind = "常态"
    if unusual:
        if market <= -.5 and recovery >= .6:
            kind = "逆势承接"
        elif any(previous[-2:]):
            kind = "持续放量"
        else:
            kind = "一般放量"
    return dict(kind=kind, score=round(sum(parts), 1), parts=[round(v, 1) for v in parts],
                hot=hot, ratio=ratio, market=market, recovery=recovery, unusual=unusual)


def signals(days, members, series, index):
    flags, result = [], []
    for i in range(LOOKBACK, len(days)):
        day = days[i]
        ratios, recoveries = [], []
        for code in members:
            rows = [series[code].get(d) for d in days[i-LOOKBACK:i+1]]
            if not all(r and r[0] and r[0] > 0 for r in rows):
                break
            amount, high, low, close = rows[-1]
            if not all((high, low, close)) or not low <= close <= high:
                break
            ratios.append(amount / median(r[0] for r in rows[:-1]))
            recoveries.append((close-low)/(high-low) if high > low else .5)
        prior = index.get(days[i-1])
        if len(ratios) != len(members) or not ratios or not prior or not index.get(day):
            flags.append(None)
            continue
        change = (index[day]/prior-1)*100
        row = classify(ratios, change, median(recoveries), flags)
        flags.append(row["unusual"])
        result.append(dict(row, day=day, offset=i, amount=sum(series[c][day][0] for c in members)/1e8))
    return result


def net_flow(members, flows, prev, day):
    total = 0
    for code in members:
        a = flows[code].get(day)
        if (prev not in flows[code] or not a or a["flow"] is None or
                a.get("split") or a.get("pending")):
            return None
        total += a["flow"]
    return total / 1e8


def validate(rows, days, net, im):
    for row in rows:
        i, day = row["offset"], row["day"]
        row["flow"] = net.get(day)
        recent = [net.get(d) for d in days[i-2:i+1]]
        row["streak"] = all(x > 0 for x in recent) if None not in recent else None
        row["returns"] = {
            n: (im[days[i+n]] / im[day]-1)*100 for n in HORIZONS
            if i+n < len(days) and all(im.get(d) for d in days[i:i+n+1])}
    return rows


def metrics(rows):
    flows = [r["flow"] for r in rows if r["flow"] is not None]
    streaks = [r["streak"] for r in rows if r["streak"] is not None]
    stats = {}
    for n in HORIZONS:
        values = [r["returns"][n] for r in rows if n in r["returns"]]
        stats[n] = dict(count=len(values), avg=mean(values) if values else None,
                        win=100*sum(v > 0 for v in values)/len(values) if values else None)
    return dict(count=len(rows), verified=len(flows), positive=sum(f>0 for f in flows),
                median_flow=median(flows) if flows else None, returns=stats,
                streaks=sum(streaks), eligible=len(streaks))


def build(cfg, store):
    now = datetime.now(CHINA)
    # 盘中排除当日，日期并集避免指数断档时把前一条记录认作昨日。
    stop = str(now.date()) if now.hour < 15 else "9999-12-31"
    days = [r[0] for r in store.conn.execute(
        """SELECT date FROM index_daily WHERE code='sh000300' AND date<?
           UNION SELECT date FROM etf_daily WHERE date<?
           ORDER BY date DESC LIMIT 270""", (stop,stop))][::-1]
    if len(days) <= LOOKBACK:
        return {"groups": {}}
    index = dict(store.conn.execute("SELECT date,close FROM index_daily WHERE code='sh000300'"))
    series = defaultdict(dict)
    for code,day,amount,high,low,close,volume in store.conn.execute(
            "SELECT code,date,amount,high,low,close,volume FROM etf_daily WHERE date>=?", (days[0],)):
        # 日线与分钟汇总口径可能略有偏差，明显越界的记录不进入基准。
        if not (volume and amount and low and high and low*.90 <= amount/volume <= high*1.10):
            continue
        series[code][day] = amount,high,low,close
    raw = store.share_flows([e.code for e in cfg.active], since=days[0])
    flows = {e.code: {r["date"]: r for r in raw.get(e.code, [])} for e in cfg.active}
    im = store.get_setting("im_history", {})
    groups = {}
    for g in cfg.indexes:
        members = [e.code for e in cfg.active if e.group == g]
        if len(members)<2:
            continue
        rows = signals(days, members, series, index)
        net = {d: net_flow(members, flows, days[i-1], d) for i,d in enumerate(days) if i}
        validate(rows, days, net, im)
        details = [r for r in rows if r["unusual"] or r is rows[-1]]
        groups[g] = dict(size=len(members), history=details[::-1], valid=len(rows),
                         first=rows[0]["day"] if rows else None, missing=len(days)-LOOKBACK-len(rows),
                         bands={name: metrics([r for r in rows if lo<=r["score"]<hi])
                                for name,lo,hi in [("≥ 60",60,101),("40–<60",40,60),("< 40",0,40)]},
                         stats={k:metrics([r for r in rows if r["kind"]==k]) for k in KINDS})
    return dict(day=days[-1], start=days[LOOKBACK], groups=groups, im=max(im,default=None),
                created=now.strftime("%Y-%m-%d %H:%M"))


def snapshot(cfg, store):
    # 兼容只从磁盘读取前端、尚未加载新路由的本机进程。
    dest = Path(__file__).parent / "web" / "closing-signals.json"
    data = build(cfg, store)
    if not data["groups"]:
        return
    body = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",",":"))
    with NamedTemporaryFile(dir=dest.parent, mode="w", encoding="utf8", delete=False) as out:
        out.write(body)
    Path(out.name).replace(dest)

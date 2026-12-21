"""跨产品同窗放量。时间为交易所 K 线结束时刻，金额为元。"""
from collections import Counter, defaultdict
from datetime import datetime
from statistics import median
from threading import Lock

from .board_flow import CHINA


def minute(clock):
    h, m = map(int, clock[:5].split(":"))
    return h*60 + m


def label(m):
    return f"{m//60:02}:{m%60:02}"


def window(bars, end, width, step):
    if not (570+width <= end <= 690 or 780+width <= end <= 900):
        return None
    values = []
    for t in range(end-width+step, end+1, step):
        value = bars.get(t)
        # 收盘集合竞价没有 14:58、14:59 分钟成交，成交额归 15:00。
        if value is None and step == 1 and t in (898, 899) and 900 in bars and 897 in bars:
            value = 0
        if value is None or value < 0:
            return None
        values.append(value)
    return sum(values)


def live_bars(points):
    amounts = {minute(t): a for t, a in points}
    out = {}
    for m, a in amounts.items():
        if m == 570:
            continue
        prev = amounts.get(m-1)
        if m == 571:
            prev = 0
        elif m == 781:
            prev = amounts.get(690)
        elif m == 900 and prev is None:
            prev = amounts.get(897)
        if prev is not None and a >= prev:
            out[m] = a-prev
    return out


def compare(bars, history, end, width, five=None):
    value = window(bars, end, width, 1)
    if value is None and five and end%5 == 0 and width%5 == 0:
        value = window(five, end, width, 5)
    if value is None:
        return None
    freq = 5 if end % 5 == 0 and width % 5 == 0 else 1
    samples = [window(day, end, width, freq) for day in history[freq]]
    samples = [x for x in samples if x is not None]
    base = median(samples) if len(samples) >= 3 else 0
    return value, value/base if base else None, len(samples)


def aggregate(items):
    valid = [r for r in items if r and r[1] is not None]
    return dict(amount=sum(r[0] for r in items if r), covered=sum(bool(r) for r in items),
                count=len(valid), hot=sum(r[1] >= 2 for r in valid),
                samples=min((r[2] for r in valid), default=0),
                ratio=median(r[1] for r in valid) if valid else None)


class Radar:
    def __init__(self, monitor):
        self.monitor = monitor
        self.lock = Lock()
        self.key = self.result = None

    def build(self, days):
        with self.lock:
            m = self.monitor
            codes = m.active_codes()
            series = m.etf_replay.series.copy()
            conn = m.store.conn
            last = conn.execute("SELECT max(date) FROM etf_intraday WHERE freq=1").fetchone()[0]
            now = datetime.now(CHINA)
            live = [v["day"] for c, v in series.items() if c in codes and v["today"]]
            day = max(live + [last or ""])
            if not day or not codes:
                return {"rows": []}
            key = (day, days, tuple(codes), now.strftime("%Y%m%d%H%M"), m.fetch_status)
            if self.key == key:
                return self.result
            dates = [r[0] for r in conn.execute(
                "SELECT DISTINCT date FROM etf_intraday WHERE freq=5 AND date<? ORDER BY date DESC LIMIT ?",
                (day, days))]
            bars, five = defaultdict(dict), {}
            hist = {c: {1: [], 5: []} for c in codes}
            for freq in (1, 5):
                data = defaultdict(dict)
                for c, d, t, a in conn.execute(
                        "SELECT code,date,substr(dt,12,5),amount FROM etf_intraday "
                        "WHERE freq=? AND date BETWEEN ? AND ? AND amount IS NOT NULL",
                        (freq, dates[-1] if dates else day, day)):
                    if c in hist:
                        data[c, d][minute(t)] = a
                for c in codes:
                    hist[c][freq] = [data[c,d] for d in dates if (c,d) in data]
                    if freq == 1:
                        bars[c] = data[c,day]
                    else:
                        five[c] = data[c,day]
            cutoff = 900
            if day == str(now.date()) and now.hour < 15:
                cutoff = now.hour*60+now.minute-1
            for c in codes:
                item = series.get(c)
                if item and item["day"] == day:
                    fresh = live_bars(item["today"])
                    if max(fresh, default=0) > max(bars[c], default=0):
                        bars[c] = fresh
            ends = Counter(max((t for t in b if t <= cutoff), default=0) for b in bars.values())
            ends.pop(0, None)
            if not ends:
                return {"rows": []}
            end = ends.most_common(1)[0][0]
            ticks = [t for start in (570,780) for t in range(start+15,start+121,15) if t<=end]
            groups = defaultdict(list)
            for c in codes:
                groups[m.cfg.group_of(c)].append(c)
            direction = {c: b/(b+s) for c,b,s in conn.execute(
                "SELECT code,buy,sell FROM etf_direction WHERE date=? AND buy+sell>0", (day,))}
            totals = dict(conn.execute("SELECT code,amount FROM etf_daily WHERE date=? AND amount>0",(day,)))
            rows = []
            for group, members in groups.items():
                def stats(t, w):
                    return aggregate([compare(bars[c], hist[c], t, w, five[c]) for c in members])
                windows = {w: stats(end, w) for w in (1,5,15,30)}
                heat = [stats(t,15) for t in ticks]
                paired = [(totals[c],direction[c]) for c in members if c in direction and c in totals] if end==900 else [
                    (sum(v for t,v in bars[c].items() if t<=end),direction[c]) for c in members
                    if c in direction and end in bars[c] and max(bars[c]) <= end+1]
                total = sum(v for v,_ in paired)
                rows.append(dict(group=group, size=len(members), windows=windows, heat=heat,
                                 buy=sum(v*r for v,r in paired)/total if total else None,
                                 net=sum(v*(2*r-1) for v,r in paired) if total else None,
                                 directions=len(paired)))
            self.result = dict(day=day, clock=label(end), ticks=list(map(label,ticks)), rows=rows)
            self.key = key
            return self.result

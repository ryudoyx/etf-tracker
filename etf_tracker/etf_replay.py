"""ETF 盘中回放和历史同窗量能比较。"""

from datetime import datetime
from statistics import median
from threading import Thread

import requests

from .board_flow import CHINA
from .market_live import MarketLive


def window_ratios(today, history, threshold=2):
    ratios = []
    longest = 0
    for start, end in (("09:30", "11:30"), ("13:00", "15:00")):
        first, last = (int(t[:2]) * 60 + int(t[3:]) for t in (start, end))
        clocks = [f"{m // 60:02}:{m % 60:02}" for m in range(first, last + 1)]
        run_end = run_start = -1
        for i in range(15, len(clocks)):
            span = clocks[i-15:i+1]
            if not all(t in today for t in span):
                continue
            a, b = span[0], span[-1]
            previous = [day[b] - day[a] for day in history if all(t in day for t in span)]
            change = today[b] - today[a]
            if len(previous) < 2 or median(previous) <= 0 or change < 0:
                continue
            ratio = change / median(previous)
            ratios.append([a, b, ratio])
            if ratio >= threshold:
                if i-15 > run_end:
                    run_start = i-15
                run_end = i
                longest = max(longest, run_end-run_start)
    return ratios, longest


class EtfReplay:
    def __init__(self, monitor):
        self.monitor = monitor
        self.stop = monitor.market_live.stop
        self.thread = Thread(target=self._run, daemon=True)
        self.series = {}

    def _run(self):
        cfg = self.monitor.cfg
        feed = self.monitor.market_live
        with requests.Session() as session:
            session.headers.update({"User-Agent": "Mozilla/5.0"})
            while not self.stop.is_set():
                now = datetime.now(CHINA)
                clock = now.strftime("%H:%M")
                active = now.weekday() < 5 and ("09:30" <= clock <= "11:30" or "13:00" <= clock <= "15:05")
                indexes = {}
                for code in self.monitor.active_codes():
                    if self.stop.is_set():
                        return
                    if not active and code in self.series:
                        continue
                    try:
                        days = feed._index_minutes(session, code)
                        day = max(days)
                        if active and day != now.strftime("%Y%m%d"):
                            continue
                        history = [self._amounts(days[d]) for d in sorted(days, reverse=True)
                                   if d < day and "15:00" in days[d]][:4]
                        today = self._amounts(days[day])
                        if not today:
                            continue
                        ratios, longest = window_ratios(today, history)
                        idx = cfg.index_of(code)
                        if idx and idx not in indexes:
                            indexes[idx] = self._index_line(feed, session, idx, day)
                        self.series[code] = {
                            "name": cfg.name_of(code), "day": f"{day[:4]}-{day[4:6]}-{day[6:]}",
                            "today": sorted(today.items()), "previous": sorted(history[0].items()) if history else [],
                            "baseline_days": len(history), "windows": ratios,
                            "strongest": max(ratios, key=lambda row: row[2]) if ratios else None,
                            "longest": longest if ratios else None,
                            "index_code": idx, "index": indexes.get(idx, []),
                        }
                    except (requests.RequestException, ValueError, KeyError, TypeError):
                        continue
                self.stop.wait(60 - datetime.now(CHINA).second)

    @staticmethod
    def _amounts(rows):
        return {t: amount for t, (_, amount) in rows.items()
                if amount is not None and ("09:30" <= t <= "11:30" or "13:00" <= t <= "15:00")}

    @staticmethod
    def _index_line(feed: MarketLive, session, code, day):
        try:
            days = feed._index_minutes(session, code)
            previous = max(date for date in days if date < day)
            base = days[previous][max(days[previous])][0]
            return [[t, (price/base-1)*100] for t, (price, _) in sorted(days[day].items())] if base > 0 else []
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return []

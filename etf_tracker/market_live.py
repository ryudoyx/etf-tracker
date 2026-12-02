"""本地盘面采集。各数据源独立更新，金额为元。"""

from contextlib import closing
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
import json
import logging
import sqlite3
from statistics import median
from threading import Event, Thread

import requests

from .board_flow import CHINA

TENCENT = "https://web.ifzq.gtimg.cn/appstock/app/day/query"
SINA = "https://vip.stock.finance.sina.com.cn"
SINA_MARKET = SINA + "/quotes_service/api/json_v2.php/Market_Center."
EM_POOL = "https://push2ex.eastmoney.com/"
INDEXES = {"sh000300": "沪深300", "sh000905": "中证500", "sh000852": "中证1000"}
LOG = logging.getLogger(__name__)


def market_minute(clock):
    hour, minute = map(int, clock.split(":"))
    offset = hour * 60 + minute - 570
    return offset - 90 if clock >= "13:00" else offset


class MarketLive:
    def __init__(self, path):
        self.path = path
        self.stop = Event()
        self.errors = {}
        self.thread = Thread(target=self._run, daemon=True)
        self.sector_history = {}
        self.stock_count = None
        self.stock_count_day = None
        self.breadth_pages = {}
        self.pools = {}
        self.pool_cursor = 0
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS market_live (
                    section TEXT NOT NULL, minute TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (section, minute));
                CREATE TABLE IF NOT EXISTS turnover (
                    day TEXT NOT NULL, clock TEXT NOT NULL, amount REAL NOT NULL,
                    PRIMARY KEY (day, clock));
                CREATE TABLE IF NOT EXISTS sector_snapshot (
                    minute TEXT PRIMARY KEY, payload TEXT NOT NULL);
            """)
            day = datetime.now(CHINA).date().isoformat()
            self.sector_history = {(stamp[:10], stamp[11:]): json.loads(payload)
                                   for stamp, payload in db.execute("""
                                       SELECT minute, payload FROM sector_snapshot
                                       WHERE minute LIKE ? ORDER BY minute DESC LIMIT 11""", (day + " %",))}

    def _connect(self):
        return sqlite3.connect(self.path, timeout=5)

    @staticmethod
    def _get(session, url, params=None, referer=None):
        headers = {"Referer": referer} if referer else None
        result = session.get(url, params=params, headers=headers, timeout=(3, 4))
        result.raise_for_status()
        return result

    def _index_minutes(self, session, code):
        data = self._get(session, TENCENT, {"code": code, "_": int(datetime.now(CHINA).timestamp() // 60)}).json()["data"][code]["data"]
        days = {}
        for item in data:
            rows = {}
            for line in item["data"]:
                clock, price, _, *amount = line.split()
                rows[clock[:2] + ":" + clock[2:]] = (float(price), float(amount[0]) if amount else None)
            if rows:
                days[item["date"]] = rows
        return days

    def _turnover(self, session, now):
        sh = self._index_minutes(session, "sh000001")
        sz = self._index_minutes(session, "sz399001")
        today = now.strftime("%Y%m%d")
        rows = [(day, clock, sh[day][clock][1] + sz[day][clock][1])
                for day in sh.keys() & sz.keys()
                for clock in sh[day].keys() & sz[day].keys()
                if sh[day][clock][1] is not None and sz[day][clock][1] is not None]
        today_points = [(clock, amount) for day, clock, amount in rows if day == today]
        if not today_points:
            raise ValueError("腾讯无当日成交额")
        clock, amount = max(today_points)
        self._check_clock(now, clock)
        with closing(self._connect()) as db, db:
            db.executemany("INSERT OR REPLACE INTO turnover VALUES (?, ?, ?)", rows)
            db.execute("DELETE FROM turnover WHERE day < ?", ((now - timedelta(days=65)).strftime("%Y%m%d"),))
            prior = [row[0] for row in db.execute(
                "SELECT DISTINCT day FROM turnover WHERE day < ? ORDER BY day DESC LIMIT 20", (today,))]
            previous = db.execute("SELECT clock, amount FROM turnover WHERE day = ? ORDER BY clock",
                                  (prior[0] if prior else "",)).fetchall()
            baseline = list(db.execute("""SELECT amount FROM turnover
                WHERE clock = ? AND day < ? ORDER BY day DESC LIMIT 20""", (clock, today)))
            recent = db.execute("""
                SELECT close.day, close.amount, same.amount
                FROM turnover AS close
                LEFT JOIN turnover AS same ON same.day = close.day AND same.clock = ?
                WHERE close.day < ? AND close.clock = '15:00' AND close.amount > 0
                ORDER BY close.day DESC LIMIT 5
            """, (clock, today)).fetchall()
        yesterday = dict(previous).get(clock)
        progress = [at_clock / total for _, total, at_clock in recent
                    if at_clock is not None and 0 < at_clock <= total]
        is_close = clock == "15:00"
        forecast = amount if is_close else amount / median(progress) if len(progress) >= 2 and amount > 0 else None
        return clock, {"amount": amount, "yesterday": yesterday,
                       "median": median(row[0] for row in baseline) if baseline else None,
                       "forecast": forecast, "forecast_days": len(progress), "is_close": is_close,
                       "recent_totals": [[datetime.strptime(day, "%Y%m%d").date().isoformat(), total]
                                         for day, total, _ in recent],
                       "baseline_days": len(baseline), "today": sorted(today_points), "previous": previous}

    @staticmethod
    def _check_clock(now, clock):
        stamp = datetime.fromisoformat(f"{now.date()}T{clock}").replace(tzinfo=CHINA)
        if not -60 <= (now - stamp).total_seconds() <= 180:
            raise ValueError("行情时间戳过期")

    def _breadth(self, session, now):
        if self.stock_count_day != now.date():
            self.stock_count = int(self._get(session, SINA_MARKET + "getHQNodeStockCount", {"node": "hs_a"}).json())
            if self.stock_count < 4000:
                raise ValueError("新浪 A 股列表覆盖不足")
            self.stock_count_day = now.date()
            self.breadth_pages.clear()
        page_count = (self.stock_count + 99) // 100
        pages = {}
        clocks = {}

        def changes(page):
            if page not in pages:
                stocks = self._get(session, SINA_MARKET + "getHQNodeData", {
                    "node": "hs_a", "page": page, "num": 100, "sort": "changepercent", "asc": 1}).json()
                values = [float(row["changepercent"]) for row in stocks]
                expected = min(100, self.stock_count - 100 * (page - 1))
                if len(values) != expected or values != sorted(values):
                    raise ValueError("新浪涨跌排行缺页或排序异常")
                clock = max(row["ticktime"][:5] for row in stocks)
                self._check_clock(now, clock)
                clocks[page] = clock
                pages[page] = values
            return pages[page]

        def boundary(bisect):
            # 只读取零涨幅附近的排序页，缓存前一轮页码缩短下一轮查找。
            low, high = 1, page_count + 1
            hint = self.breadth_pages.get(bisect, (page_count + 1) // 2)
            while low < high:
                page = hint if low <= hint < high else (low + high) // 2
                if bisect(changes(page), 0) == len(changes(page)):
                    low = page + 1
                else:
                    high = page
            self.breadth_pages[bisect] = min(low, page_count)
            if low > page_count:
                return self.stock_count
            return (low - 1) * 100 + bisect(changes(low), 0)

        down = boundary(bisect_left)
        non_up = boundary(bisect_right)
        if non_up < down:
            raise ValueError("新浪排序页更新不同步")
        ranks = [(self.stock_count - 1) // 2, self.stock_count // 2]
        middle = median(changes(rank // 100 + 1)[rank % 100] for rank in ranks)
        return min(clocks.values()), {"up": self.stock_count - non_up, "down": down,
                                     "flat": non_up - down, "count": self.stock_count,
                                     "median": middle}

    def _indices(self, session, now):
        today = now.strftime("%Y%m%d")
        lines = []
        prices = {}
        for code, name in INDEXES.items():
            days = self._index_minutes(session, code)
            previous = max(day for day in days if day < today)
            base = days[previous][max(days[previous])][0]
            clock = max(days[today])
            self._check_clock(now, clock)
            prices[code] = (clock, days[today][clock][0])
            lines.append({"name": name, "points": [[t, (p / base - 1) * 100]
                          for t, (p, _) in sorted(days[today].items())]})
        return min(clock for clock, _ in prices.values()), {"lines": lines, "spot": list(prices["sh000852"])}

    def _basis(self, session, now, spot):
        result = self._get(session, "https://hq.sinajs.cn/list=nf_IM0", referer="https://finance.sina.com.cn/")
        fields = result.text.split('"')[1].split(",")
        clock = fields[37][:5]
        if fields[36] != now.date().isoformat():
            raise ValueError("新浪 IM 行情日期过期")
        self._check_clock(now, clock)
        if abs(market_minute(clock) - market_minute(spot[0])) > 1:
            raise ValueError("期现时间不同步")
        last = float(fields[3])
        if last <= 0 or spot[1] <= 0:
            raise ValueError("无有效期现价格")
        return min(clock, spot[0]), {"future": last, "spot": spot[1], "points": last - spot[1],
                                      "pct": (last / spot[1] - 1) * 100}

    def _sentiment(self, session, now):
        endpoints = (
            ("limit_up", "getTopicZTPool", "fbt:asc"),
            ("limit_down", "getTopicDTPool", "fund:asc"),
            ("broken", "getTopicZBPool", "fbt:asc"),
            ("yesterday", "getYesterdayZTPool", "zs:desc"),
        )
        # 每轮只请求两个池，两个池之间留出间隔。
        start = self.pool_cursor
        self.pool_cursor = (start + 2) % len(endpoints)
        day = now.strftime("%Y%m%d")
        for index, (key, endpoint, sort) in enumerate(endpoints[start:start + 2]):
            if index and self.stop.wait(1.2):
                break
            try:
                data = self._get(session, EM_POOL + endpoint, {
                    "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt",
                    "Pageindex": 0, "pagesize": 10000, "sort": sort, "date": day,
                }, "https://quote.eastmoney.com/").json()["data"]
                if str(data["qdate"]) == day and isinstance(data["pool"], list):
                    self.pools[key] = (now, data["pool"])
            except (requests.RequestException, KeyError, TypeError, ValueError):
                LOG.debug("涨跌停池 %s 更新失败", key, exc_info=True)
        fresh = {key: (stamp, pool) for key, (stamp, pool) in self.pools.items()
                 if (now - stamp).total_seconds() < 240}
        if not fresh:
            raise ValueError("无当日涨跌停池")
        values = {key: {"value": len(pool), "clock": stamp.strftime("%H:%M")}
                  for key, (stamp, pool) in fresh.items()}
        if "limit_up" in fresh:
            stamp, pool = fresh["limit_up"]
            values["highest"] = {"value": max((int(row.get("lbc", 0)) for row in pool), default=0),
                                 "clock": stamp.strftime("%H:%M")}
        if "yesterday" in fresh:
            stamp, pool = fresh["yesterday"]
            changes = [float(row["zdp"]) for row in pool if isinstance(row.get("zdp"), (int, float))]
            values["yesterday"] = {"value": sum(changes) / len(changes) if changes else None,
                                   "clock": stamp.strftime("%H:%M"), "count": len(changes)}
        return max(stamp for stamp, _ in fresh.values()).strftime("%H:%M"), values

    def _sectors(self, session, now):
        response = self._get(session, SINA + "/q/view/newSinaHy.php")
        data = json.loads(response.text.split("=", 1)[1].strip().rstrip(";"))
        clock = now.strftime("%H:%M")
        key = str(now.date()), clock
        rows = {}
        for record in data.values():
            code, name, count, _, _, change, _, amount, *_ = record.split(",")
            rows[code] = {"code": code, "name": name, "count": int(count),
                          "change": float(change), "amount": float(amount)}
        if not rows:
            raise ValueError("新浪行业快照为空")
        self.sector_history[key] = rows
        day = key[0]
        self.sector_history = {stamp: data for stamp, data in self.sector_history.items()
                               if stamp[0] == day and 0 <= market_minute(clock) - market_minute(stamp[1]) <= 10}
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO sector_snapshot VALUES (?, ?)",
                       (f"{day} {clock}", json.dumps(rows, ensure_ascii=False)))
            db.execute("""DELETE FROM sector_snapshot WHERE minute NOT IN (
                SELECT minute FROM sector_snapshot ORDER BY minute DESC LIMIT 11)""")
        minute = market_minute(clock)
        baselines = {market_minute(t): group for (_, t), group in self.sector_history.items()}
        before = baselines.get(minute - 5)
        # 以最近 5 个交易分钟的涨跌幅变化排行，成交额与此前同长度区间比较。
        ranking = []
        for code, row in rows.items():
            if before and code in before:
                earlier = baselines.get(minute - 10, {}).get(code)
                old_amount = before[code]["amount"]
                last_amount = row["amount"] - old_amount
                old_window = old_amount - earlier["amount"] if earlier else 0
                ranking.append({**row, "speed": row["change"] - before[code]["change"],
                                "ratio": last_amount / old_window if last_amount >= 0 and old_window > 0 else None,
                                "window_amount": last_amount if last_amount >= 0 else None})
        ranking.sort(key=lambda row: row["speed"], reverse=True)
        selected = ranking[:5] + ranking[-5:][::-1] if len(ranking) >= 10 else ranking
        low_clock = (now - timedelta(minutes=3)).strftime("%H:%M:%S")
        high_clock = (now + timedelta(minutes=1)).strftime("%H:%M:%S")
        for row in selected:
            if self.stop.is_set():
                break
            try:
                stocks = []
                for page in range(1, (row["count"] + 99) // 100 + 1):
                    stocks.extend(self._get(session, SINA_MARKET + "getHQNodeData",
                                           {"node": row["code"], "page": page, "num": 100,
                                            "sort": "code", "asc": 1}).json())
                active = {stock["symbol"]: float(stock["changepercent"]) for stock in stocks
                          if low_clock <= stock["ticktime"] <= high_clock}
                if active and len(active) >= 0.7 * row["count"]:
                    row["up_ratio"] = sum(change > 0 for change in active.values()) / len(active)
                    row["quoted_count"] = len(active)
            except (requests.RequestException, ValueError, KeyError, TypeError):
                LOG.debug("行业成分股 %s 更新失败", row["code"], exc_info=True)
        return clock, {"rows": selected, "ready": bool(before)}

    def _update(self, session, now, section, fetch, *args):
        try:
            clock, payload = fetch(session, now, *args)
            with closing(self._connect()) as db, db:
                db.execute("INSERT OR REPLACE INTO market_live VALUES (?, ?, ?)",
                           (section, f"{now.date()} {clock}", json.dumps(payload, ensure_ascii=False)))
                keep_since = (now - timedelta(days=14)).date().isoformat() if section in {"breadth", "basis"} else f"{now.date()} {clock}"
                db.execute("DELETE FROM market_live WHERE section = ? AND minute < ?", (section, keep_since))
            self.errors.pop(section, None)
            return payload
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError, sqlite3.Error) as exc:
            self.errors[section] = "行情暂未更新"
            LOG.debug("盘面 %s 更新失败: %s", section, exc)

    def _run(self):
        with requests.Session() as session:
            session.headers.update({"User-Agent": "Mozilla/5.0"})
            confirmed_day = None
            while not self.stop.is_set():
                now = datetime.now(CHINA)
                clock = now.strftime("%H:%M")
                if now.weekday() < 5 and ("09:30" <= clock <= "11:30" or "13:00" <= clock <= "15:01"):
                    for section, fetch in (("turnover", self._turnover), ("breadth", self._breadth),
                                           ("indices", self._indices),
                                           ("sentiment", self._sentiment), ("sectors", self._sectors)):
                        if self.stop.is_set():
                            return
                        now = datetime.now(CHINA)
                        if section in {"breadth", "sectors"} and confirmed_day != now.date():
                            self.errors[section] = "等待当日交易行情"
                            continue
                        result = self._update(session, now, section, fetch)
                        if result and section in {"turnover", "indices"}:
                            confirmed_day = now.date()
                        if section == "indices" and result:
                            self._update(session, now, "basis", self._basis, result["spot"])
                self.stop.wait(60 - datetime.now(CHINA).second)

    def view(self):
        with closing(self._connect()) as db:
            latest = db.execute("""SELECT section, minute, payload FROM market_live
                WHERE (section, minute) IN (SELECT section, max(minute) FROM market_live GROUP BY section)""").fetchall()
            history = {}
            for section, stamp, _ in latest:
                if section not in {"breadth", "basis"}:
                    continue
                history[section] = [[t, json.loads(v)] for t, v in db.execute("""
                    SELECT substr(minute, 12), payload FROM market_live
                    WHERE section = ? AND minute LIKE ? ORDER BY minute""", (section, stamp[:10] + " %"))]
        return {"sections": {section: {"at": stamp, "data": json.loads(payload)}
                             for section, stamp, payload in latest},
                "history": history, "errors": self.errors.copy()}

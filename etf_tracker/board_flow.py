"""东财行业板块主力净流入，金额单位为元。"""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import logging
import math
import re
import sqlite3
from threading import Event, Lock, Thread

import requests

CHINA = timezone(timedelta(hours=8))
BASE = "https://push2.eastmoney.com/api/qt"
RELAY = "https://www.douzhier.cn/api"
LOG = logging.getLogger(__name__)


class BoardFlow:
    def __init__(self, path):
        self.path = path
        self.stop = Event()
        self.error = ""
        self.rankings = {}
        self.ranking_error = ""
        self.tier_lock = Lock()
        self.tier_cache = {}
        self.thread = Thread(target=self._run, daemon=True)
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS board_flow (
                minute TEXT NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL,
                amount REAL NOT NULL, PRIMARY KEY (minute, code))""")
            db.execute("""CREATE TABLE IF NOT EXISTS board_flow_snapshots (
                minute TEXT PRIMARY KEY, source TEXT NOT NULL)""")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def tiers(self, code, day):
        now = datetime.now(CHINA)
        market = code == "market"
        if (not market and not re.fullmatch(r"BK\d{4,6}", code)) or day != now.date().isoformat():
            return {"error": "四档分时仅提供当日行情"}
        with self.tier_lock:
            minute = now.strftime("%Y-%m-%d %H:%M")
            cached = self.tier_cache.get(code)
            if cached and cached[0] == minute:
                return cached[1]
            try:
                with requests.Session() as session:
                    params = {
                        "lmt": 0, "secid": "1.000001" if market else f"90.{code}",
                        "fields1": "f1,f2,f3" if market else "f1,f2,f3,f7",
                        "fields2": "f51,f52,f53,f54,f55,f56",
                    }
                    if market:
                        params["secid2"] = "0.399001"
                        response = session.get("https://emdatah5.eastmoney.com/dc/ZJLX/getZJLKXData",
                                               params=params, timeout=6)
                        response.raise_for_status()
                        data = response.json()["data"]
                    else:
                        params["klt"] = 1
                        data = self._get(session, "stock/fflow/kline/get", params)
                points = {}
                for line in data.get("klines") or []:
                    stamp, _, small, medium, large, extra = line.split(",")
                    if not stamp.startswith(day + " "):
                        continue
                    values = [float(value) for value in (extra, large, medium, small)]
                    if all(math.isfinite(value) for value in values):
                        points[stamp[11:]] = values
                if not points or data.get("code") != ("000001" if market else code):
                    raise ValueError("无当日四档分钟行情")
                payload = {"name": "沪深两市合计" if market else data["name"], "date": day,
                           "source": "东方财富直连",
                           "points": [[clock, *values] for clock, values in sorted(points.items())]}
            except (requests.RequestException, ValueError, KeyError, TypeError):
                previous = cached[1] if cached and cached[1].get("date") == day else {}
                if market:
                    payload = {**previous, "error": "沪深两市四档数据暂未更新"}
                    self.tier_cache[code] = (minute, payload)
                    return payload
                try:
                    with requests.Session() as session:
                        data = self._relay_get(session, "flows", {"codes": code})
                    stamp = datetime.fromtimestamp(data["time"], CHINA)
                    values = [float(data["flows"][key]) for key in ("xl", "l", "m", "s")]
                    if data.get("n") != 1 or stamp.date() != now.date() or not all(map(math.isfinite, values)):
                        raise ValueError("备用快照无当日四档资金")
                    points = {row[0]: row for row in previous.get("points", [])}
                    clock = stamp.strftime("%H:%M")
                    points.setdefault(clock, [clock, *values])
                    payload = {"date": day, "source": "东方财富 · 斗志人转发",
                               "points": [points[t] for t in sorted(points)]}
                except (requests.RequestException, ValueError, KeyError, TypeError):
                    payload = {**previous, "error": "四档数据暂未更新"}
            self.tier_cache[code] = (minute, payload)
            return payload

    def _get(self, session, endpoint, params):
        response = session.get(f"{BASE}/{endpoint}", params=params, timeout=6)
        response.raise_for_status()
        result = response.json()
        if result.get("rc") != 0 or not result.get("data"):
            raise ValueError("东财未返回板块数据")
        return result["data"]

    def _snapshot(self, session, now):
        rows = {}
        for direction in (1, 0):
            data = self._get(session, "clist/get", {
                "pn": 1, "pz": 100, "po": direction, "np": 1, "fltt": 2,
                "invt": 2, "fid": "f62", "fs": "m:90+t:2",
                "fields": "f12,f14,f62,f124",
            })
            for item in data.get("diff") or []:
                if not isinstance(item.get("f62"), (float, int)) or not isinstance(item.get("f124"), (float, int)):
                    continue
                stamp = datetime.fromtimestamp(item["f124"], CHINA)
                if stamp.date() == now.date() and abs((now - stamp).total_seconds()) <= 120:
                    rows[item["f12"]] = (now.strftime("%Y-%m-%d %H:%M"), item["f12"], item["f14"], item["f62"])
            if direction == 1 and self.stop.wait(1.2):
                return []
        if not rows:
            raise ValueError("东财未返回当前交易时段的快照")
        return self._save_snapshot(rows.values(), "东方财富直连")

    def _save_snapshot(self, rows, source):
        rows = list(rows)
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM board_flow WHERE minute = ?", (rows[0][0],))
            db.executemany("INSERT INTO board_flow VALUES (?, ?, ?, ?)", rows)
            db.execute("INSERT OR REPLACE INTO board_flow_snapshots VALUES (?, ?)", (rows[0][0], source))
            db.execute("""DELETE FROM board_flow WHERE minute < (
                SELECT substr(minute, 1, 10) FROM board_flow GROUP BY substr(minute, 1, 10)
                ORDER BY substr(minute, 1, 10) DESC LIMIT 1 OFFSET 9)""")
            db.execute("DELETE FROM board_flow_snapshots WHERE minute < (SELECT min(minute) FROM board_flow)")
        return self._leaders(rows)

    def _relay_get(self, session, endpoint, params):
        response = session.get(f"{RELAY}/{endpoint}", params=params, timeout=6)
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise ValueError("备用通道未返回板块数据")
        return data

    def _relay_snapshot(self, session, now):
        data = self._relay_get(session, "rank", {"period": "today"})
        if not isinstance(data.get("time"), (int, float)) or data.get("stale"):
            raise ValueError("备用快照无有效更新时间")
        stamp = datetime.fromtimestamp(data["time"], CHINA)
        if stamp.date() != now.date() or abs((now - stamp).total_seconds()) > 120:
            raise ValueError("备用快照已过期")
        minute = stamp.strftime("%Y-%m-%d %H:%M")
        rows = [(minute, code, name, amount) for name, amount, code in data["rows"]
                if isinstance(amount, (int, float)) and math.isfinite(amount)
                and isinstance(name, str) and isinstance(code, str) and re.fullmatch(r"BK\d+", code)]
        if not rows:
            raise ValueError("备用快照为空")
        return self._save_snapshot(rows, "东方财富 · 斗志人转发")

    def _relay_backfill(self, session, leaders):
        minute = leaders[0][0]
        day = minute[:10]
        data = self._relay_get(session, "history", {"codes": ",".join(row[1] for row in leaders)})
        if data.get("date") != day:
            return set()
        points = {}
        for _, code, name, _ in leaders:
            for clock, amount in data.get("curves", {}).get(code, []):
                if re.fullmatch(r"\d{2}:\d{2}", clock) and isinstance(amount, (int, float)) and math.isfinite(amount):
                    stamp = f"{day} {clock}"
                    if stamp < minute:
                        points[stamp, code] = (stamp, code, name, amount)
        with closing(self._connect()) as db, db:
            db.executemany("INSERT OR IGNORE INTO board_flow VALUES (?, ?, ?, ?)", points.values())
        return {code for _, code in points}

    @staticmethod
    def _leaders(rows):
        ranked = sorted(rows, key=lambda row: (-row[3], row[1]))
        return [row for row in ranked if row[3] > 0][:8] + [
            row for row in reversed(ranked) if row[3] < 0][:8]

    def _backfill(self, session, row):
        minute, code, name, _ = row
        data = self._get(session, "stock/fflow/kline/get", {
            "lmt": 0, "klt": 1, "secid": f"90.{code}", "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56",
        })
        points = []
        for line in data.get("klines") or []:
            stamp, amount, *_ = line.split(",")
            value = float(amount)
            if stamp[:10] == minute[:10] and stamp <= minute and math.isfinite(value):
                points.append((stamp, code, name, value))
        with closing(self._connect()) as db, db:
            db.executemany("INSERT OR IGNORE INTO board_flow VALUES (?, ?, ?, ?)", points)
        return bool(points)

    def _run(self):
        with requests.Session() as session, requests.Session() as ranking_session:
            session.trust_env = False
            session.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"})
            attempted = {}
            day = None
            next_direct = 0
            while not self.stop.is_set():
                now = datetime.now(CHINA)
                clock = now.strftime("%H:%M")
                if now.date() != day:
                    attempted.clear()
                    day = now.date()
                if now.weekday() < 5 and ("09:30" <= clock <= "11:30" or "13:00" <= clock <= "15:01"):
                    try:
                        direct = now.timestamp() >= next_direct
                        if direct:
                            try:
                                leaders = self._snapshot(session, now)
                            except (ValueError, requests.RequestException):
                                next_direct = now.timestamp() + 600
                                direct = False
                        if not direct:
                            leaders = self._relay_snapshot(session, datetime.now(CHINA))
                        self.error = ""
                        pending = [row for row in leaders if attempted.get((direct, row[1]), 0) < 2]
                        if pending and not direct:
                            if self.stop.wait(1.2):
                                return
                            for _, code, _, _ in pending:
                                attempted[direct, code] = attempted.get((direct, code), 0) + 1
                            try:
                                for code in self._relay_backfill(session, pending):
                                    attempted[direct, code] = 2
                            except (ValueError, KeyError, TypeError, requests.RequestException):
                                LOG.debug("备用通道分钟补齐失败", exc_info=True)
                        if direct:
                            pending.sort(key=lambda row: attempted.get((direct, row[1]), 0))
                            for row in pending[:2]:
                                if self.stop.wait(1.2):
                                    return
                                code = row[1]
                                attempted[direct, code] = attempted.get((direct, code), 0) + 1
                                try:
                                    if self._backfill(session, row):
                                        attempted[direct, code] = 2
                                except (ValueError, requests.RequestException):
                                    LOG.debug("东财 %s 分钟补齐失败", code, exc_info=True)
                    except (ValueError, KeyError, TypeError, requests.RequestException, sqlite3.Error) as exc:
                        self.error = "板块资金数据暂未更新"
                        LOG.debug("板块资金快照失败: %s", exc)
                    if not self.stop.is_set():
                        try:
                            self._update_rankings(ranking_session)
                            self.ranking_error = ""
                        except (ValueError, KeyError, TypeError, requests.RequestException) as exc:
                            self.ranking_error = "排行暂未更新"
                            LOG.debug("板块四档排行抓取失败: %s", exc)
                self.stop.wait(60 - datetime.now(CHINA).second)

    def _update_rankings(self, session):
        url = "https://emdatah5.eastmoney.com/dc/ZJLX/getZDYLBData"
        groups = {}
        timestamps = []
        for key, field, direction in (
            ("large_in", "f62", 1), ("large_out", "f62", 0),
            ("small_in", "f84", 1), ("small_out", "f84", 0),
        ):
            if groups and self.stop.wait(1.2):
                return
            response = session.get(url, params={
                "pn": 1, "pz": 10, "po": direction, "fid": field,
                "fs": "m:90+t:2", "fields": "f12,f14,f62,f84,f124",
            }, timeout=5)
            response.raise_for_status()
            data = response.json()["data"]["diff"]
            rows = data.values() if isinstance(data, dict) else data
            now = datetime.now(CHINA)
            candidates = []
            group_times = []
            for row in rows:
                stamp = datetime.fromtimestamp(row["f124"], CHINA)
                amount = row.get(field)
                if stamp.date() != now.date() or abs((now - stamp).total_seconds()) > 180:
                    continue
                if not isinstance(amount, (int, float)) or not math.isfinite(amount):
                    continue
                group_times.append(stamp)
                if (direction and amount > 0) or (not direction and amount < 0):
                    candidates.append({"code": row["f12"], "name": row["f14"], "amount": amount})
            if not group_times:
                raise ValueError("无当日有效排行数据")
            groups[key] = sorted(candidates, key=lambda row: row["amount"], reverse=bool(direction))[:5]
            timestamps.append(min(group_times))
        self.rankings = {"at": min(timestamps).strftime("%Y-%m-%d %H:%M"), "groups": groups}

    def view(self, requested_day):
        now = datetime.now(CHINA)
        with closing(self._connect()) as db:
            dates = [row[0] for row in db.execute(
                "SELECT DISTINCT substr(minute, 1, 10) AS day FROM board_flow ORDER BY day DESC LIMIT 10")]
            day = requested_day if requested_day in dates else (dates[0] if dates else "")
            latest = db.execute("SELECT max(minute) FROM board_flow WHERE minute LIKE ?", (day + " %",)).fetchone()[0]
            source = db.execute("SELECT source FROM board_flow_snapshots WHERE minute = ?", (latest,)).fetchone()
            leaders = self._leaders(db.execute(
                "SELECT minute, code, name, amount FROM board_flow WHERE minute = ?", (latest,)))
            series = [{
                "code": code, "name": name, "amount": amount,
                "points": list(db.execute("""SELECT substr(minute, 12), amount FROM board_flow
                    WHERE code = ? AND minute LIKE ? ORDER BY minute""", (code, day + " %"))),
            } for _, code, name, amount in leaders]
        clock = now.strftime("%H:%M")
        active = now.weekday() < 5 and ("09:30" <= clock <= "11:30" or "13:00" <= clock <= "15:01")
        return {"dates": dates, "date": day, "latest": latest, "series": series, "active": active,
                "source": source[0] if source else "",
                "rankings": self.rankings, "ranking_error": self.ranking_error,
                "error": self.error if active and (not requested_day or day == now.date().isoformat()) else ""}

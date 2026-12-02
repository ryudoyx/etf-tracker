"""SQLite 落库。所有写入都是幂等 upsert，重复跑同一天不会产生脏数据。

volume 单位统一为"股"，amount 单位统一为"元"。
"""

from __future__ import annotations

import datetime as dt
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .sources import Bar, now_stamp

# 计划任务 15:30 跑；过了这个点还没有当天收盘后的成功抓取，才算"漏了一天"
FETCH_DUE = dt.time(16, 0)
MARKET_CLOSE = dt.time(15, 0)

SCHEMA = """
CREATE TABLE IF NOT EXISTS etf_daily (
    code          TEXT NOT NULL,
    date          TEXT NOT NULL,
    open          REAL,
    high          REAL,
    low           REAL,
    close         REAL,
    volume        REAL,          -- 股
    amount        REAL,          -- 元
    turnover_rate REAL,          -- %
    src           TEXT,
    updated_at    TEXT,
    PRIMARY KEY (code, date)
);

CREATE TABLE IF NOT EXISTS etf_intraday (
    code       TEXT NOT NULL,
    freq       INTEGER NOT NULL,  -- 分钟
    dt         TEXT NOT NULL,     -- bar 收盘时刻 'YYYY-MM-DD HH:MM:SS'
    date       TEXT NOT NULL,     -- 交易日，方便按日聚合
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    volume     REAL,
    amount     REAL,
    src        TEXT,
    updated_at TEXT,
    PRIMARY KEY (code, freq, dt)
);

CREATE INDEX IF NOT EXISTS ix_intraday_date ON etf_intraday (date, freq, code);
CREATE INDEX IF NOT EXISTS ix_daily_date    ON etf_daily (date);

-- 界面上改的设置存这儿，config.yaml 只当初始值。
-- 不写回 yaml 是为了保住里面那些注释说明。
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS alerts (
    fired_at TEXT,
    date     TEXT,
    time     TEXT,
    kind     TEXT,      -- surge / basket / tail
    code     TEXT,      -- basket 类是组名
    ratio    REAL,
    amount   REAL,
    message  TEXT
);

CREATE INDEX IF NOT EXISTS ix_alerts_date ON alerts (date, kind);

CREATE TABLE IF NOT EXISTS fetch_log (
    run_at    TEXT,
    kind      TEXT,
    code      TEXT,
    freq      INTEGER,
    n_rows    INTEGER,
    ok        INTEGER,
    message   TEXT
);

-- 交易所公布的每日份额（T+1 披露），见 shares.py
CREATE TABLE IF NOT EXISTS etf_shares (
    code       TEXT NOT NULL,
    date       TEXT NOT NULL,
    shares     REAL,          -- 份
    src        TEXT,          -- sse / szse
    updated_at TEXT,
    PRIMARY KEY (code, date)
);

-- 每天的外盘/内盘（手，腾讯口径）。盘中每轮覆盖写，收盘后留下的就是全天值，
-- 攒着以后按每只 ETF 自己的常态判断偏买偏卖。见 watch.Watcher._attach_direction
CREATE TABLE IF NOT EXISTS etf_direction (
    code       TEXT NOT NULL,
    date       TEXT NOT NULL,
    buy        REAL,          -- 外盘（主动买）
    sell       REAL,          -- 内盘（主动卖）
    updated_at TEXT,
    PRIMARY KEY (code, date)
);

-- 各 ETF 跟踪指数的日线（新浪），共振的方向因子和盘中溢价拿它当参照。见 market.py
CREATE TABLE IF NOT EXISTS index_daily (
    code       TEXT NOT NULL,     -- sh000300 等
    date       TEXT NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    updated_at TEXT,
    PRIMARY KEY (code, date)
);

-- 两市成交额（元）：上证综指 + 深证综指成交额，≈ 沪深全市场。共振"成交额热度"灯
CREATE TABLE IF NOT EXISTS market_turnover (
    date       TEXT PRIMARY KEY,
    sh_amount  REAL,
    sz_amount  REAL,
    src        TEXT,
    updated_at TEXT
);

-- 两市融资余额（元，T+1 公布）。共振"融资杠杆"灯
CREATE TABLE IF NOT EXISTS market_margin (
    date        TEXT PRIMARY KEY,
    fin_balance REAL,          -- 融资余额
    fin_buy     REAL,          -- 当日融资买入额
    src         TEXT,
    updated_at  TEXT
);
"""


# Do not invent availability timestamps for existing history. Only a later actual
# insert/update records when a row was first observed by this installation.
SCHEMA += """
CREATE TABLE IF NOT EXISTS data_availability (
    dataset TEXT NOT NULL, code TEXT NOT NULL, date TEXT NOT NULL,
    first_seen TEXT NOT NULL, PRIMARY KEY(dataset,code,date)
);
"""

# Replace existing triggers too: CREATE IF NOT EXISTS would leave old databases
# broken. The outer UPSERT's conflict policy can override trigger OR IGNORE;
# explicitly skip existing keys so that no constraint conflict occurs at all.
# SQLite serializes writers, so the check and insert are in the same write lock.
for _dataset, _code in (("etf_shares", "NEW.code"), ("market_margin", "''")):
    for _event in ("INSERT", "UPDATE"):
        _name = f"availability_{_dataset}_{_event.lower()}"
        SCHEMA += f"""
DROP TRIGGER IF EXISTS {_name};
CREATE TRIGGER {_name}
AFTER {_event} ON {_dataset} BEGIN
    INSERT INTO data_availability(dataset,code,date,first_seen)
    SELECT '{_dataset}', {_code}, NEW.date,
           strftime('%Y-%m-%d %H:%M:%S','now','+8 hours')
    WHERE NOT EXISTS (
        SELECT 1 FROM data_availability
        WHERE dataset='{_dataset}' AND code={_code} AND date=NEW.date
    );
END;
"""

class Store:
    def __init__(self, path: str | Path, *, multithread: bool = False):
        """multithread=True 供 web 服务用 —— 后台监控线程和 HTTP 线程共用一个连接，
        sqlite3 默认会拒绝跨线程访问，得放开并自己加锁保护写入。"""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        options = {"cached_statements": 0} if multithread else {}
        # CPython 3.12 can return inconsistent rows when threads share a cached statement.
        self.conn = sqlite3.connect(self.path, check_same_thread=not multithread, **options)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        # Install all four replacement triggers atomically, including on old DBs.
        try:
            self.conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
        except Exception:
            self.conn.rollback()
            self.conn.close()
            raise

    @contextmanager
    def tx(self):
        with self._lock:
            try:
                yield self.conn
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    # -- 写入 ---------------------------------------------------------------

    def upsert_daily(
        self,
        bars: list[Bar],
        src: str,
        extra: dict[str, dict] | None = None,
        *,
        keep_existing_amount: bool = True,
    ) -> int:
        """写日线。

        keep_existing_amount=True 时，新数据 amount 为空不会覆盖掉库里已有的值
        （新浪日线不给成交额，别让它把东财补的成交额抹掉）。
        """
        extra = extra or {}
        now = now_stamp()
        rows = [
            (
                b.code, b.dt, b.open, b.high, b.low, b.close, b.volume, b.amount,
                extra.get(b.dt, {}).get("turnover_rate"), src, now,
            )
            for b in bars
        ]
        amount_expr = (
            "COALESCE(excluded.amount, etf_daily.amount)"
            if keep_existing_amount
            else "excluded.amount"
        )
        sql = f"""
            INSERT INTO etf_daily
                (code,date,open,high,low,close,volume,amount,turnover_rate,src,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(code,date) DO UPDATE SET
                open=excluded.open, high=excluded.high, low=excluded.low,
                close=excluded.close, volume=excluded.volume,
                amount={amount_expr},
                turnover_rate=COALESCE(excluded.turnover_rate, etf_daily.turnover_rate),
                src=excluded.src, updated_at=excluded.updated_at
        """
        with self.tx() as c:
            c.executemany(sql, rows)
        return len(rows)

    def fill_daily_amount(self, code: str, amounts: dict[str, float]) -> int:
        """只回填成交额，不动其他字段。"""
        now = now_stamp()
        rows = [(a, now, code, d) for d, a in amounts.items()]
        with self.tx() as c:
            cur = c.executemany(
                "UPDATE etf_daily SET amount=?, updated_at=? "
                "WHERE code=? AND date=? AND amount IS NULL",
                rows,
            )
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    def upsert_intraday(self, bars: list[Bar], freq: int, src: str) -> int:
        now = now_stamp()
        rows = [
            (b.code, freq, b.dt, b.dt[:10], b.open, b.high, b.low, b.close,
             b.volume, b.amount, src, now)
            for b in bars
        ]
        with self.tx() as c:
            c.executemany(
                """
                INSERT INTO etf_intraday
                    (code,freq,dt,date,open,high,low,close,volume,amount,src,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(code,freq,dt) DO UPDATE SET
                    open=excluded.open, high=excluded.high, low=excluded.low,
                    close=excluded.close, volume=excluded.volume,
                    amount=excluded.amount, src=excluded.src,
                    updated_at=excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def insert_intraday_missing(self, bars: list[Bar], freq: int, src: str) -> int:
        """只补库里没有的 bar，已有的（新浪抓的）一根不动。返回实际补进去的根数。"""
        now = now_stamp()
        rows = [
            (b.code, freq, b.dt, b.dt[:10], b.open, b.high, b.low, b.close,
             b.volume, b.amount, src, now)
            for b in bars
        ]
        with self.tx() as c:
            before = c.total_changes
            c.executemany(
                "INSERT INTO etf_intraday "
                "(code,freq,dt,date,open,high,low,close,volume,amount,src,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(code,freq,dt) DO NOTHING",
                rows,
            )
            return c.total_changes - before

    def upsert_shares(self, rows: list[tuple[str, str, float, str]]) -> int:
        """rows: [(code, date, 份额, src)]。同一天重复抓会覆盖（交易所偶尔更正）。"""
        now = now_stamp()
        with self.tx() as c:
            c.executemany(
                "INSERT INTO etf_shares (code,date,shares,src,updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(code,date) DO UPDATE SET shares=excluded.shares, "
                "src=excluded.src, updated_at=excluded.updated_at",
                [(code, d, s, src, now) for code, d, s, src in rows],
            )
        return len(rows)

    def share_dates(self, code: str) -> set[str]:
        return {r[0] for r in self.conn.execute(
            "SELECT date FROM etf_shares WHERE code=?", (code,))}

    def share_flows(self, codes: list[str], since: str | None = None) -> dict[str, list[dict]]:
        """每只 ETF 按日期升序的 [{date, shares, close, vwap, d_shares, flow, split}]。

        成交均价取日线的 成交额/成交量；since 之前多取几天，保证第一天也有"前一天"可比。
        """
        from .shares import flows

        q = ("SELECT s.code, s.date, s.shares, d.close, "
             "       CASE WHEN d.volume > 0 AND d.amount > 0 THEN d.amount / d.volume END, "
             "       (SELECT d2.close FROM etf_daily d2 WHERE d2.code = s.code AND d2.date > s.date "
             "         ORDER BY d2.date LIMIT 1) "
             "  FROM etf_shares s LEFT JOIN etf_daily d ON d.code = s.code AND d.date = s.date "
             f" WHERE s.code IN ({','.join('?' * len(codes))})")
        params: list = list(codes)
        if since:
            q += " AND s.date >= ?"
            params.append((dt.date.fromisoformat(since) - dt.timedelta(days=15)).isoformat())
        q += " ORDER BY s.code, s.date"
        by_code: dict[str, list[dict]] = {}
        for code, date, shares, close, vwap, next_close in self.conn.execute(q, params):
            by_code.setdefault(code, []).append(
                {"date": date, "shares": shares, "close": close, "vwap": vwap,
                 "next_close": next_close})
        out = {}
        for code, rows in by_code.items():
            rows = flows(rows)
            out[code] = [r for r in rows if not since or r["date"] >= since]
        return out

    def upsert_index_daily(self, bars: list[Bar]) -> int:
        now = now_stamp()
        with self.tx() as c:
            c.executemany(
                "INSERT INTO index_daily (code,date,open,high,low,close,updated_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(code,date) DO UPDATE SET "
                "open=excluded.open, high=excluded.high, low=excluded.low, "
                "close=excluded.close, updated_at=excluded.updated_at",
                [(b.code, b.dt, b.open, b.high, b.low, b.close, now) for b in bars],
            )
        return len(bars)

    def upsert_turnover(self, rows: list[tuple[str, float, float]], src: str) -> int:
        """rows: [(date, 沪市成交额, 深市成交额)]，单位元。"""
        now = now_stamp()
        with self.tx() as c:
            c.executemany(
                "INSERT INTO market_turnover (date,sh_amount,sz_amount,src,updated_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(date) DO UPDATE SET sh_amount=excluded.sh_amount, "
                "sz_amount=excluded.sz_amount, src=excluded.src, updated_at=excluded.updated_at",
                [(d, sh, sz, src, now) for d, sh, sz in rows],
            )
        return len(rows)

    def upsert_margin(self, rows: list[tuple[str, float, float | None]], src: str) -> int:
        """rows: [(date, 融资余额, 融资买入额)]，单位元。"""
        now = now_stamp()
        with self.tx() as c:
            c.executemany(
                "INSERT INTO market_margin (date,fin_balance,fin_buy,src,updated_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(date) DO UPDATE SET fin_balance=excluded.fin_balance, "
                "fin_buy=COALESCE(excluded.fin_buy, market_margin.fin_buy), src=excluded.src, "
                "updated_at=excluded.updated_at",
                [(d, fb, buy, src, now) for d, fb, buy in rows],
            )
        return len(rows)

    def upsert_direction(self, date: str, direction: dict[str, dict]):
        """direction: {code: {buy, sell}}，当天的值每轮覆盖。"""
        now = now_stamp()
        with self.tx() as c:
            c.executemany(
                "INSERT INTO etf_direction (code,date,buy,sell,updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(code,date) DO UPDATE SET buy=excluded.buy, sell=excluded.sell, "
                "updated_at=excluded.updated_at",
                [(code, date, d["buy"], d["sell"], now) for code, d in direction.items()],
            )

    def get_setting(self, key: str, default=None):
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            return default
        import json

        try:
            return json.loads(row["value"])
        except (ValueError, TypeError):
            return default

    def set_setting(self, key: str, value):
        import json

        with self.tx() as c:
            c.execute(
                "INSERT INTO settings (key,value,updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), now_stamp()),
            )

    def record_alert(self, date, time, kind, code, ratio, amount, message):
        with self.tx() as c:
            c.execute(
                "INSERT INTO alerts (fired_at,date,time,kind,code,ratio,amount,message) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (now_stamp(), date, time, kind, code, ratio, amount, message),
            )

    def alerts_of(self, date: str):
        return self.conn.execute(
            "SELECT * FROM alerts WHERE date=? ORDER BY time", (date,)
        ).fetchall()

    def log(self, kind: str, code: str, freq: int | None, n: int, ok: bool, msg: str = ""):
        with self.tx() as c:
            c.execute(
                "INSERT INTO fetch_log (run_at,kind,code,freq,n_rows,ok,message) "
                "VALUES (?,?,?,?,?,?,?)",
                (now_stamp(), kind, code, freq, n, int(ok), msg),
            )

    def backup(self, dest_dir: str | Path, keep: int = 7) -> Path:
        """把整个库压一份到 dest_dir/etf_YYYYMMDD.zip，只留最近 keep 份。

        分钟历史在源上过期就没了，这个库是唯一一份。VACUUM INTO 出来的是一致的
        快照（别的进程正在写也没关系），再 zip 一下。同一天重复跑会覆盖当天那份。
        恢复：解压出 etf.sqlite，替换 data/etf.sqlite。
        """
        import zipfile

        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        stamp = dt.date.today().strftime("%Y%m%d")
        snap = dest / f"etf_{stamp}.sqlite"
        part = dest / f"etf_{stamp}.zip.part"
        final = dest / f"etf_{stamp}.zip"
        snap.unlink(missing_ok=True)
        try:
            with self._lock:
                self.conn.execute("VACUUM INTO ?", (str(snap),))
            with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(snap, arcname="etf.sqlite")
            os.replace(part, final)
        finally:
            snap.unlink(missing_ok=True)
            part.unlink(missing_ok=True)
        for old in sorted(dest.glob("etf_*.zip"))[:-keep]:
            old.unlink()
        return final

    def fetch_health(self, now: dt.datetime | None = None) -> dict:
        """每日抓取的健康度，给网页顶上的告警条用。

        8 月整整一个月抓取全挂、没人发现，就是因为失败只写在日志里。
        missed_weekdays：上次成功抓到收盘数据之后，又过去了几个该抓的工作日
        （节假日计划任务照常跑、照常记成功，所以不会误报；电脑关着过节才会）。
        """
        now = now or dt.datetime.now()
        kinds = "kind IN ('daily','intraday')"
        last_ok, last_run = self.conn.execute(
            f"SELECT MAX(CASE WHEN ok=1 THEN run_at END), MAX(run_at) FROM fetch_log WHERE {kinds}"
        ).fetchone()
        fails = 0
        if last_run:
            # 一轮抓取十来个标的、不到一分钟；往前看 20 分钟就是"最近这一轮"
            fails = self.conn.execute(
                f"SELECT COUNT(*) FROM fetch_log WHERE {kinds} AND ok=0 "
                "AND run_at >= datetime(?, '-20 minutes')",
                (last_run,),
            ).fetchone()[0]
        return {
            "last_ok": last_ok,
            "last_run": last_run,
            "last_run_failures": fails,
            "missed_weekdays": weekdays_missed(last_ok, now),
        }

    # -- 读取 ---------------------------------------------------------------

    def coverage(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT 'daily' AS kind, code, NULL AS freq, COUNT(*) n,
                   MIN(date) d0, MAX(date) d1,
                   SUM(amount IS NULL) AS missing_amount
              FROM etf_daily GROUP BY code
            UNION ALL
            SELECT 'intraday', code, freq, COUNT(*), MIN(date), MAX(date), 0
              FROM etf_intraday GROUP BY code, freq
            ORDER BY kind, code, freq
            """
        ).fetchall()

    def daily_df(self, codes: list[str] | None = None, since: str | None = None):
        import pandas as pd

        q = "SELECT * FROM etf_daily"
        cond, params = [], []
        if codes:
            cond.append(f"code IN ({','.join('?' * len(codes))})")
            params += codes
        if since:
            cond.append("date >= ?")
            params.append(since)
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " ORDER BY code, date"
        return pd.read_sql_query(q, self.conn, params=params)

    def intraday_df(
        self, freq: int, codes: list[str] | None = None, since: str | None = None
    ):
        import pandas as pd

        q = "SELECT * FROM etf_intraday WHERE freq = ?"
        params: list = [freq]
        if codes:
            q += f" AND code IN ({','.join('?' * len(codes))})"
            params += codes
        if since:
            q += " AND date >= ?"
            params.append(since)
        q += " ORDER BY code, dt"
        return pd.read_sql_query(q, self.conn, params=params)

    def close(self):
        self.conn.close()


def weekdays_missed(last_ok: str | None, now: dt.datetime) -> int | None:
    """last_ok（上次成功抓取的时刻）之后，有几个工作日的收盘数据还没抓到。

    盘中那次成功只算覆盖到前一天 —— 当天的收盘数据得 15:00 之后抓才算数。
    今天要过了 FETCH_DUE 才算"该抓了"，免得 15:30 之前网页就开始报警。
    """
    if not last_ok:
        return None
    ok_at = dt.datetime.strptime(last_ok, "%Y-%m-%d %H:%M:%S")
    covered = ok_at.date() if ok_at.time() >= MARKET_CLOSE else ok_at.date() - dt.timedelta(days=1)
    end = now.date() if now.time() >= FETCH_DUE else now.date() - dt.timedelta(days=1)
    n, d = 0, covered + dt.timedelta(days=1)
    while d <= end:
        n += d.weekday() < 5
        d += dt.timedelta(days=1)
    return n

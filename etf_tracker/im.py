"""IM 放量隔夜：持久化行情、信号和人工成交，绝不下单。

不同资产使用 im_* 表。每次操作单独连接，文件锁串行化网页和计划任务。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import pandas as pd

TZ = dt.timezone(dt.timedelta(hours=8))
DEFAULTS = dict(enabled=True, threshold=1.2, baseline_days=5, entry_start="14:25",
                entry_end="15:00", exit_time="09:35", max_lag_seconds=300,
                coverage=.95, multiplier=200, round_trip_fee=130,
                slippage_points_per_side=.2, toast=True, version="im-v2.0-integrated")
SCHEMA = """
CREATE TABLE IF NOT EXISTS im_state (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS im_events (id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL,
 message TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS im_minutes (contract TEXT NOT NULL, datetime TEXT NOT NULL,
 open REAL, high REAL, low REAL, close REAL NOT NULL, volume REAL NOT NULL, source TEXT NOT NULL,
 PRIMARY KEY(contract,datetime));
CREATE TABLE IF NOT EXISTS im_checks (id INTEGER PRIMARY KEY, at TEXT NOT NULL, mode TEXT NOT NULL,
 data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS im_trades (id INTEGER PRIMARY KEY, contract TEXT NOT NULL,
 entry_at TEXT NOT NULL, entry_price REAL NOT NULL, quantity INTEGER NOT NULL,
 exit_at TEXT, exit_price REAL, fee REAL, pnl REAL);
"""


def now():
    return dt.datetime.now(TZ).replace(tzinfo=None)


def contract_valid(contract, day=None, for_entry=False):
    day = day or now().date()
    m = re.fullmatch(r"IM(\d{2})(\d{2})", str(contract))
    if not m or not 1 <= int(m[2]) <= 12:
        return False
    year, month = 2000 + int(m[1]), int(m[2])
    first = dt.date(year, month, 1)
    expiry = first + dt.timedelta(days=(4-first.weekday()) % 7+14)
    # 对假日顺延不猜测；保守暂停入场，由人工核对。
    return (day < expiry if for_entry else day <= expiry) and year*12+month <= day.year*12+day.month+12


def session_grid(day, cutoff="15:00"):
    prefix = str(day)[:10]
    morning = pd.date_range(prefix+" 09:31", prefix+" 11:30", freq="min")
    afternoon = pd.date_range(prefix+" 13:01", prefix+" 15:00", freq="min")
    grid = morning.append(afternoon)
    return grid[grid.strftime("%H:%M") <= cutoff]


def evaluate(frame, target_day, cfg, cutoff=None, calendar=None):
    """仅用截止时点可知的分钟数据；按精确时段网格核验覆盖，不混入午休/集合竞价。"""
    out = dict(hit=False, ratio=None, price=None, open_price=None, reason="", baseline=[])
    if frame.empty:
        return dict(out, reason="没有分钟行情")
    data = frame.copy()
    data["datetime"] = pd.to_datetime(data["datetime"])
    if data["datetime"].duplicated().any():
        return dict(out, reason="分钟时间重复，暂停计算")
    data = data.sort_values("datetime")
    latest = data[data.datetime.dt.date == target_day]
    if latest.empty:
        return dict(out, reason="今天尚无行情或非交易日")
    cutoff = cutoff or latest.datetime.max().strftime("%H:%M")
    grid = session_grid(target_day, cutoff)
    if len(grid) == 0:
        return dict(out, reason="不在连续交易时段")
    days = sorted(set(calendar if calendar is not None else data.datetime.dt.date))
    previous = [d for d in days if d < target_day][-int(cfg["baseline_days"]):]
    if len(previous) < int(cfg["baseline_days"]):
        return dict(out, reason=f"基准历史不足{cfg['baseline_days']}个交易日，继续积累分钟数据")
    volumes = []
    all_days = previous+[target_day]
    for day in all_days:
        sub = data.set_index("datetime").reindex(session_grid(day, cutoff))
        valid = (sub.close.notna() & (sub.close > 0) & sub.volume.notna()
                 & (sub.volume >= 0) & sub.close.map(lambda x: math.isfinite(x) if pd.notna(x) else False)
                 & sub.volume.map(lambda x: math.isfinite(x) if pd.notna(x) else False))
        count = int(valid.sum())
        if count/len(grid) < cfg["coverage"]:
            return dict(out, reason=f"{day} 同期分钟覆盖 {count}/{len(grid)}，不足{cfg['coverage']:.0%}")
        out["baseline"].append(dict(date=str(day), bars=count, expected=len(grid)))
        volumes.append(float(sub.loc[valid, "volume"].sum()))
    avg = sum(volumes[:-1])/len(previous)
    if avg <= 0:
        return dict(out, reason="基准成交量为零")
    current = latest[latest.datetime.isin(grid)]
    price = float(current.iloc[-1].close)
    op = current.iloc[0].get("open")
    open_price = float(op) if pd.notna(op) and op > 0 else float(current.iloc[0].close)
    ratio = volumes[-1]/avg
    intraday = price/open_price-1
    # 辅助特征只供观察，不偷偷替换原来的入场规则。
    prices = current.close.astype(float)
    position = (price-prices.min())/(prices.max()-prices.min()) if prices.max() > prices.min() else .5
    return dict(out, hit=ratio > cfg["threshold"], ratio=ratio, price=price,
                open_price=open_price, intraday_return=intraday, range_position=float(position),
                asof=str(current.datetime.max()), cutoff=cutoff, reason="数据通过同期覆盖检查")


class Engine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.options = {**DEFAULTS, **cfg.im_strategy}
        if not 1 <= int(self.options["baseline_days"]) <= 60:
            raise ValueError("IM基准天数须在1到60之间")
        if not 0 < float(self.options["coverage"]) <= 1 or not 0 < float(self.options["threshold"]) < 100:
            raise ValueError("IM覆盖率或阈值配置无效")
        for key in ("entry_start", "entry_end", "exit_time"):
            dt.time.fromisoformat(self.options[key])
        if not self.options["entry_start"] < self.options["entry_end"] <= "15:00":
            raise ValueError("IM入场时段配置无效")
        self.path = Path(cfg.db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as conn:
            conn.executescript(SCHEMA)
        self.log_path = self.path.parent.parent/"logs"/"im_strategy.log"
        self.log_path.parent.mkdir(exist_ok=True)

    @contextlib.contextmanager
    def db(self):
        conn = sqlite3.connect(self.path, timeout=20)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def lock(self):
        lock_path = self.path.parent/"im_strategy.lock"
        with lock_path.open("a+b") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"0"); f.flush()
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise RuntimeError("IM策略正在检查或更新，请稍后再试")
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                f.seek(0)
                if os.name == "nt":
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(f, fcntl.LOCK_UN)

    def state(self):
        with self.db() as conn:
            row = conn.execute("SELECT data FROM im_state WHERE id=1").fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, state):
        with self.db() as conn:
            conn.execute("INSERT OR REPLACE INTO im_state VALUES(1,?)", (json.dumps(state, ensure_ascii=False),))

    def event(self, kind, message, data=None, alert=False):
        stamp = str(now())[:19]
        with self.db() as conn:
            conn.execute("INSERT INTO im_events(at,kind,message,data) VALUES(?,?,?,?)",
                         (stamp, kind, message, json.dumps(data or {}, ensure_ascii=False)))
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {kind}: {message}\n")
        if alert and self.options["toast"]:
            script = Path(__file__).resolve().parent.parent/"im_notify.ps1"
            if script.exists() and os.name == "nt":
                try:
                    subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-File", str(script),
                                      "-Text", "IM隔夜 · "+message], creationflags=0x08000000)
                except OSError:
                    pass

    def contract(self):
        state = self.state()
        try:
            raw = self.provider("contract")
            for tok in str(raw).split(","):
                tok = tok.strip().upper()
                if contract_valid(tok, for_entry=True):
                    state.update(main_contract=tok, main_verified_on=str(now().date()))
                    self.save(state)
                    return tok
        except Exception:
            pass
        try:
            age = (now().date()-dt.date.fromisoformat(state["main_verified_on"])).days
            if 0 <= age <= 3 and contract_valid(state.get("main_contract"), for_entry=True):
                return state["main_contract"]
        except (KeyError, ValueError):
            pass
        raise RuntimeError("无法确认有效IM主力合约，暂停入场；已有持仓不受影响")

    def ingest(self, contract, frame, source="sina"):
        data = frame.copy()
        data["datetime"] = pd.to_datetime(data["datetime"])
        if data.datetime.duplicated().any():
            raise ValueError("分钟数据重复，拒绝写入")
        values = []
        for r in data.to_dict("records"):
            stamp = r["datetime"]
            close, volume = float(r["close"]), float(r["volume"])
            if not math.isfinite(close) or close <= 0 or not math.isfinite(volume) or volume < 0:
                raise ValueError("分钟价格或成交量无效，拒绝写入")
            def optional(key):
                val = r.get(key)
                return float(val) if pd.notna(val) and val is not None and math.isfinite(float(val)) else None
            values.append((contract, stamp.strftime("%Y-%m-%d %H:%M:%S"), optional("open"), optional("high"),
                           optional("low"), close, volume, source))
        with self.db() as conn:
            conn.executemany("INSERT OR REPLACE INTO im_minutes VALUES(?,?,?,?,?,?,?,?)", values)
        return len(values)

    def frame(self, contract):
        with self.db() as conn:
            return pd.read_sql_query("SELECT * FROM im_minutes WHERE contract=? ORDER BY datetime", conn,
                                     params=(contract,), parse_dates=["datetime"])

    def calendar(self):
        with self.db() as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='index_daily'").fetchone()
            if not exists:
                return []
            return [dt.date.fromisoformat(r[0]) for r in conn.execute(
                "SELECT date FROM index_daily WHERE code='sh000300' ORDER BY date")]

    def fetch(self, contract):
        frame = pd.DataFrame(self.provider("minutes", contract))
        # 不保存仍可能变化的当前分钟；用已结束至少一分钟的bar，保守处理时间标签差异。
        frame["datetime"] = pd.to_datetime(frame["datetime"])
        frame = frame[frame.datetime < pd.Timestamp(now().replace(second=0, microsecond=0))]
        if frame.empty:
            raise RuntimeError("行情源未返回已完成分钟数据")
        self.ingest(contract, frame)
        return self.frame(contract)

    def provider(self, mode, contract=""):
        result = subprocess.run([sys.executable, "-m", "etf_tracker.im_source", mode, contract],
                                cwd=Path(__file__).resolve().parent.parent, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=40,
                                creationflags=0x08000000 if os.name == "nt" else 0)
        if result.returncode:
            raise RuntimeError("IM行情源失败："+result.stderr[-220:])
        return json.loads(result.stdout)

    def run(self, mode="check"):
        with self.lock():
            try:
                return self._run(mode)
            except Exception as exc:
                result = dict(hit=False, reason=str(exc), error=True, checked_at=str(now())[:19])
                self.record_check(mode, result)
                st = self.state()
                alert = mode == "exit" and st.get("hold") and st.get("exit_warning_on") != str(now().date())
                if alert:
                    st["exit_warning_on"] = str(now().date())
                    self.save(st)
                self.event("error", ("出场检查异常，仍需人工核对隔夜仓位：" if mode == "exit" else "")+str(exc), alert=alert)
                raise

    def record_check(self, mode, data):
        data = {**data, "strategy_version": self.options["version"], "parameters": self.options}
        stamp = str(now())[:19]
        with self.db() as conn:
            conn.execute("INSERT INTO im_checks(at,mode,data) VALUES(?,?,?)",
                         (stamp, mode, json.dumps(data, ensure_ascii=False, allow_nan=False)))
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {mode}: {data.get('contract', '')} 量比={data.get('ratio')} {data.get('reason', '')}\n")

    def _run(self, mode):
        stamp = now()
        st = self.state()
        opts = self.options
        if mode == "exit":
            return self.exit_check(stamp, st)
        if mode == "entry" and (not opts["enabled"] or st.get("entry_paused")):
            return dict(hit=False, reason="入场监控已暂停；已有持仓的出场提醒继续运行")
        if mode == "entry" and not opts["entry_start"] <= stamp.strftime("%H:%M") < opts["entry_end"]:
            return dict(hit=False, reason="当前不在入场窗口")
        contract = self.contract()
        frame = self.fetch(contract)
        if mode == "archive":
            if st.get("hold") and st.get("contract") != contract:
                self.fetch(st["contract"])
            result = dict(contract=contract, reason=f"分钟行情已归档，共{len(frame)}根", hit=False)
            self.record_check(mode, result)
            return result
        latest = frame.datetime.max().to_pydatetime()
        lag = (stamp-latest).total_seconds()
        cutoff = (stamp-dt.timedelta(minutes=1)).strftime("%H:%M")
        if latest.date() != stamp.date() or not 0 <= lag <= opts["max_lag_seconds"]:
            result = dict(hit=False, ratio=None, reason=f"行情过期/延迟，最新{latest}")
        else:
            calendar = self.calendar()
            if not calendar:
                result = dict(hit=False, ratio=None, reason="缺少本地指数交易日历，需先回补指数历史")
            else:
                result = evaluate(frame, stamp.date(), opts, cutoff, calendar)
        result.update(contract=contract, checked_at=str(stamp)[:19], mode=mode)
        self.record_check(mode, result)
        if mode == "entry" and result["hit"]:
            # contract()可能更新了缓存，重新读取，避免覆盖其它状态字段。
            st = self.state()
            if st.get("hold") or st.get("signal_pending"):
                result["reason"] += "；已有持仓或待处理信号，不覆盖"
            elif st.get("signal_day") == str(stamp.date()):
                result["reason"] += "；今天已提醒，不重复触发"
            else:
                st.update(contract=contract, signal_day=str(stamp.date()), signal_at=str(stamp)[:19],
                          signal_price=result["price"], signal_ratio=result["ratio"],
                          hold=False, position_confirmed=False, signal_pending=True)
                self.save(st)
                self.event("signal", f"{contract} 同期量比{result['ratio']:.2f}，等待核对实际买入；不自动下单", result, alert=True)
        return result

    def exit_check(self, stamp, st):
        if not st.get("hold"):
            return dict(hit=False, reason="没有记录持仓，无需出场提醒")
        if not st.get("position_confirmed"):
            self.event("attention", "旧版持仓未经实际成交确认，请核对", alert=True)
            return dict(hit=False, reason="旧版持仓待确认")
        day = str(stamp.date())
        entry_day = st.get("entry_day") or st.get("signal_day")
        if not entry_day or entry_day >= day:
            return dict(hit=False, reason="开仓当日不作隔夜出场提醒")
        if st.get("exit_reminded_on") == day:
            return dict(hit=False, reason="今日已提醒，实际持仓仍保留")
        contract = st["contract"]
        # 出场不靠主力解析，不因换月切换持仓；到期仍告警，不静默跳过。
        if not contract_valid(contract):
            self.event("attention", f"持仓{contract}合约到期/待核对，请检查实际仓位", alert=True)
            return dict(hit=False, reason="持仓合约到期，请人工核对")
        frame = self.fetch(contract)
        if frame.datetime.max().date() != stamp.date():
            raise RuntimeError("尚无今日持仓合约行情，保留仓位并等待下次出场检查")
        if (stamp-frame.datetime.max().to_pydatetime()).total_seconds() > self.options["max_lag_seconds"]:
            raise RuntimeError("持仓行情延迟，保留仓位并暂停按价格提示")
        st["exit_reminded_on"] = day
        self.save(st)
        message = f"{contract} @ {st.get('entry_price')}，入场日{entry_day}；隔夜计划{self.options['exit_time']}平仓，请核对成交后确认"
        self.event("exit_reminder", message, alert=True)
        result = dict(hit=False, reason=message, contract=contract)
        self.record_check("exit", result)
        return result

    def confirm(self, action, price=None, quantity=1, expected_signal=None):
        with self.lock():
            st = self.state()
            stamp = str(now())[:19]
            if expected_signal is not None and expected_signal != st.get("signal_at", st.get("signal_day")):
                raise ValueError("信号状态已变化，请刷新后再确认")
            if action == "pause":
                st["entry_paused"] = True
            elif action == "resume":
                st["entry_paused"] = False
            elif action == "dismiss":
                if st.get("hold"):
                    raise ValueError("已有实际持仓，不能当作忽略信号；请填写实际平仓价")
                if not st.get("signal_pending"):
                    raise ValueError("没有待忽略信号")
                st.update(signal_pending=False, dismissed_at=stamp)
            elif action in ("confirm-entry", "confirm-exit"):
                price = float(price)
                if not math.isfinite(price) or not 0 < price < 1000000:
                    raise ValueError("请输入有效的实际成交价")
                if action == "confirm-entry":
                    if st.get("position_confirmed"):
                        raise ValueError("已有已确认持仓，拒绝重复买入确认")
                    if not (st.get("signal_pending") or st.get("hold")):
                        raise ValueError("没有可确认的信号")
                    if not st.get("hold") and st.get("signal_day") != str(now().date()):
                        raise ValueError("旧日信号不能确认为今天买入；请先忽略并核对真实持仓")
                    legacy_hold = st.get("hold") and re.fullmatch(r"IM\d{4}", str(st.get("contract")))
                    if not legacy_hold and not contract_valid(st.get("contract"), for_entry=True):
                        raise ValueError("合约有效性待核对")
                    qty = int(quantity)
                    if qty != float(quantity) or not 1 <= qty <= 10000:
                        raise ValueError("手数必须为正整数")
                    with self.db() as conn:
                        if conn.execute("SELECT count(*) FROM im_trades WHERE exit_at IS NULL").fetchone()[0]:
                            raise ValueError("已有未平仓成交记录，请先核对")
                        cursor = conn.execute("INSERT INTO im_trades(contract,entry_at,entry_price,quantity) VALUES(?,?,?,?)",
                                              (st["contract"], stamp, price, qty))
                        trade_id = cursor.lastrowid
                        entry_day = (st.get("entry_day") or st.get("signal_day")) if st.get("hold") else stamp[:10]
                        st.update(hold=True, position_confirmed=True, signal_pending=False, trade_id=trade_id,
                                  entry_price=price, quantity=qty, entry_day=entry_day, confirmed_at=stamp)
                        conn.execute("INSERT OR REPLACE INTO im_state VALUES(1,?)", (json.dumps(st, ensure_ascii=False),))
                else:
                    if not st.get("hold") or not st.get("position_confirmed") or not st.get("trade_id"):
                        raise ValueError("没有已确认的实际持仓")
                    fee = self.options["round_trip_fee"]*st["quantity"]
                    pnl = (price-st["entry_price"])*self.options["multiplier"]*st["quantity"]-fee
                    with self.db() as conn:
                        cursor = conn.execute("UPDATE im_trades SET exit_at=?,exit_price=?,fee=?,pnl=? WHERE id=? AND exit_at IS NULL",
                                              (stamp, price, fee, pnl, st["trade_id"]))
                        if cursor.rowcount != 1:
                            raise ValueError("成交记录已变化，请刷新")
                        st.update(hold=False, signal_pending=False, position_confirmed=False, closed_on=stamp[:10])
                        conn.execute("INSERT OR REPLACE INTO im_state VALUES(1,?)", (json.dumps(st, ensure_ascii=False),))
            else:
                raise ValueError("未知操作")
            if action not in ("confirm-entry", "confirm-exit"):
                self.save(st)
            self.event(action, {"pause":"已暂停新入场", "resume":"已恢复新入场", "dismiss":"已忽略信号",
                               "confirm-entry":"已记录实际买入", "confirm-exit":"已记录实际平仓"}[action],
                       dict(price=price, quantity=quantity))
            return st

    def view(self):
        state = self.state()
        with self.db() as conn:
            check = conn.execute("SELECT at,data FROM im_checks WHERE mode!='archive' ORDER BY id DESC LIMIT 1").fetchone()
            events = [dict(r) for r in conn.execute("SELECT at,kind,message FROM im_events ORDER BY id DESC LIMIT 12")]
            coverage = [dict(r) for r in conn.execute("SELECT contract,min(datetime) first,max(datetime) last,count(*) bars FROM im_minutes GROUP BY contract")]
            trades = [dict(r) for r in conn.execute("SELECT * FROM im_trades ORDER BY id DESC LIMIT 20")]
        return dict(ok=True, state=state, options=self.options, latest=json.loads(check["data"]) if check else {},
                    events=events, coverage=coverage, trades=trades, last_check=check["at"] if check else None)

    def migrate(self, directory):
        source = Path(directory)
        with self.lock():
            state = self.state()
            if state.get("migrated_from"):
                return "已经迁移，不覆盖现有状态"
            if state:
                raise ValueError("已有新策略状态，拒绝覆盖")
            p = source/"fangliang_state.json"
            state = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            if state.get("hold"):
                # 没有可核对的逐笔账本，旧持仓需重新确认，但绝不清空它。
                state["position_confirmed"] = False
            p = source/"main_contract_cache.json"
            if p.exists():
                cache = json.loads(p.read_text(encoding="utf-8"))
                state.update(main_contract=cache.get("contract"), main_verified_on=cache.get("verified_on"))
            state.update(migrated_from=str(source), migrated_at=str(now())[:19])
            self.save(state)
            p = source/"signals.log"
            if p.exists():
                with self.db() as conn:
                    conn.executemany("INSERT INTO im_events(at,kind,message,data) VALUES(?,?,?,?)",
                                     [(str(now())[:19], "legacy", line, "{}") for line in p.read_text(encoding="utf-8").splitlines() if line.strip()])
            self.event("migration", "旧状态、已验证合约缓存及历史日志已迁入同一数据库；旧回测尚未证明样本外有效")
            return "迁移完成"

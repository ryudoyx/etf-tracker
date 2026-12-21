"""本地网页界面。

只用标准库的 http.server，不引第三方 web 框架 —— Windows 那边少装一个依赖就少
一处会出问题的地方。

后台一个监控线程按间隔拉行情，HTTP 线程只读它算好的结果。
"""

from __future__ import annotations

import datetime
import json
import math
import re
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import realtime as rt
from . import resonance as rs
from . import strategy as stg
from . import watch as watch_mod
from .config import Config
from .board_flow import BoardFlow
from .market_live import MarketLive
from .etf_replay import EtfReplay
from .store import Store

WEB_DIR = Path(__file__).resolve().parent / "web"

DEFAULTS = {
    "threshold": 1.8,
    "interval": 60,
    "freq": 5,
    "notify_os": False,   # 网页有自己的浏览器通知，系统通知默认关掉
    "disabled_codes": [],  # 界面上关掉的标的，覆盖 config.yaml
}


class Monitor:
    """后台监控线程。启停由网页控制。"""

    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.board_flow = BoardFlow(cfg.db_path.with_name("board_flow.sqlite"))
        self.market_live = MarketLive(cfg.db_path.with_name("market_live.sqlite"))
        self.etf_replay = EtfReplay(self)
        from .radar import Radar
        self.radar = Radar(self)
        self.basis_cache = (0, None)
        self.close_day = None
        self.signal_cache = (0, None)
        self.lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.profiles: dict = {}
        self.profile_date: str | None = None
        self.rows: list = []
        self.clock = ""
        self.tmin = 0
        self.last_error = ""
        self.last_ok = ""
        self.fetch_status = ""
        self.closed = False  # 今天休市（行情日期不是今天）
        self.watcher: watch_mod.Watcher | None = None
        self._shares: tuple[float, dict | None] = (0.0, None)  # (算的时刻, 份额汇总)
        self._res: tuple[float, dict | None] = (0.0, None)     # (算的时刻, 共振 + 策略)
        self.ctx: dict | None = None  # 盘中共振要的"截至昨天"的数据，换日时重建

    # -- 设置 ---------------------------------------------------------------

    def settings(self) -> dict:
        s = dict(DEFAULTS)
        for k in DEFAULTS:
            v = self.store.get_setting(k)
            if v is not None:
                s[k] = v
        return s

    def update_settings(self, patch: dict) -> dict:
        allowed = set(DEFAULTS)
        for k, v in patch.items():
            if k in allowed:
                self.store.set_setting(k, v)
        s = self.settings()
        with self.lock:
            if self.watcher:
                self.watcher.threshold = float(s["threshold"])
                self.watcher.notify = bool(s["notify_os"])
        return s

    def active_codes(self) -> list[str]:
        off = set(self.settings()["disabled_codes"])
        return [e.code for e in self.cfg.active if e.code not in off]

    # -- 生命周期 -----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> str:
        with self.lock:
            if self.running:
                return "已经在跑了"
            codes = self.active_codes()
            if not codes:
                return "没有启用任何标的"
            s = self.settings()
            self._build_profiles(datetime.date.today().isoformat())
            if not self.profiles:
                return f"库里没有可用的 {s['freq']} 分钟历史，先抓一次数据"
            self.watcher = watch_mod.Watcher(
                self.cfg, self.store,
                threshold=float(s["threshold"]), notify=bool(s["notify_os"]),
            )
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
            return ""

    def stop(self):
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=3)
        self._thread = None

    def _build_profiles(self, today: str):
        """重算基准：最近 baseline_days 个完整交易日，不含今天。顺带备好盘中共振的数据。"""
        self.profiles = rt.build_profiles(
            self.store, self.active_codes(), freq=int(self.settings()["freq"]),
            exclude_date=today, days=self.cfg.baseline_days,
        )
        try:
            self.ctx = rs.intraday_context(self.cfg, self.store)
        except Exception:
            self.ctx = None  # 共振数据还没准备好（没跑 backfill-market）不影响放量监控
        self.profile_date = today

    def _loop(self):
        while not self._stop.is_set():
            s = self.settings()
            interval = max(10, int(s["interval"]))
            clock = time.strftime("%H:%M:%S")
            today = datetime.date.today()
            closing = today.weekday() < 5 and clock >= "15:01:00" and self.close_day != today
            if closing or (today.weekday() < 5 and rt.is_trading_now(clock)):
                try:
                    # 窗口开着过夜的话，基准还停在昨天：换日先重算，把昨天收盘的数据纳进来
                    if self.profile_date != today.isoformat():
                        self._build_profiles(today.isoformat())
                    date, tick, tmin, rows, alerts = self.watcher.check(
                        self.profiles, codes=self.active_codes(), ctx=self.ctx
                    )
                    with self.lock:
                        self.closed = bool(date) and date != today.isoformat()
                        self.rows = rows
                        self.clock = tick or clock
                        self.tmin = tmin
                        self.last_error = ""
                        self.last_ok = time.strftime("%H:%M:%S")
                    if date and clock >= "15:00:00":
                        self.close_day = today
                    if closing:
                        alerts = []
                    for a in alerts:
                        self.watcher.fire(a, date, tick or clock, echo=False)
                except Exception as exc:
                    traceback.print_exc()
                    with self.lock:
                        self.last_error = f"{type(exc).__name__}: {exc}"
            else:
                with self.lock:
                    self.clock = clock
                    self.last_error = ""
            self._stop.wait(interval)

    # -- 抓数据（网页上手动触发） -------------------------------------------

    def fetch_daily_async(self) -> str:
        if self.fetch_status.startswith("抓取中"):
            return "已经在抓了"
        threading.Thread(target=self._fetch_daily, daemon=True).start()
        return ""

    def _fetch_daily(self):
        from .cli import cmd_fetch, daily_resonance, daily_shares

        self.fetch_status = "抓取中…"
        try:
            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            with redirect_stdout(buf):
                n_fail = cmd_fetch(self.cfg, self.store, full=False, do_intraday=True)
                daily_shares(self.cfg, self.store)
                daily_resonance(self.cfg, self.store)
            self._shares = (0.0, None)  # 份额、共振卡片下次轮询就重算
            self._res = (0.0, None)
            now = time.strftime("%H:%M:%S")
            self.fetch_status = (f"失败：{n_fail} 项没抓到（{now}），稍后再试一次"
                                 if n_fail else f"完成 {now}")
            # 抓完重建基准，否则新数据不进基准
            if self.running:
                self._build_profiles(datetime.date.today().isoformat())
        except Exception as exc:
            self.fetch_status = f"失败：{exc}"

    # -- 给前端的状态 -------------------------------------------------------

    def state(self) -> dict:
        today = datetime.date.today().isoformat()
        s = self.settings()
        off = set(s["disabled_codes"])
        enabled = {e.code for e in self.cfg.active} - off
        with self.lock:
            rows = [
                {
                    "code": code,
                    "name": self.cfg.name_of(code),
                    "group": self.cfg.group_of(code),
                    "price": snap["price"],
                    "chg": chg,
                    "amount": snap["amount"],
                    "sample_days": getattr(self.profiles, "sample_days", {}).get(code, 0),
                    "base": (snap["amount"] / ratio) if ratio else None,
                    "ratio": ratio,
                    "hot": bool(ratio and ratio >= float(s["threshold"])),
                    "buy_ratio": snap.get("buy_ratio"),
                    "strongest": self.etf_replay.series.get(code, {}).get("strongest"),
                    "longest": self.etf_replay.series.get(code, {}).get("longest"),
                    "res": {k: (snap.get("res") or {}).get(k)
                            for k in ("pp", "cp", "premium", "td", "verdict", "states")},
                }
                for code, snap, ratio, chg in self.rows
            ]
            dates = getattr(self.profiles, "dates", [])
            total = buy = 0.0
            times = []
            for code, snap, _, _ in self.rows:
                amount, ratio = snap["amount"], snap.get("buy_ratio")
                if (code not in enabled or snap["date"] != today or ratio is None
                        or not math.isfinite(amount) or amount <= 0 or not 0 <= ratio <= 1):
                    continue
                total += amount
                buy += amount * ratio
                times.append(snap["time"])
            payload = {
                "running": self.running,
                "clock": self.clock,
                "tmin": self.tmin,
                "trading": (datetime.date.today().weekday() < 5
                            and rt.is_trading_now(time.strftime("%H:%M:%S"))),
                "closed": self.closed,
                "rows": rows,
                "active_flow": {"date": today, "clock": min(times, default=""),
                                "covered": len(times), "enabled": len(enabled),
                                "buy": buy, "sell": total - buy, "total": total},
                "last_error": self.last_error,
                "last_ok": self.last_ok,
                "fetch_status": self.fetch_status,
                "baseline": ({"days": len(dates), "from": dates[0], "to": dates[-1]}
                             if dates else None),
            }
        payload["settings"] = s
        payload["health"] = self.store.fetch_health()
        payload["shares"] = self._share_summary()
        payload["etfs"] = [
            {"code": e.code, "name": e.name, "group": e.group,
             "on": e.code not in off}
            for e in self.cfg.active
        ]
        payload["alerts"] = [
            {"time": r["time"], "kind": r["kind"], "code": r["code"],
             "ratio": r["ratio"], "message": r["message"]}
            for r in self.store.alerts_of(today)
        ][::-1]
        payload["coverage"] = self._coverage_summary()
        return payload

    # -- 共振 + 策略（日线级，一分钟算一次足够）------------------------------

    def _resonance(self) -> dict:
        ts, data = self._res
        if data is None or time.time() - ts > 60:
            res = rs.compute_all(self.cfg, self.store)
            runs = {code: stg.run(rows, self.cfg.group_of(code)) for code, rows in res["etfs"].items()}
            data = {"res": res, "runs": runs, "portfolio": stg.portfolio(runs)}
            self._res = (time.time(), data)
        return data

    def resonance_view(self) -> dict:
        """共振总览：每只 ETF 最新一天的五盏灯 + 策略状态，外加市场情绪。"""
        try:
            data = self._resonance()
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
        res, runs = data["res"], data["runs"]
        mk = res["market"]
        t_last = max(mk["turnover"]) if mk["turnover"] else None
        m_last = max(mk["margin"]) if mk["margin"] else None
        tp, mp = mk["tp"].get(t_last), mk["mp"].get(m_last)
        etfs = []
        for code, rows in res["etfs"].items():
            if not rows:
                continue
            r = rows[-1]
            run = runs[code]
            etfs.append({
                "code": code, "name": self.cfg.name_of(code), "group": self.cfg.group_of(code),
                "date": r["date"], "states": r["states"], "red": r["red"], "green": r["green"],
                "verdict": r["verdict"], "pp": r["pp"], "sp": r["sp"], "cp": r["cp"],
                "vr": r["vr"], "td": r["td"], "evidence": rs.evidence(r),
                "holding": run["holding"], "pending": run["pending"],
                "last_trade": run["trades"][-1] if run["trades"] else None,
                "metrics": run["metrics"],
            })
        return {
            "lights": [{"key": k, "name": n} for k, n in rs.LIGHTS],
            "etfs": etfs,
            "sentiment": {
                "turnover_date": t_last,
                "turnover": (mk["turnover"].get(t_last) or {}).get("amount"),
                "ma5": (mk["turnover"].get(t_last) or {}).get("ma5"),
                "tp": tp,
                "margin_date": m_last,
                "margin": (mk["margin"].get(m_last) or {}).get("balance"),
                "margin_net": (mk["margin"].get(m_last) or {}).get("net"),
                "mp": mp,
                "zone": rs.zone(tp, mp),
            },
            "portfolio": {k: data["portfolio"][k] for k in ("ret", "bh", "mdd")},
            "start": stg.START,
        }

    def etf_detail(self, code: str, days: int) -> dict:
        """一只 ETF 的历史：收盘价、五盏灯、份额、买卖点、策略净值，画图用。"""
        data = self._resonance()
        rows = data["res"]["etfs"].get(code)
        if not rows:
            return {"error": f"没有 {code} 的数据"}
        rows = rows[-days:]
        since = rows[0]["date"]
        run = data["runs"][code]
        flows = self.store.share_flows([code], since=since).get(code, [])
        by_date = {f["date"]: f for f in flows}
        return {
            "code": code, "name": self.cfg.name_of(code),
            "dates": [r["date"] for r in rows],
            "close": [r["close"] for r in rows],
            "states": [[r["states"][k] for k, _ in rs.LIGHTS] for r in rows],
            "verdict": [r["verdict"] for r in rows],
            "cp": [r["cp"] for r in rows],
            "shares": [(by_date.get(r["date"]) or {}).get("shares") for r in rows],
            "flow": [(by_date.get(r["date"]) or {}).get("flow") for r in rows],
            "trades": [t for t in run["trades"] if t["date"] >= since],
            "sensitivity": [{"name": label, **stg.run(data["res"]["etfs"][code], self.cfg.group_of(code), execution_delay=delay, cost_bp=cost)["metrics"]}
                            for label,delay,cost in (("T+1 / 0bp",1,0),("T+1 / 2bp",1,2),("T+2 / 2bp",2,2),("T+2 / 5bp",2,5))],
            "rounds": run["rounds"],
            "nav": [n for n in run["nav"] if n[0] >= since],
            "metrics": run["metrics"], "holding": run["holding"], "pending": run["pending"],
            "evidence": [rs.evidence(r) for r in rows[-1:]][0],
        }

    def _share_summary(self) -> dict | None:
        """份额汇总。份额是 T+1 数据、一天才变一次，一分钟重算一次足够。"""
        ts, data = self._shares
        if data is None or time.time() - ts > 60:
            from . import shares as sh

            try:
                data = sh.summary(self.cfg, self.store)
                hot = {h["group"] for h in sh.abnormal_groups(
                    data, self.cfg.share_alert_min, self.cfg.share_alert_mult)}
                for g in data["groups"]:
                    g["abnormal"] = g["group"] in hot
            except Exception as exc:
                data = {"date": None, "codes": [], "groups": [], "error": str(exc)}
            self._shares = (time.time(), data)
        return data

    def _coverage_summary(self) -> dict:
        row = self.store.conn.execute(
            "SELECT MAX(date) d, COUNT(*) n FROM etf_daily"
        ).fetchone()
        # 网页每 3 秒轮询一次。分钟线表补完通达信后有几十万行，GROUP BY + COUNT(*)
        # 要扫全表（实测 190ms）；按粒度倒着走 ix_intraday_date 取最新日期不到 1ms
        intraday = []
        for freq in self.cfg.intraday_freqs:
            r = self.store.conn.execute(
                "SELECT date FROM etf_intraday WHERE freq=? ORDER BY date DESC LIMIT 1",
                (freq,),
            ).fetchone()
            if r:
                intraday.append({"freq": freq, "last": r[0]})
        return {
            "daily_last": row["d"] if row else None,
            "daily_rows": row["n"] if row else 0,
            "intraday": intraday,
        }


def make_handler(monitor: Monitor):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass  # 别把每个轮询请求都打到终端上

        # -- helpers --
        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except ValueError:
                return {}

        # -- routes --
        def do_GET(self):
            try:
                if self.path.split("?", 1)[0] == "/api/etf-replay":
                    from urllib.parse import parse_qs, urlparse

                    code = parse_qs(urlparse(self.path).query).get("code", [""])[0]
                    return self._json(monitor.etf_replay.series.get(code, {"error": "分钟数据暂未就绪"}))
                if self.path.split("?", 1)[0] == "/api/board-flow-tiers":
                    from urllib.parse import parse_qs, urlparse

                    q = parse_qs(urlparse(self.path).query)
                    return self._json(monitor.board_flow.tiers(q.get("code", [""])[0], q.get("date", [""])[0]))
                if self.path.startswith("/api/radar?"):
                    from urllib.parse import parse_qs, urlparse
                    days = 60 if parse_qs(urlparse(self.path).query).get("days") == ["60"] else 20
                    return self._json(monitor.radar.build(days))
                if self.path == "/api/closing-signals":
                    from .signals import build
                    ts, data = monitor.signal_cache
                    if data is None or time.monotonic()-ts >= 60:
                        data = build(monitor.cfg, monitor.store)
                        monitor.signal_cache = (time.monotonic(), data)
                    return self._json(data)
                if self.path == "/api/events":
                    from .research import reports
                    return self._json(reports(monitor.cfg, monitor.store))
                if self.path == "/api/futures":
                    from .research import basis
                    ts, data = monitor.basis_cache
                    if time.time()-ts > 45 or not data:
                        try:
                            data = basis()
                            monitor.basis_cache = (time.time(), data)
                        except Exception:
                            return self._json({"rows": [], "error": "期指行情暂不可用"})
                    return self._json(data)
                if self.path == "/api/market-live":
                    return self._json(monitor.market_live.view())
                if self.path.split("?", 1)[0] == "/api/board-flow":
                    from urllib.parse import parse_qs, urlparse

                    day = parse_qs(urlparse(self.path).query).get("date", [""])[0]
                    return self._json(monitor.board_flow.view(day))
                if self.path.startswith("/api/state"):
                    return self._json(monitor.state())
                if self.path.startswith("/api/resonance"):
                    return self._json(monitor.resonance_view())
                if self.path.startswith("/api/flow-chart"):
                    from urllib.parse import parse_qs, urlparse
                    from .flow_chart import build

                    q = parse_qs(urlparse(self.path).query)
                    basket = (q.get("basket") or ["all"])[0]
                    if basket not in ("all", "original") and basket not in monitor.cfg.indexes:
                        return self._json({"error": "未知篮子"}, 400)
                    days = max(0, min(2000, int((q.get("days") or ["0"])[0])))
                    return self._json(build(monitor.cfg, monitor.store, basket, days))
                if self.path.startswith("/api/etf"):
                    from urllib.parse import parse_qs, urlparse

                    q = parse_qs(urlparse(self.path).query)
                    days = max(20, min(1000, int((q.get("days") or ["250"])[0])))
                    return self._json(monitor.etf_detail((q.get("code") or [""])[0], days))
                path = self.path.split("?", 1)[0]
                name = "index.html" if path in ("/", "") else path.lstrip("/")
                # lstrip 掉前导斜杠很关键：否则 Path("/a") / "/etc/passwd" 会直接
                # 变成绝对路径。Windows 上的 "C:/..." 形式则由下面的 parents 检查挡住。
                f = (WEB_DIR / name).resolve()
                if WEB_DIR not in f.parents or not f.is_file():
                    return self._send(404, b"not found", "text/plain")
                ctype = ("text/html; charset=utf-8" if f.suffix == ".html"
                         else "application/javascript; charset=utf-8" if f.suffix == ".js"
                         else "text/plain; charset=utf-8")
                return self._send(200, f.read_bytes(), ctype)
            except Exception:
                traceback.print_exc()
                self._send(500, b"server error", "text/plain")

        def do_POST(self):
            try:
                body = self._body()
                if self.path.startswith("/api/control"):
                    act = body.get("action")
                    if act == "start":
                        err = monitor.start()
                        return self._json({"ok": not err, "error": err})
                    if act == "stop":
                        monitor.stop()
                        return self._json({"ok": True})
                    return self._json({"ok": False, "error": "未知操作"}, 400)
                if self.path.startswith("/api/settings"):
                    return self._json({"ok": True,
                                       "settings": monitor.update_settings(body)})
                if self.path.startswith("/api/fetch"):
                    err = monitor.fetch_daily_async()
                    return self._json({"ok": not err, "error": err})
                return self._json({"ok": False, "error": "未知接口"}, 404)
            except Exception as exc:
                traceback.print_exc()
                self._json({"ok": False, "error": str(exc)}, 500)

    return Handler


class _Server(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 的意思是"可以抢一个正在监听的端口"：再双击一次启动脚本，
    # 第二个实例会跟第一个同时绑在 8765 上、各有一份监控状态，网页轮询时忽而
    # "监控中"忽而"已停止"。所以 Windows 上关掉它。实测关掉后，关窗口立刻重开
    # 也不会被 TIME_WAIT 卡住。macOS/Linux 上保持默认，那边重启要靠它。
    allow_reuse_address = sys.platform != "win32"


def _already_running(host: str, port: int) -> bool:
    """这个端口上是不是已经有一个我们的监控在跑。"""
    import urllib.request

    # 显式不走代理：开着 Clash 的时候，本机地址也可能被系统代理截走
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}/api/state", timeout=2) as r:
            return "running" in json.loads(r.read().decode("utf-8"))
    except Exception:
        return False


def run(cfg: Config, *, host: str = "127.0.0.1", port: int = 8765,
        open_browser: bool = True, autostart: bool = False):
    url = f"http://{host}:{port}/"
    if _already_running(host, port):
        # 双击快捷方式 = "打开监控"：已经在跑就只开网页，不再起第二个
        print(f"监控已经在运行了：{url}\n不重复启动，直接打开界面。")
        if open_browser:
            webbrowser.open(url)
        return

    store = Store(cfg.db_path, multithread=True)
    monitor = Monitor(cfg, store)

    try:
        httpd = _Server((host, port), make_handler(monitor))
    except OSError as exc:
        store.close()
        raise SystemExit(f"端口 {port} 被别的程序占用了（{exc}）。"
                         f"可以换个端口：serve --port {port + 1}")
    print(f"界面已启动：{url}")
    print(f"数据库：{cfg.db_path}")
    print("关掉这个窗口就停止。\n")

    if autostart:
        err = monitor.start()
        print("自动开始监控" if not err else f"没能自动开始：{err}")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        monitor.board_flow.thread.start()
        monitor.market_live.thread.start()
        monitor.etf_replay.thread.start()
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止…")
    finally:
        monitor.board_flow.stop.set()
        monitor.market_live.stop.set()
        monitor.stop()
        httpd.server_close()
        store.close()

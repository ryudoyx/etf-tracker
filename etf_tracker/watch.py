"""盘中实时监控 + 告警。

每隔 N 秒拉一次实时快照，跟历史同一时点的累计成交额比，超阈值就告警。

三类告警，强度递增：
  surge   单只放量 —— 可能只是某个大户或套利盘
  tail    尾盘放量 —— 汇金类资金习惯尾盘扫
  basket  同组多只齐放量 —— 一篮子扫货，最像国家队
"""

from __future__ import annotations

import datetime
import subprocess
import time
from dataclasses import dataclass, field

from . import realtime as rt
from . import resonance as rs
from .config import Config
from .fmt import pad
from .store import Store

TAIL_MINUTE = rt.trading_minute("14:30:00")


@dataclass
class Alert:
    kind: str
    code: str
    ratio: float
    amount: float
    text: str


@dataclass
class Watcher:
    cfg: Config
    store: Store
    threshold: float = 1.8
    cooldown: int = 1800  # 同一个告警多久内不重复播报（秒）
    notify: bool = True
    _last: dict[str, float] = field(default_factory=dict)

    def __post_init__(self):
        """从库里恢复今天已播报过的告警时间。

        不恢复的话，中途重启 watch 会把上午已经播过的异动重新播一遍。
        """
        today = datetime.date.today()
        for r in self.store.alerts_of(today.isoformat()):
            key = f"{r['kind']}:{r['code']}"
            try:
                ts = datetime.datetime.strptime(r["fired_at"], "%Y-%m-%d %H:%M:%S")
            except (ValueError, TypeError):
                continue
            self._last[key] = max(self._last.get(key, 0), ts.timestamp())

    # -- 告警投递 -----------------------------------------------------------

    def _should_fire(self, key: str) -> bool:
        now = time.time()
        if now - self._last.get(key, 0) < self.cooldown:
            return False
        self._last[key] = now
        return True

    def _notify_os(self, title: str, text: str):
        """弹一条系统通知。失败一律吞掉 —— 通知不通不能影响监控本身。

        网页界面不靠这个，它用浏览器自己的 Notification API，跨平台更稳。
        """
        if not self.notify:
            return
        import sys

        try:
            if sys.platform == "darwin":
                subprocess.run(
                    ["osascript", "-e",
                     f'display notification {text!r} with title {title!r} '
                     f'sound name "Glass"'],
                    capture_output=True, timeout=5,
                )
            elif sys.platform == "win32":
                # 走 PowerShell 的气泡提示，不依赖任何第三方模块
                safe_t = title.replace("'", "''")
                safe_x = text.replace("'", "''")
                ps = (
                    "[reflection.assembly]::LoadWithPartialName('System.Windows.Forms')"
                    "|Out-Null;"
                    "$n=New-Object System.Windows.Forms.NotifyIcon;"
                    "$n.Icon=[System.Drawing.SystemIcons]::Information;"
                    "$n.BalloonTipTitle='" + safe_t + "';"
                    "$n.BalloonTipText='" + safe_x + "';"
                    "$n.Visible=$true;$n.ShowBalloonTip(10000);"
                    "Start-Sleep -Seconds 10;$n.Dispose()"
                )
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
        except Exception:
            pass

    def fire(self, a: Alert, date: str, clock: str, echo: bool = True) -> bool:
        """播报一条告警。被冷却压住时返回 False。"""
        key = f"{a.kind}:{a.code}"
        if not self._should_fire(key):
            return False
        if echo:
            icon = {"basket": "🔴", "tail": "🟠", "surge": "🟡"}.get(a.kind, "•")
            print(f"\n{icon} [{clock}] {a.text}", flush=True)
        self.store.record_alert(date, clock, a.kind, a.code, a.ratio, a.amount, a.text)
        self._notify_os(f"ETF 异动 {clock}", a.text)
        return True

    # -- 单轮检查 -----------------------------------------------------------

    def check(self, profiles: dict, codes: list[str] | None = None, ctx: dict | None = None):
        """拉一轮实时行情，算倍数、挑告警。只返回数据，不打印。

        ctx：resonance.intraday_context() 的结果。给了就顺带算盘中共振（位置、综合概率、
        溢价），挂在 snapshot["res"] 上；跟踪指数的行情跟 ETF 同一个请求一起拉。
        返回 (date, clock, tmin, rows, alerts)，rows 是
        [(code, snapshot, ratio, chg), ...] 按倍数降序。
        """
        codes = codes or [e.code for e in self.cfg.active]
        idx_codes = sorted({c["idx"] for c in (ctx or {}).values() if c.get("idx")})
        snaps = rt.fetch_snapshots(codes + idx_codes, timeout=self.cfg.req_kw["timeout"])
        idx_snaps = {k: snaps.pop(k) for k in idx_codes if k in snaps}
        if not snaps:
            return "", "", 0, [], []

        any_snap = next(iter(snaps.values()))
        clock, date = any_snap["time"], any_snap["date"]
        if date != datetime.date.today().isoformat():
            # 快照日期不是今天 = 今天休市（周末/节假日）。快照停在上个交易日收盘，
            # 不拦的话会拿收盘全天量去比基准，休市日一整天每 30 分钟播一次"尾盘放量"。
            # 调用方拿 date 跟今天比就知道是休市。
            return date, clock, 0, [], []
        tmin = rt.trading_minute(clock)
        self._attach_direction(snaps, date)

        rows = []
        for code, s in snaps.items():
            exp = rt.expected_amount(profiles.get(code, []), tmin)
            ratio = s["amount"] / exp if exp else None
            chg = (s["price"] / s["prev_close"] - 1) * 100 if s["prev_close"] else 0.0
            c = (ctx or {}).get(code)
            if c and c["hist"]:
                s["res"] = rs.intraday(c["hist"], c["idx_hist"], s, idx_snaps.get(c["idx"]),
                                       ratio, c["last"])
            rows.append((code, s, ratio, chg))
        rows.sort(key=lambda r: -(r[2] or 0))

        alerts: list[Alert] = []

        # 单只放量 / 尾盘放量
        for code, s, ratio, chg in rows:
            if ratio is None or ratio < self.threshold:
                continue
            name = self.cfg.name_of(code)
            res = s.get("res") or {}
            where = ""
            if res.get("pp") is not None:
                # 低位放量 = 吸筹，高位放量 = 出货（Resonance 的判法）
                td = res.get("td")
                where = f"，位置 {res['pp']:.0f}%" + (f"·{rs.DIRECTION_CN[td]}" if td != "NEUTRAL" else "")
            detail = (f"累计 {s['amount'] / 1e8:.1f} 亿，{chg:+.2f}%{where}"
                      + rt.direction_note(s.get("buy_ratio"), chg))
            if tmin >= TAIL_MINUTE:
                alerts.append(Alert("tail", code, ratio, s["amount"],
                                    f"{name} 尾盘放量 {ratio:.2f}x（{detail}）"))
            else:
                alerts.append(Alert("surge", code, ratio, s["amount"],
                                    f"{name} 放量 {ratio:.2f}x（{detail}）"))

        # 同组齐放量：阈值放宽一档，但要求组内至少 2 只
        by_group: dict[str, list] = {}
        for code, s, ratio, chg in rows:
            if ratio is not None:
                by_group.setdefault(self.cfg.group_of(code), []).append((code, ratio, s, chg))
        for group, members in by_group.items():
            hot = [m for m in members if m[1] >= self.threshold * 0.85]
            if len(members) >= 2 and len(hot) >= 2:
                med = sorted(m[1] for m in hot)[len(hot) // 2]
                tot = sum(m[2]["amount"] for m in hot)
                # 组内合计的外盘占比：按成交量加权，不是几只的简单平均
                buy = sum(m[2].get("buy_vol") or 0 for m in hot)
                sell = sum(m[2].get("sell_vol") or 0 for m in hot)
                chg = sorted(m[3] for m in hot)[len(hot) // 2]
                note = rt.direction_note(buy / (buy + sell) if buy + sell else None, chg)
                alerts.append(Alert(
                    "basket", group, med, tot,
                    f"{group} 组 {len(hot)}/{len(members)} 只齐放量，中位 {med:.2f}x，"
                    f"合计 {tot / 1e8:.1f} 亿{note} ← 像一篮子扫货"))

        return date, clock, tmin, rows, alerts

    def _attach_direction(self, snaps: dict, date: str):
        """给每个快照挂上外盘/内盘（腾讯），顺手把当天的值记进库。

        每轮覆盖写，收盘后库里留下的就是全天的外盘/内盘。攒上一段时间，就能按每只
        ETF 自己的常态判断"今天偏买还是偏卖"，不用拿一个固定的 60% 硬比。
        拉不到就不显示方向，放量监控照常。
        """
        try:
            direction = rt.fetch_direction(list(snaps), trade_date=date)
        except Exception:
            direction = {}
        for code, s in snaps.items():
            d = direction.get(code) or {}
            s["buy_ratio"] = d.get("buy_ratio")
            s["buy_vol"], s["sell_vol"] = d.get("buy"), d.get("sell")
        if direction:
            try:
                self.store.upsert_direction(date, direction)
            except Exception:
                pass  # 记不进库不影响监控

    def print_round(self, clock: str, tmin: int, rows, show_table: bool):
        if show_table:
            self._print_table(rows, clock, tmin)
        elif rows:
            top = rows[0]
            hot_n = sum(1 for r in rows if (r[2] or 0) >= self.threshold)
            print(f"\r[{clock}] 进度 {tmin}/240 分钟  最高 "
                  f"{self.cfg.name_of(top[0])} {(top[2] or 0):.2f}x  "
                  f"超阈值 {hot_n}/{len(rows)}   ", end="", flush=True)

    def _print_table(self, rows, clock: str, tmin: int):
        print(f"\n[{clock}]  日内进度 {tmin}/240 分钟   基准 = 历史同一时点累计成交额中位数")
        print(pad("代码", 11) + pad("名称", 24) + pad("累计(亿)", 11, ">")
              + pad("基准(亿)", 11, ">") + pad("倍数", 9, ">") + pad("涨跌%", 9, ">")
              + pad("外盘", 7, ">") + pad("位置", 7, ">") + pad("综合", 7, ">"))
        print("-" * 99)
        for code, s, ratio, chg in rows:
            base = s["amount"] / ratio if ratio else None
            mark = "  ←" if ratio and ratio >= self.threshold else ""
            buy = s.get("buy_ratio")
            res = s.get("res") or {}
            print(pad(code, 11) + pad(self.cfg.name_of(code), 24)
                  + pad(f"{s['amount'] / 1e8:.2f}", 11, ">")
                  + pad(f"{base / 1e8:.2f}" if base else "-", 11, ">")
                  + pad(f"{ratio:.2f}x" if ratio else "-", 9, ">")
                  + pad(f"{chg:+.2f}", 9, ">")
                  + pad(f"{buy:.0%}" if buy is not None else "-", 7, ">")
                  + pad(f"{res['pp']:.0f}%" if res.get("pp") is not None else "-", 7, ">")
                  + pad(f"{res['cp']:.0f}" if res.get("cp") is not None else "-", 7, ">") + mark)


def run(cfg: Config, store: Store, *, interval: int, threshold: float,
        freq: int, once: bool, table: bool, notify: bool):
    codes = [e.code for e in cfg.active]

    # 基准来自库里的历史分钟数据，不含今天
    today = datetime.date.today().isoformat()
    profiles = rt.build_profiles(store, codes, freq=freq, exclude_date=today,
                                 days=cfg.baseline_days)
    missing = [c for c in codes if c not in profiles]
    if not profiles:
        print(f"库里没有可用的 {freq} 分钟历史，先跑 bootstrap 再来。")
        return
    d = profiles.dates
    try:
        ctx = rs.intraday_context(cfg, store)
    except Exception as exc:  # 共振数据没准备好（没跑 backfill-market）不影响放量监控
        ctx = None
        print(f"（盘中共振没启用：{exc}）")
    print(f"实时监控启动：{len(codes)} 只标的，{interval} 秒一轮，阈值 {threshold:.2f}x")
    print(f"基准 = {freq} 分钟日内曲线，最近 {len(d)} 个完整交易日（{d[0]} ~ {d[-1]}）")
    if missing:
        print(f"⚠️ 这些标的没有历史基准，会被跳过：{missing}")
    print("按 Ctrl-C 停止\n")

    watcher = Watcher(cfg, store, threshold=threshold, notify=notify)

    try:
        while True:
            clock = time.strftime("%H:%M:%S")
            weekday = datetime.date.today().weekday() < 5
            if not (weekday and rt.is_trading_now(clock)):
                if once:
                    print(f"[{clock}] 非交易时段。")
                    return
                print(f"\r[{clock}] 非交易时段，等待中…        ", end="", flush=True)
                time.sleep(min(interval, 60))
                continue

            try:
                date, tick, tmin, rows, alerts = watcher.check(profiles, ctx=ctx)
                if date and date != datetime.date.today().isoformat():
                    print(f"\r[{clock}] 今天休市（行情停在 {date}），不告警。    ",
                          end="", flush=True)
                    if once:
                        return
                    time.sleep(600)
                    continue
                watcher.print_round(tick or clock, tmin, rows, show_table=table)
                for a in alerts:
                    watcher.fire(a, date, tick or clock)
            except Exception as exc:
                print(f"\n[{clock}] 本轮抓取失败（不影响下一轮）：{exc}", flush=True)

            if once:
                return
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止。")

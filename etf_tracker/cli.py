"""命令行入口。

    python -m etf_tracker bootstrap     首次建库，把源上能给的历史一次拉满
    python -m etf_tracker daily         每日增量（收盘后跑，这是长期跟踪的主命令）
    python -m etf_tracker status        看每个标的攒了多少数据
    python -m etf_tracker report        放量/尾盘/同步性分析
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import traceback

from . import config as cfg_mod
from . import sources
from .store import Store


def json_output(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str, allow_nan=False)


def _log(msg: str):
    print(msg, flush=True)


def _unsettled_day(now: datetime.datetime | None = None) -> str | None:
    """还没收盘的交易日：15:00 前返回今天的日期，之后返回 None。

    盘中抓到的"今天"那根日线是半截的。成交量之后会被收盘后的抓取覆盖，但成交额
    只在为空时回填 —— 半截的成交额一旦写进去，就再也不会被纠正。所以盘中
    （比如在网页上点"抓最新数据"）一律不写今天的日线和成交额。分钟线没这个问题，
    upsert 会整根覆盖。
    """
    now = now or datetime.datetime.now()
    return now.date().isoformat() if now.time() < datetime.time(15, 0) else None


def cmd_fetch(cfg: cfg_mod.Config, store: Store, *, full: bool, do_intraday: bool) -> int:
    """抓一轮。返回失败的项数，0 表示全部成功。"""
    kw = cfg.req_kw
    n_daily = n_min = n_fail = 0
    skip_day = _unsettled_day()

    for etf in cfg.active:
        label = f"{etf.code} {etf.name}"

        # --- 日线 ---
        try:
            datalen = sources.SINA_MAX_BARS if full else 30
            bars = sources.fetch_daily(etf.code, datalen=datalen, **kw)
            if skip_day:
                bars = [b for b in bars if b.dt < skip_day]
            got = store.upsert_daily(bars, src="sina")
            n_daily += got
            store.log("daily", etf.code, None, got, True)
            _log(f"  [日线] {label}: {got} 根  {bars[0].dt if bars else '-'} → {bars[-1].dt if bars else '-'}")
        except Exception as exc:
            n_fail += 1
            store.log("daily", etf.code, None, 0, False, str(exc)[:200])
            _log(f"  [日线] {label}: 失败 {exc}")

        # --- 用 60 分钟线聚合回填日线成交额 ---
        if cfg.daily_fill_amount:
            try:
                amounts = sources.daily_amount_from_60min(etf.code, **kw)
                if skip_day:
                    amounts = {d: a for d, a in amounts.items() if d < skip_day}
                store.fill_daily_amount(etf.code, amounts)
                _log(f"  [成交额] {label}: 回填 {len(amounts)} 个交易日")
            except Exception as exc:
                n_fail += 1
                _log(f"  [成交额] {label}: 失败 {exc}")

        # --- 分钟线 ---
        if do_intraday:
            for freq in cfg.intraday_freqs:
                try:
                    bars = sources.fetch_intraday(etf.code, freq, **kw)
                    got = store.upsert_intraday(bars, freq, src="sina")
                    n_min += got
                    store.log("intraday", etf.code, freq, got, True)
                    span = f"{bars[0].dt} → {bars[-1].dt}" if bars else "-"
                    _log(f"  [{freq}分钟] {label}: {got} 根  {span}")
                except Exception as exc:
                    n_fail += 1
                    store.log("intraday", etf.code, freq, 0, False, str(exc)[:200])
                    _log(f"  [{freq}分钟] {label}: 失败 {exc}")

    _log(f"\n完成：日线 {n_daily} 行，分钟线 {n_min} 行 → {store.path}")
    if skip_day:
        _log(f"（还没收盘，{skip_day} 的日线和成交额先不写，收盘后再抓）")
    if n_fail:
        _log(f"⚠️ 有 {n_fail} 项抓取失败，见上面标「失败」的行")
    return n_fail


def _backup(cfg: cfg_mod.Config, store: Store):
    """抓完顺手备份一份。备份失败不影响已经落库的数据，只提示。"""
    if cfg.backup_keep <= 0:
        return
    try:
        path = store.backup(cfg.backup_dir, keep=cfg.backup_keep)
        _log(f"备份 → {path}（保留最近 {cfg.backup_keep} 份）")
    except Exception as exc:
        _log(f"⚠️ 备份失败（已抓到的数据不受影响）：{exc}")


def cmd_backfill_em(cfg: cfg_mod.Config, store: Store, codes: list[str] | None) -> int:
    """用东财补更长的日线历史（含成交额、换手率）。返回失败的标的数。

    东财 kline 端点对密集请求会按端点封 IP，恢复要数小时。这条命令只在建库时
    跑一次，之后日常增量都走新浪（新浪的日线、分钟线、实时行情都不受东财封禁影响）。
    """
    import time

    targets = [e for e in cfg.active if not codes or e.code in codes]
    skip_day = _unsettled_day()
    n_fail = 0
    _log(f"东财补历史：{len(targets)} 个标的，请求间隔已放慢到 3 秒\n")
    for etf in targets:
        try:
            bars, extra = sources.fetch_daily_eastmoney(etf.code)
            if skip_day:
                # 盘中东财会把今天还没走完的那根也给出来，成交额是半截的
                bars = [b for b in bars if b.dt < skip_day]
            if not _unit_check(store, etf.code, bars):
                n_fail += 1
                _log(f"  {etf.code} {etf.name}: 单位自检没过，已跳过（详见上一行）")
                store.log("daily_em", etf.code, None, 0, False, "unit check failed")
                continue
            got = store.upsert_daily(bars, src="eastmoney", extra=extra,
                                     keep_existing_amount=False)
            store.log("daily_em", etf.code, None, got, True)
            _log(f"  {etf.code} {etf.name}: {got} 根  {bars[0].dt} → {bars[-1].dt}")
        except Exception as exc:
            n_fail += 1
            store.log("daily_em", etf.code, None, 0, False, str(exc)[:200])
            _log(f"  {etf.code} {etf.name}: 失败（多半是被限流了，过几小时再试） {exc}")
        time.sleep(3.0)
    return n_fail


def cmd_backfill_tdx(cfg: cfg_mod.Config, store: Store, codes: list[str] | None,
                     since: str | None) -> int:
    """从通达信补分钟线。只补库里没有的 bar，已有的新浪数据一根不动。返回失败项数。

    通达信 1 分钟线约留 95 个交易日、5 分钟线约 2 年（2026-09 实测），比新浪长得多，
    漏抓的日子基本都能从这里捡回来。
    """
    from . import tdx

    targets = [e for e in cfg.active if not codes or e.code in codes]
    skip_day = _unsettled_day()  # 盘中别补今天那半截
    n_fail = 0
    with tdx.connect() as api:
        _log(f"通达信补分钟线：{len(targets)} 个标的，粒度 {cfg.intraday_freqs}，"
             f"服务器 {api.host}，{'从 ' + since if since else '服务器给多少补多少'}\n")
        for etf in targets:
            for freq in cfg.intraday_freqs:
                label = f"{etf.code} {etf.name} {freq}分钟"
                try:
                    bars = tdx.fetch_bars(api, etf.code, freq, since=since, before=skip_day)
                    ok, msg = tdx.unit_check(store, etf.code, freq, bars)
                    if not ok:
                        n_fail += 1
                        store.log("intraday_tdx", etf.code, freq, 0, False, msg)
                        _log(f"  {label}: ⚠️ 单位自检没过（{msg}），已拒绝写入")
                        continue
                    got = store.insert_intraday_missing(bars, freq, src="tdx")
                    store.log("intraday_tdx", etf.code, freq, got, True)
                    span = f"{bars[0].dt[:10]} → {bars[-1].dt[:10]}" if bars else "-"
                    _log(f"  {label}: 通达信 {len(bars)} 根（{span}），补进 {got} 根。{msg}")
                except Exception as exc:
                    n_fail += 1
                    store.log("intraday_tdx", etf.code, freq, 0, False, str(exc)[:200])
                    _log(f"  {label}: 失败 {exc}")
    return n_fail


def cmd_fetch_shares(cfg: cfg_mod.Config, store: Store, since: str, *, quiet: bool = False) -> int:
    """抓交易所份额，since 之后库里缺的都补上。每日增量和回补历史共用。返回失败项数。

    上交所一次请求返回一天的全部沪市 ETF，所以按交易日逐天取（交易日取自库里的日线）；
    当天的份额交易所第二天才给，取不到就留着下次再取。深交所按代码分段取。
    """
    import time

    from . import shares as sh

    say = (lambda *_: None) if quiet else _log
    codes = [e.code for e in cfg.active]
    sh_codes = [c for c in codes if c.startswith("sh")]
    sz_codes = [c for c in codes if c.startswith("sz")]
    n_fail = 0

    if sh_codes:
        have = {c: store.share_dates(c) for c in sh_codes}
        days = [r[0] for r in store.conn.execute(
            "SELECT DISTINCT date FROM etf_daily WHERE code LIKE 'sh%' AND date >= ? ORDER BY date",
            (since,))]
        todo = [d for d in days if any(d not in have[c] for c in sh_codes)]
        got = fail = 0
        for i, d in enumerate(todo, 1):
            try:
                m = sh.fetch_sse(d, sh_codes)
                store.upsert_shares([(c, d, v, "sse") for c, v in m.items()])
                got += len(m)
            except Exception as exc:
                fail += 1
                say(f"  上交所 {d}: 失败 {exc}")
            if i % 100 == 0:
                say(f"  …上交所 {i}/{len(todo)} 天")
            time.sleep(0.2)
        n_fail += fail
        store.log("shares", "sse", None, got, fail == 0)
        say(f"  [份额] 上交所：查了 {len(todo)} 个交易日，写入 {got} 条"
            + (f"，{fail} 天失败" if fail else ""))

    today = datetime.date.today().isoformat()
    for code in sz_codes:
        try:
            rows = []
            for a, b in sh.szse_windows(since, today):
                m = sh.fetch_szse(code, a, b)
                rows += [(code, d, v, "szse") for d, v in m.items()]
                time.sleep(0.3)
            store.upsert_shares(rows)
            store.log("shares", code, None, len(rows), True)
            say(f"  [份额] 深交所 {code}：写入 {len(rows)} 条")
        except Exception as exc:
            n_fail += 1
            store.log("shares", code, None, 0, False, str(exc)[:200])
            say(f"  [份额] 深交所 {code}：失败 {exc}")
    return n_fail


def cmd_fetch_market(cfg: cfg_mod.Config, store: Store, *, full: bool = False) -> int:
    """指数日线、两市成交额、两市融资余额。full=True 回补历史，否则只取最近一段。

    这些都能随时重新取（新浪、通达信、东财都给得了很长的历史），所以失败只提示、
    下次自动补。返回失败项数。
    """
    from . import market, tdx

    kw = cfg.req_kw
    skip_day = _unsettled_day()
    n_fail = 0

    # 各组跟踪的指数：共振方向因子、盘中溢价的参照
    for code in sorted(set(cfg.indexes.values())):
        try:
            bars = market.fetch_index_daily(code, datalen=sources.SINA_MAX_BARS if full else 30, **kw)
            if skip_day:
                bars = [b for b in bars if b.dt < skip_day]
            store.upsert_index_daily(bars)
            span = f"{bars[0].dt} → {bars[-1].dt}" if bars else "-"
            _log(f"  [指数] {code}: {len(bars)} 根  {span}")
        except Exception as exc:
            n_fail += 1
            _log(f"  [指数] {code}: 失败 {exc}")

    # 两市成交额：通达信的上证综指 + 深证综指
    try:
        with tdx.connect() as api:
            rows = market.fetch_turnover(api, days=2400 if full else 30, before=skip_day)
        store.upsert_turnover(rows, src="tdx")
        store.log("turnover", "market", None, len(rows), True)
        _log(f"  [两市成交额] {len(rows)} 天  {rows[0][0] if rows else '-'} → {rows[-1][0] if rows else '-'}")
    except Exception as exc:
        n_fail += 1
        store.log("turnover", "market", None, 0, False, str(exc)[:200])
        _log(f"  [两市成交额] 失败 {exc}")

    # 两市融资余额（T+1）：东财，不通就退回交易所官网补最近几天
    try:
        rows = market.fetch_margin_em(pages=None if full else 1)
        src = "em"
    except Exception as exc:
        _log(f"  [融资] 东财失败（{exc}），改用交易所官网")
        try:
            rows = market.fetch_margin_exchanges(market.recent_start(15), datetime.date.today().isoformat())
            src = "exchange"
        except Exception as exc2:
            rows, src = [], None
            n_fail += 1
            store.log("margin", "market", None, 0, False, str(exc2)[:200])
            _log(f"  [融资] 交易所官网也失败 {exc2}")
    if rows:
        store.upsert_margin(rows, src=src)
        store.log("margin", "market", None, len(rows), True)
        dates = sorted(r[0] for r in rows)
        _log(f"  [融资] {len(rows)} 天  {dates[0]} → {dates[-1]}（{src}）")
    return n_fail


def _fire_once(store: Store, watcher, kind: str, code: str, text: str, prefix: str):
    """同一件事只报一次：message 以 prefix 开头的告警已经有了就跳过。"""
    import time

    from .watch import Alert

    if store.conn.execute("SELECT 1 FROM alerts WHERE kind=? AND message LIKE ?",
                          (kind, prefix + "%")).fetchone():
        return False
    watcher.fire(Alert(kind, code, 0.0, 0.0, text), datetime.date.today().isoformat(),
                 time.strftime("%H:%M:%S"), echo=False)
    return True


def daily_resonance(cfg: cfg_mod.Config, store: Store) -> None:
    """每日顺手更新指数、两市成交额、融资余额，算共振和策略信号，有新情况就记告警。

    - 某只 ETF 从别的状态进入"机会共振/危险共振"：记一条
    - 策略今天出了买入/卖出信号（按规则下一交易日开盘执行）：记一条
    份额和融资是 T+1 公布的，今天这两盏灯常常还没数据；明天补齐后信号可能变，文字里会说明。
    这一步失败不影响行情数据，也不算进退出码。
    """
    from . import resonance as rs
    from . import strategy as stg
    from .watch import Watcher

    try:
        from .research import refresh
        for err in refresh(cfg, store):
            _log(f"  研究数据更新失败：{err}")
        n = cmd_fetch_market(cfg, store)
        try:
            from .signals import snapshot
            snapshot(cfg, store)
        except Exception as exc:
            _log(f"  收盘评分快照更新失败：{exc}")
        if n:
            _log(f"  ⚠️ 市场数据有 {n} 项没抓到，下次会自动补")
        res = rs.compute_all(cfg, store)
        w = Watcher(cfg, store, notify=bool(store.get_setting("notify_os", False)))
        summary = []
        for code, rows in res["etfs"].items():
            if len(rows) < 2:
                continue
            cur, prev = rows[-1], rows[-2]
            name = cfg.name_of(code)
            summary.append(f"{name} {cur['verdict']}")
            missing = "、".join(x for x, v in (("份额", cur["sp"]), ("融资", cur["mp"])) if v is None)
            note = f"（{missing}数据还没公布，补齐后可能变）" if missing else ""
            if cur["verdict"] != "中性" and cur["verdict"] != prev["verdict"]:
                color = "green" if cur["verdict"] == "机会共振" else "red"
                lit = "、".join(nm for k, nm in rs.LIGHTS if cur["states"][k] == color)
                prefix = f"{cur['date']} {name} 进入{cur['verdict']}"
                _fire_once(store, w, "resonance", code, f"{prefix}：{lit}{note}", prefix)
            run = stg.run(rows, cfg.group_of(code))
            pend = run["pending"]
            if pend and pend["signal_date"] == cur["date"]:
                act = "买入" if pend["action"] == "BUY" else "卖出"
                prefix = f"{cur['date']} {name} 策略{act}信号"
                _fire_once(store, w, "strategy", code,
                           f"{prefix}：{pend['reason']}，按规则下一交易日开盘执行{note}（仅供参考）",
                           prefix)
        if summary:
            _log("  [共振] " + "；".join(summary))
    except Exception as exc:
        _log(f"  ⚠️ 共振/市场数据出错（行情数据不受影响，下次会自动补）：{exc}")


def cmd_resonance(cfg: cfg_mod.Config, store: Store, code: str | None, as_json: bool):
    """打印每只 ETF 最新的五盏灯（--code 看单只的判定依据），--json 给别的程序用。"""
    import json

    from . import resonance as rs

    res = rs.compute_all(cfg, store)
    mk = res["market"]
    t_last = max(mk["turnover"]) if mk["turnover"] else None
    m_last = max(mk["margin"]) if mk["margin"] else None
    out = {"sentiment": {"turnover_date": t_last, "tp": mk["tp"].get(t_last),
                         "margin_date": m_last, "mp": mk["mp"].get(m_last),
                         "zone": rs.zone(mk["tp"].get(t_last), mk["mp"].get(m_last))},
           "etfs": []}
    for c, rows in res["etfs"].items():
        if rows and (not code or c == code):
            r = rows[-1]
            out["etfs"].append({"code": c, "name": cfg.name_of(c), "date": r["date"],
                                "verdict": r["verdict"], "states": r["states"],
                                "pp": r["pp"], "sp": r["sp"], "cp": r["cp"], "td": r["td"],
                                "evidence": rs.evidence(r)})
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=1, default=float))
        return
    from .fmt import pad

    sen = out["sentiment"]

    def fmt(v):
        return "-" if v is None else f"{v:.0f}"

    _log(f"市场情绪：{sen['zone'] or '-'}（两市成交额分位 {fmt(sen['tp'])}，{sen['turnover_date']}；"
         f"融资分位 {fmt(sen['mp'])}，{sen['margin_date']}）\n")
    dot = {"red": "●红", "green": "●绿", "gray": "○  "}
    _log(pad("代码", 11) + pad("名称", 22) + "".join(pad(n, 11) for _, n in rs.LIGHTS) + "判定")
    for e in out["etfs"]:
        _log(pad(e["code"], 11) + pad(e["name"], 22)
             + "".join(pad(dot[e["states"][k]], 11) for k, _ in rs.LIGHTS) + e["verdict"])
    if code and out["etfs"]:
        _log("")
        for k, n in rs.LIGHTS:
            _log(f"  {n}：{out['etfs'][0]['evidence'][k]}")


def cmd_backtest(cfg: cfg_mod.Config, store: Store, code: str | None, since: str,
                 fill: str, as_json: bool):
    import json

    from . import resonance as rs
    from . import strategy as stg

    res = rs.compute_all(cfg, store)
    runs = {c: stg.run(rows, cfg.group_of(c), start=since, fill=fill)
            for c, rows in res["etfs"].items() if not code or c == code}
    pf = stg.portfolio(runs)
    if as_json:
        print(json.dumps({"runs": {c: {k: v for k, v in r.items() if k != "nav"} for c, r in runs.items()},
                          "portfolio": {k: pf[k] for k in ("ret", "bh", "mdd")}},
                         ensure_ascii=False, indent=1, default=float))
        return
    _log(f"回测：{since} 起，信号次日{'开盘' if fill == 'open' else '收盘'}成交。"
         "规则是照这段历史校准的，数字偏乐观，仅供参考\n")
    for c, r in runs.items():
        m = r["metrics"]
        _log(f"{c} {cfg.name_of(c)}：策略 {m['ret']:+.1f}%，一直拿着 {m['bh']:+.1f}%，"
             f"最大回撤 {m['mdd']:.1f}%，{m['rounds']} 笔（赚 {m['wins']}），在场 {m['exposure']:.0f}%")
        for t in r["trades"]:
            tail = f"  收益 {t['ret']:+.1f}%" if "ret" in t else f"  卖出门槛 {t.get('threshold')} 次"
            _log(f"   {t['date']} {'买' if t['action'] == 'BUY' else '卖'} @{t['price']:.3f}"
                 f"（信号 {t['signal_date']}：{t['reason']}）{tail}")
        if r["holding"]:
            h = r["holding"]
            _log(f"   持仓中：{h['since']} 买入，浮动 {h['ret']:+.1f}%，出货确认 {h['dist']}/{h['threshold']}")
        if r["pending"]:
            _log(f"   待执行：{r['pending']['action']}（{r['pending']['reason']}）")
    if len(runs) > 1:
        _log(f"\n等权组合：策略 {pf['ret']:+.1f}%，一直拿着 {pf['bh']:+.1f}%，最大回撤 {pf['mdd']:.1f}%")


def daily_shares(cfg: cfg_mod.Config, store: Store) -> int:
    """每日顺手抓份额、查异动。返回没抓到的项数。

    份额随时能从交易所补回来（上交所历史随便翻，深交所按日期段取），所以这里失败
    只提示、下次自动补，不算进退出码，也不弹"抓取失败"通知。
    """
    import time

    from . import shares as sh
    from .watch import Alert, Watcher

    since = (datetime.date.today() - datetime.timedelta(days=20)).isoformat()
    try:
        n_fail = cmd_fetch_shares(cfg, store, since)
        if n_fail:
            _log(f"  ⚠️ 份额有 {n_fail} 项没抓到，下次会自动补")
        summ = sh.summary(cfg, store)
        if not summ["date"]:
            return n_fail
        hits = sh.abnormal_groups(summ, cfg.share_alert_min, cfg.share_alert_mult)
        if not hits:
            _log(f"  [份额] {summ['date']}：各组申赎都在常态范围内")
            return n_fail
        text = sh.alert_text(summ["date"], hits)
        _log(f"  [份额] {text}")
        # 同一个份额日只报一次（网页上手动抓、计划任务再抓，都会走到这里）
        dup = store.conn.execute(
            "SELECT 1 FROM alerts WHERE kind='shares' AND message LIKE ?",
            (f"{summ['date']} 份额异动%",),
        ).fetchone()
        if not dup:
            top = max(hits, key=lambda h: abs(h["flow"]))
            w = Watcher(cfg, store, notify=bool(store.get_setting("notify_os", False)))
            w.fire(Alert("shares", top["group"], top["mult"] or 0.0, top["flow"], text),
                   datetime.date.today().isoformat(), time.strftime("%H:%M:%S"), echo=False)
        return n_fail
    except Exception as exc:
        _log(f"  ⚠️ 份额抓取出错（行情数据不受影响，下次会自动补）：{exc}")
        return 1


def _unit_check(store: Store, code: str, bars: list) -> bool:
    """东财成交量单位是"手"，入库前 ×100 转成股。这个换算一旦错，整个历史库会被
    静默污染 100 倍。拿重叠日期跟库里已有的新浪数据比一次，对不上就拒绝写入。
    """
    existing = {
        r["date"]: r["volume"]
        for r in store.conn.execute(
            "SELECT date, volume FROM etf_daily WHERE code=? AND volume > 0", (code,)
        )
    }
    ratios = [
        b.volume / existing[b.dt]
        for b in bars
        if b.dt in existing and existing[b.dt] and b.volume
    ]
    if len(ratios) < 10:
        _log(f"  {code}: 重叠样本只有 {len(ratios)} 天，跳过单位自检")
        return True
    ratios.sort()
    med = ratios[len(ratios) // 2]
    if 0.97 <= med <= 1.03:
        return True
    hint = "看着像少乘了 100（东财给的是手）" if med < 0.5 else (
        "看着像多乘了 100" if med > 2 else "口径对不上")
    _log(f"  {code}: ⚠️ 东财/新浪成交量中位比值 = {med:.4f}，{hint}。已拒绝写入。")
    return False


def cmd_status(cfg: cfg_mod.Config, store: Store):
    from .fmt import pad

    rows = store.coverage()
    if not rows:
        _log("库还是空的，先跑 bootstrap。")
        return
    _log(pad("类型", 10) + pad("代码", 11) + pad("粒度", 6, ">") + pad("行数", 8, ">")
         + "   " + pad("起", 12) + pad("止", 13) + "名称")
    _log("-" * 92)
    for r in rows:
        freq = "日" if r["freq"] is None else f"{r['freq']}m"
        miss = ""
        if r["kind"] == "daily" and r["missing_amount"]:
            miss = f"   ← 缺成交额 {r['missing_amount']} 行"
        _log(
            pad(r["kind"], 10) + pad(r["code"], 11) + pad(freq, 6, ">")
            + pad(r["n"], 8, ">") + "   " + pad(r["d0"], 12) + pad(r["d1"], 13)
            + cfg.name_of(r["code"]) + miss
        )


def main(argv=None):
    p = argparse.ArgumentParser(prog="etf_tracker", description="国家队常买 ETF 成交量跟踪")
    p.add_argument("--config", help="配置文件路径")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("bootstrap", help="首次建库：源上能给的历史一次拉满")
    d = sub.add_parser("daily", help="每日增量（收盘后跑）")
    d.add_argument("--no-intraday", action="store_true", help="只更日线")
    b = sub.add_parser("backfill-em", help="用东财补更长日线历史（会被限流，只跑一次）")
    b.add_argument("--codes", nargs="*", help="只补这几个代码")
    bt = sub.add_parser("backfill-tdx", help="从通达信补分钟线历史（只补缺的，不动已有数据）")
    bt.add_argument("--codes", nargs="*", help="只补这几个代码")
    bt.add_argument("--since", help="只补这天之后的（YYYY-MM-DD），默认服务器给多少补多少")
    bs = sub.add_parser("backfill-shares", help="回补交易所 ETF 份额历史")
    bs.add_argument("--since", help="从哪天开始（YYYY-MM-DD），默认两年前")
    sub.add_parser("backfill-market", help="回补指数日线、两市成交额、两市融资余额（共振用）")
    rsp = sub.add_parser("resonance", help="五盏灯共振 + 市场情绪（--json 给别的程序用）")
    rsp.add_argument("--code", help="只看这一只，并打印每盏灯的判定依据")
    rsp.add_argument("--json", action="store_true")
    btp = sub.add_parser("backtest", help="买卖点策略回测（规则来自 Resonance 的 V1 量价记忆）")
    btp.add_argument("--code", help="只回测这一只")
    btp.add_argument("--since", default="2024-10-08", help="从哪天开始，默认 2024-10-08")
    btp.add_argument("--fill", choices=["open", "close"], default="open",
                     help="信号次日按开盘价还是收盘价成交，默认开盘")
    btp.add_argument("--json", action="store_true")
    sub.add_parser("status", help="看数据覆盖情况")

    im = sub.add_parser("im", help="集成IM隔夜策略：行情归档、信号检查、人工成交及验证")
    im.add_argument("action", choices=["status", "check", "entry", "exit", "archive", "migrate", "confirm-entry", "confirm-exit", "dismiss", "pause", "resume", "research"])
    im.add_argument("--price", type=float)
    im.add_argument("--quantity", type=int, default=1)
    im.add_argument("--from-dir")

    sv = sub.add_parser("serve", help="启动网页界面（Windows 上双击 bat 就是跑这个）")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    sv.add_argument("--autostart", action="store_true", help="启动后直接开始监控")

    w = sub.add_parser("watch", help="盘中实时监控 + 告警")
    w.add_argument("--interval", type=int, default=60, help="几秒一轮，默认 60")
    w.add_argument("--threshold", type=float, default=1.8, help="放量告警阈值，默认 1.8x")
    w.add_argument("--freq", type=int, default=5, help="基准用哪个分钟粒度，默认 5")
    w.add_argument("--once", action="store_true", help="只查一轮就退出")
    w.add_argument("--table", action="store_true", help="每轮打印全表，不只是摘要")
    w.add_argument("--no-notify", action="store_true", help="不弹 macOS 通知")

    r = sub.add_parser("report", help="放量/尾盘/同步性分析")
    r.add_argument("--days", type=int, default=60, help="日线回看天数")
    r.add_argument("--freq", type=int, default=5, help="分时分析用的分钟粒度")
    r.add_argument("--date", help="分时分析针对哪个交易日，默认库里最新的")

    a = p.parse_args(argv)
    cfg = cfg_mod.load(a.config)
    store = Store(cfg.db_path)

    # 退出码：0 全部成功；2 有抓取失败（daily_fetch.bat 靠它决定要不要弹通知）；
    # 1 程序本身出错
    rc = 0
    try:
        if a.cmd == "im":
            from .im import Engine
            engine = Engine(cfg)
            if a.action == "migrate":
                if not a.from_dir:
                    raise ValueError("迁移需要 --from-dir")
                result = engine.migrate(a.from_dir)
            elif a.action == "research":
                from .im_research import run
                result = run(engine)
            elif a.action == "status":
                result = engine.view()
            elif a.action in ("confirm-entry", "confirm-exit", "dismiss", "pause", "resume"):
                result = engine.confirm(a.action, a.price, a.quantity)
            else:
                result = engine.run(a.action)
                if a.action == "archive":
                    from .im_research import run
                    research = run(engine)
                    result["research_updated_at"] = research["created_at"]
                if result.get("error") or (a.action in ("entry", "check") and result.get("ratio") is None and "窗口" not in result.get("reason", "") and "暂停" not in result.get("reason", "")):
                    rc = 2
            print(json_output(result))
        elif a.cmd == "bootstrap":
            _log(f"建库 → {cfg.db_path}\n标的 {len(cfg.active)} 个，分钟粒度 {cfg.intraday_freqs}\n")
            rc = 2 if cmd_fetch(cfg, store, full=True, do_intraday=True) else 0
            _backup(cfg, store)
            _log("\n提示：分钟线源只保留最近一段窗口（1分钟约5个交易日，5分钟约21个），")
            _log("      要攒长历史必须每个交易日收盘后跑一次 daily。")
        elif a.cmd == "daily":
            rc = 2 if cmd_fetch(cfg, store, full=False, do_intraday=not a.no_intraday) else 0
            daily_shares(cfg, store)
            daily_resonance(cfg, store)
            _backup(cfg, store)
        elif a.cmd == "backfill-em":
            rc = 2 if cmd_backfill_em(cfg, store, a.codes) else 0
        elif a.cmd == "backfill-tdx":
            rc = 2 if cmd_backfill_tdx(cfg, store, a.codes, a.since) else 0
        elif a.cmd == "backfill-shares":
            since = a.since or (datetime.date.today() - datetime.timedelta(days=730)).isoformat()
            _log(f"回补份额：{since} 起\n")
            rc = 2 if cmd_fetch_shares(cfg, store, since) else 0
        elif a.cmd == "backfill-market":
            _log("回补指数日线、两市成交额、两市融资余额\n")
            rc = 2 if cmd_fetch_market(cfg, store, full=True) else 0
        elif a.cmd == "resonance":
            cmd_resonance(cfg, store, a.code, a.json)
        elif a.cmd == "backtest":
            cmd_backtest(cfg, store, a.code, a.since, a.fill, a.json)
        elif a.cmd == "status":
            cmd_status(cfg, store)
        elif a.cmd == "serve":
            from . import server

            store.close()  # 服务自己开一个支持多线程的连接
            server.run(cfg, host=a.host, port=a.port,
                       open_browser=not a.no_browser, autostart=a.autostart)
        elif a.cmd == "watch":
            from . import watch

            watch.run(cfg, store, interval=a.interval, threshold=a.threshold,
                      freq=a.freq, once=a.once, table=a.table,
                      notify=not a.no_notify)
        elif a.cmd == "report":
            from . import report

            report.run(cfg, store, days=a.days, freq=a.freq, date=a.date)
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        store.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())

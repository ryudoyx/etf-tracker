"""按实盘同期量比、首个触发时点、后续分钟成交代理做可复现对照；不挑最优参数。"""
from __future__ import annotations
import datetime as dt
import json
import math
from pathlib import Path
import pandas as pd
from .im import evaluate, now, contract_valid


def summarize(trades):
    profits = [t["pnl"] for t in trades]
    total = sum(profits)
    peak = equity = 0.0
    mdd = 0.0
    for p in profits:
        equity += p
        peak = max(peak, equity)
        mdd = min(mdd, equity-peak)
    best = max(profits, default=0)
    n = len(profits)
    win = sum(p > 0 for p in profits)/n if n else None
    if n:
        z = 1.96
        center = (win+z*z/(2*n))/(1+z*z/n)
        radius = z*math.sqrt(win*(1-win)/n+z*z/(4*n*n))/(1+z*z/n)
        interval = [round(center-radius, 4), round(center+radius, 4)]
    else:
        interval = None
    return dict(n=len(profits), win_rate=sum(p > 0 for p in profits)/len(profits) if profits else None,
                win_rate_wilson95=interval,
                net_yuan=round(total, 2), max_drawdown_yuan=round(mdd, 2),
                worst_intratrade_yuan=min((t.get("mae_yuan", 0) for t in trades), default=0),
                worst_yuan=round(min(profits, default=0), 2),
                without_best_yuan=round(total-best, 2) if profits else 0)


def simulate(frame, calendar, options, rule="baseline", delay=1, slippage=None, cache=None):
    if frame.empty:
        return []
    frame = frame.copy().sort_values("datetime")
    frame["datetime"] = pd.to_datetime(frame.datetime)
    days = sorted(set(frame.datetime.dt.date))
    start = dt.datetime.strptime(options["entry_start"], "%H:%M")
    end = dt.datetime.strptime(options["entry_end"], "%H:%M")
    scans = []
    while start < end:
        scans.append(start.strftime("%H:%M")); start += dt.timedelta(minutes=5)
    slippage = options["slippage_points_per_side"] if slippage is None else slippage
    trades = []
    cache = {} if cache is None else cache
    for day in days:
        if "contract" in frame.columns and not contract_valid(frame.iloc[0]["contract"], day, for_entry=True):
            continue
        future_days = [d for d in calendar if d > day]
        if not future_days:
            continue
        exit_day = future_days[0]
        exit_at = pd.Timestamp(str(exit_day)+" "+options["exit_time"])
        exit_row = frame[frame.datetime == exit_at]
        if len(exit_row) != 1:
            continue
        # 所有过滤条件按当时可见数据；切勿把全天量比用于14:25买入。
        for scan in scans:
            cutoff = (dt.datetime.combine(day, dt.time.fromisoformat(scan))-dt.timedelta(minutes=1)).strftime("%H:%M")
            key = (day, cutoff, options["baseline_days"], options["coverage"])
            if key not in cache:
                cache[key] = evaluate(frame[frame.datetime < pd.Timestamp(str(day)+" "+scan)], day, options, cutoff, calendar)
            result = cache[key]
            signal = (result.get("ratio") is not None and result["ratio"] > options["threshold"]) if rule != "unconditional" else result.get("ratio") is not None
            if rule == "up_day":
                signal = signal and result.get("intraday_return", -1) >= 0
            if rule == "down_day":
                signal = signal and result.get("intraday_return", 1) < 0
            if not signal:
                continue
            entry_at = pd.Timestamp(str(day)+" "+scan)+pd.Timedelta(minutes=delay)
            entry_row = frame[frame.datetime == entry_at]
            if len(entry_row) != 1:
                # 无成交代理则放弃该日，不能用更晚信号回填一个更有利的成交。
                break
            entry_price = float(entry_row.iloc[0].close)+slippage
            exit_price = float(exit_row.iloc[0].close)-slippage
            pnl = (exit_price-entry_price)*options["multiplier"]-options["round_trip_fee"]
            holding = frame[(frame.datetime >= entry_at) & (frame.datetime <= exit_at)]
            mae = min(0.0, (float(holding.close.min())-entry_price)*options["multiplier"]-options["round_trip_fee"])
            trades.append(dict(day=str(day), signal_at=scan, entry_at=str(entry_at), exit_at=str(exit_at),
                               entry_price=entry_price, exit_price=exit_price, ratio=result.get("ratio"),
                               pnl=round(pnl, 2), mae_yuan=round(mae, 2)))
            break
    return trades


def run(engine):
    calendar = engine.calendar()
    with engine.db() as conn:
        contracts = [r[0] for r in conn.execute("SELECT DISTINCT contract FROM im_minutes ORDER BY contract")]
    output = dict(created_at=str(now())[:19], options=engine.options, contracts=[],
                  conclusion="样本短、单合约且已被用于筛选阈值；没有干净样本外证据，不能据此认定可盈利。",
                  source_note="Wind旧文件按原时间戳保留，时间标签含义未独立核实；信号前一分钟截断，信号后1/2分钟收盘价作成交代理，非真实可成交价。",
                  methodology="与实盘同一evaluate函数；前5个日历交易日同期量、95%分钟覆盖、14:25起每5分钟首触发；次日09:35退出；不跨缺失交易日、不拼接合约；含130元/手估算费用和双边滑点。盈亏按1手列示，不是保证金收益率。回撤为平仓盈亏序列；另列分钟收盘价估算的持仓期最大浮亏，仍低估分钟内/跳空风险。所有对照已接触同一样本，不能称为样本外。")
    for contract in contracts:
        frame = engine.frame(contract)
        cache = {}
        item = dict(contract=contract, first=str(frame.datetime.min()), last=str(frame.datetime.max()),
                    days=int(frame.datetime.dt.date.nunique()), variants=[])
        for name, rule in [("原量比基线", "baseline"), ("不择量隔夜对照", "unconditional"),
                           ("放量且高于开盘（观察）", "up_day"), ("放量且低于开盘（观察）", "down_day")]:
            trades = simulate(frame, calendar, engine.options, rule, cache=cache)
            item["variants"].append(dict(name=name, **summarize(trades), trades=trades))
        for delay, slip in [(1, 0), (1, .2), (2, .2), (2, 1.0)]:
            trades = simulate(frame, calendar, engine.options, delay=delay, slippage=slip, cache=cache)
            item["variants"].append(dict(name=f"基线 延迟{delay}分钟/每边滑点{slip}点", **summarize(trades), trades=trades))
        for threshold in [1.0, 1.1, 1.3, 1.4]:
            trades = simulate(frame, calendar, {**engine.options, "threshold": threshold}, cache=cache)
            item["variants"].append(dict(name=f"量比阈值{threshold}（敏感性，未选优）", **summarize(trades), trades=trades))
        output["contracts"].append(item)
    target = engine.path.parent/"im_research.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)
    return output

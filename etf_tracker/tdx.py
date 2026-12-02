"""通达信行情服务器：补历史分钟线。

新浪的分钟线只保留最近一段（1 分钟约 5 个交易日），通达信的券商行情服务器给得多得多：
2026-09 实测 1 分钟线约 95 个交易日、5 分钟线约 2 年。所以漏抓的日子可以从这里补回来
（8 月那一个月就是这么补的）。

服务器是券商的非官方行情站，时好时坏（pytdx 自带的 100 多台里，2026-09 实测只有
几台能用），所以只拿来补数据，日常抓取仍然走新浪。

口径和新浪对齐：时间戳是 bar 收盘时刻，volume 单位股，amount 单位元。实测同一分钟
两家价格一致，全天合计差 0.6% 左右（分钟边界上的成交归属不同），对放量判断没影响。
"""

from __future__ import annotations

from contextlib import contextmanager

from .sources import Bar

# 2026-09-11 实测能用的排前面，连不上再去 pytdx 自带清单里挨个试
PREFERRED_HOSTS = [("59.36.5.11", 7709), ("117.34.114.15", 7709), ("117.34.114.14", 7709)]
MAX_HOST_TRIES = 40

CATEGORY = {1: 8, 5: 0, 15: 1, 30: 2, 60: 3}  # 分钟粒度 → pytdx 的 K 线类别
PAGE = 800  # 单次请求最多 800 根


def _market(code: str) -> tuple[int, str]:
    """sh510300 → (1, '510300')；通达信里 1 = 上海，0 = 深圳。"""
    return (1 if code.startswith("sh") else 0), code[2:]


@contextmanager
def connect(timeout: float = 3):
    """连一台能用的服务器。有的只接连接不给数据，所以连上后先拿一根 K 线探一下。"""
    from pytdx.config.hosts import hq_hosts
    from pytdx.hq import TdxHq_API

    candidates = PREFERRED_HOSTS + [(ip, port) for _, ip, port in hq_hosts]
    api = TdxHq_API(raise_exception=False)
    for ip, port in candidates[:MAX_HOST_TRIES]:
        try:
            if api.connect(ip, port, time_out=timeout):
                if api.get_security_bars(0, 1, "510300", 0, 1):
                    api.host = f"{ip}:{port}"
                    break
                api.disconnect()
        except Exception:  # 连接被拒、超时、半截响应都算这台不能用
            continue
    else:
        raise ConnectionError(f"试了 {MAX_HOST_TRIES} 台通达信行情服务器都不能用")
    try:
        yield api
    finally:
        api.disconnect()


def fetch_bars(api, code: str, freq: int, since: str | None = None,
               before: str | None = None) -> list[Bar]:
    """往回翻页取分钟线，直到早于 since（YYYY-MM-DD）或服务器没有更早的数据。

    before：只要这一天之前的 bar（比如盘中补数据时排除今天还没走完的）。
    """
    market, sym = _market(code)
    cat = CATEGORY[freq]
    raw: list[dict] = []
    start = 0
    while True:
        chunk = api.get_security_bars(cat, market, sym, start, PAGE)
        if not chunk:
            break
        raw = chunk + raw
        start += len(chunk)
        if len(chunk) < PAGE or (since and chunk[0]["datetime"][:10] < since):
            break

    bars = []
    for r in raw:
        dt = r["datetime"] + ":00"  # "2026-09-10 09:31" → 和新浪一样带秒
        day = dt[:10]
        if (since and day < since) or (before and day >= before):
            continue
        # 收盘集合竞价 14:57–15:00 中间没有成交，通达信照样给 14:58/14:59 两根空 bar，
        # 新浪不给。留着不影响成交额，但会让两边的 bar 数对不上，干脆去掉。
        if not r["vol"] and dt[11:16] in ("14:58", "14:59"):
            continue
        bars.append(Bar(
            code=code, dt=dt, open=float(r["open"]), high=float(r["high"]),
            low=float(r["low"]), close=float(r["close"]),
            volume=float(r["vol"]), amount=float(r["amount"]),
        ))
    return bars


def unit_check(store, code: str, freq: int, bars: list[Bar]) -> tuple[bool, str]:
    """跟库里已有的（新浪）同一根 bar 比成交额和成交量，防单位错位把库污染。

    单根 bar 会因为分钟边界归属不同有出入，所以比中位数；重叠太少就不比。
    """
    have = {
        r[0]: (r[1], r[2])
        for r in store.conn.execute(
            "SELECT dt, volume, amount FROM etf_intraday "
            "WHERE code=? AND freq=? AND src='sina' AND volume > 0 AND amount > 0",
            (code, freq),
        )
    }
    pairs = [(b.volume / have[b.dt][0], b.amount / have[b.dt][1])
             for b in bars if b.dt in have and b.volume and b.amount]
    if len(pairs) < 50:
        return True, f"重叠 {len(pairs)} 根，太少，跳过自检"
    vol = sorted(p[0] for p in pairs)[len(pairs) // 2]
    amt = sorted(p[1] for p in pairs)[len(pairs) // 2]
    ok = 0.9 <= vol <= 1.1 and 0.9 <= amt <= 1.1
    return ok, f"重叠 {len(pairs)} 根，成交量中位比 {vol:.3f}，成交额中位比 {amt:.3f}"

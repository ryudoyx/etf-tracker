"""行情数据源。

主源是新浪 quotes.sina.cn 的 KLineData 接口：不封 IP，日线和各粒度分钟线
都能取，分钟线还带成交额。东财 push2his 的 kline 端点对密集请求会按端点封 IP
（恢复要数小时），所以只在 bootstrap 补历史时用，且必须带退避。

单位统一：volume 一律"股"，amount 一律"元"。
"""

from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

import requests

SINA_KLINE = (
    "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
    "?symbol={symbol}&scale={scale}&ma=no&datalen={datalen}"
)

# 新浪单次最多给 1023 根
SINA_MAX_BARS = 1023

# 各粒度实测能回溯多久（交易日），仅用于提示，不参与逻辑
LOOKBACK_HINT = {1: 5, 5: 21, 15: 65, 30: 130, 60: 255, 240: 1023}


class FetchError(RuntimeError):
    pass


@dataclass
class Bar:
    code: str
    dt: str  # 日线 "YYYY-MM-DD"，分钟线 "YYYY-MM-DD HH:MM:SS"（bar 收盘时刻）
    open: float
    high: float
    low: float
    close: float
    volume: float  # 股
    amount: float | None  # 元；日线接口不给，为 None


def _session() -> requests.Session:
    s = requests.Session()
    # 东财/新浪都是国内站点，走 Clash 代理会被重置连接
    s.trust_env = False
    s.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
            ),
            "Referer": "https://finance.sina.com.cn/",
        }
    )
    return s


_SESSION = _session()


def _parse_sina(text: str) -> list[dict]:
    text = text.strip()
    if not text or text in ("null", "[]"):
        return []
    # 新浪偶尔回 JSONP 包裹或用不带引号的 key
    m = re.search(r"[\[\(](.*)[\]\)]", text, re.S)
    if m is None:
        raise FetchError(f"无法解析新浪返回: {text[:120]}")
    body = "[" + m.group(1) + "]"
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        body = re.sub(r"([{,])\s*(\w+)\s*:", r'\1"\2":', body)
        return json.loads(body)


def fetch_sina(
    code: str,
    scale: int,
    datalen: int = SINA_MAX_BARS,
    *,
    max_retries: int = 4,
    timeout: int = 15,
    sleep_between: float = 0.6,
) -> list[Bar]:
    """取一个标的的 K 线。scale 单位分钟，240 = 日线。"""
    datalen = min(datalen, SINA_MAX_BARS)
    url = SINA_KLINE.format(symbol=code, scale=scale, datalen=datalen)

    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = _SESSION.get(url, timeout=timeout)
            resp.raise_for_status()
            rows = _parse_sina(resp.text)
            break
        except Exception as exc:  # 网络抖动/限流都在这
            last_err = exc
            time.sleep(sleep_between * (2**attempt))
    else:
        raise FetchError(f"{code} scale={scale} 抓取失败: {last_err}")

    bars: list[Bar] = []
    for r in rows:
        day = r.get("day")
        if not day:
            continue
        amount = r.get("amount")
        bars.append(
            Bar(
                code=code,
                dt=day,
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r["volume"]),
                amount=float(amount) if amount not in (None, "", "0") else None,
            )
        )
    time.sleep(sleep_between)
    return bars


def fetch_daily(code: str, **kw) -> list[Bar]:
    return fetch_sina(code, 240, **kw)


def fetch_intraday(code: str, freq: int, **kw) -> list[Bar]:
    if freq not in (1, 5, 15, 30, 60):
        raise ValueError(f"不支持的分钟粒度: {freq}")
    return fetch_sina(code, freq, **kw)


def daily_amount_from_60min(code: str, **kw) -> dict[str, float]:
    """日线接口不给成交额，用 60 分钟线聚合出来（覆盖最近约 1 年）。"""
    bars = fetch_sina(code, 60, **kw)
    # 接口可能从一日中途截断，不能把该半日成交额永久写成全天。
    if bars and bars[0].dt[11:16] != "10:30":
        first_day = bars[0].dt[:10]
        bars = [b for b in bars if b.dt[:10] != first_day]
    out: dict[str, float] = {}
    for b in bars:
        if b.amount is None:
            continue
        day = b.dt[:10]
        out[day] = out.get(day, 0.0) + b.amount
    return out


# ---------------------------------------------------------------------------
# 东财备用源：只在 bootstrap 补长历史时用（能给到成交额和换手率，且历史更全）
# ---------------------------------------------------------------------------

@contextmanager
def _no_proxy():
    """akshare 内部自建 session，会读环境里的 Clash 代理然后连接被重置。
    只能在进程环境层面临时摘掉。

    光删 HTTP(S)_PROXY 不够：环境变量里没代理时，requests 在 Windows 上会退回去
    读注册表里的系统代理（Clash 开着"系统代理"就中招），macOS 上同理会读系统设置。
    所以再临时设 NO_PROXY=*，让它对所有地址都直连。"""
    import os

    keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy",
            "NO_PROXY", "no_proxy")
    saved = {k: os.environ.pop(k, None) for k in keys}
    os.environ["NO_PROXY"] = "*"
    try:
        yield
    finally:
        os.environ.pop("NO_PROXY", None)
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def fetch_daily_eastmoney(code: str, start: str = "19900101", end: str = "20500101"):
    """用 akshare 走东财补日线历史。会被限流，调用要克制。

    返回 (bars, extra)，extra 是 {date: {"turnover_rate": float}}。
    """
    import akshare as ak

    symbol = code[2:] if code[:2] in ("sh", "sz") else code
    with _no_proxy():
        df = ak.fund_etf_hist_em(
            symbol=symbol, period="daily", start_date=start, end_date=end, adjust=""
        )
    bars, extra = [], {}
    for _, r in df.iterrows():
        day = str(r["日期"])[:10]
        bars.append(
            Bar(
                code=code,
                dt=day,
                open=float(r["开盘"]),
                high=float(r["最高"]),
                low=float(r["最低"]),
                close=float(r["收盘"]),
                # 东财成交量单位是"手"，×100 转成股，与新浪对齐
                volume=float(r["成交量"]) * 100,
                amount=float(r["成交额"]),
            )
        )
        extra[day] = {"turnover_rate": float(r["换手率"])}
    return bars, extra


def trading_day_of(dt_str: str) -> str:
    return dt_str[:10]


def now_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

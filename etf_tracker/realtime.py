"""盘中实时快照 + 日内成交额进度基准。

盘中判断放量不能拿"当前累计成交额"跟"全天均额"比 —— 10 点钟只跑完全天两成的量，
那样算出来永远是缩量。必须跟**历史同一时点的累计成交额**比，所以要先从库里
的分钟数据算出每只标的的日内累计曲线（profile），再按交易分钟插值取基准。
"""

from __future__ import annotations

import requests

SNAPSHOT_URL = "https://hq.sinajs.cn/list={codes}"
TENCENT_URL = "https://qt.gtimg.cn/q={codes}"

# 外盘占比到这个程度才算"一边倒"。各家行情商对外盘/内盘的估算差好几个百分点，
# 50% 附近的数没有意义，见 fetch_direction。
DIR_STRONG = 0.60

# 上下午各 120 分钟
MORNING_OPEN, MORNING_CLOSE = 9 * 60 + 30, 11 * 60 + 30
NOON_OPEN, NOON_CLOSE = 13 * 60, 15 * 60
FULL_TRADING_MINUTES = 240


def _session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # 国内站点，走 Clash 会被重置
    s.headers.update(
        {
            "Referer": "https://finance.sina.com.cn/",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        }
    )
    return s


_SESSION = _session()


def trading_minute(hhmmss: str) -> int:
    """把时钟时间折成"第几个交易分钟"(0-240)。

    午休直接压到 120，这样插值不会在 11:30-13:00 之间凭空长出成交量。
    """
    h, m = int(hhmmss[0:2]), int(hhmmss[3:5])
    t = h * 60 + m
    if t <= MORNING_OPEN:
        return 0
    if t <= MORNING_CLOSE:
        return t - MORNING_OPEN
    if t < NOON_OPEN:
        return 120
    if t <= NOON_CLOSE:
        return 120 + (t - NOON_OPEN)
    return FULL_TRADING_MINUTES


def is_trading_now(hhmmss: str) -> bool:
    h, m = int(hhmmss[0:2]), int(hhmmss[3:5])
    t = h * 60 + m
    return MORNING_OPEN <= t <= MORNING_CLOSE or NOON_OPEN <= t <= NOON_CLOSE


def first_bar_time(freq: int) -> str:
    """当天第一根 bar 的时间戳（bar 收盘时刻），如 5 分钟线是 09:35:00。"""
    m = MORNING_OPEN + freq
    return f"{m // 60:02d}:{m % 60:02d}:00"


def day_complete(n_bars, first, last, freq: int):
    """一个交易日的分钟数据算不算完整。标量和 pandas Series 都能传。

    两种截断都得剔掉：
    - 窗口头一天：源只返回"最近 N 根"，第一天常从盘中截断，缺开盘段；
    - 盘中抓取留下的半天：盘中点过"抓最新数据"、之后又一直没补上，缺收盘段。
    光数 bar 数不够 —— 缺了收盘前那一两根照样能过 95%（库里 8/6 就是这样），
    而开盘和收盘恰恰是成交最集中的几根。所以还要求第一根和收盘那根都在。
    1 分钟线完整日实际是 238 根，不是 240，所以 bar 数仍按 95% 放宽。
    """
    return (
        (n_bars >= FULL_TRADING_MINUTES // freq * 0.95)
        & (first <= first_bar_time(freq))
        & (last >= "15:00:00")
    )


class Snapshot(dict):
    """一只标的的实时快照。字段：name open high low price prev_close volume amount date time

    指数也能拿（sh000300 这种代码），格式一样。
    """


def fetch_snapshots(codes: list[str], timeout: int = 10) -> dict[str, Snapshot]:
    """一次请求拿全部标的的实时行情。amount 是当日累计成交额（元）。"""
    r = _SESSION.get(SNAPSHOT_URL.format(codes=",".join(codes)), timeout=timeout)
    r.encoding = "gbk"
    out: dict[str, Snapshot] = {}
    for line in r.text.strip().split("\n"):
        if '="' not in line:
            continue
        head, _, body = line.partition('="')
        f = body.rstrip('";').split(",")
        if len(f) < 32:
            continue
        code = head.split("_")[-1].strip()
        try:
            out[code] = Snapshot(
                name=f[0],
                open=float(f[1]),
                prev_close=float(f[2]),
                price=float(f[3]),
                high=float(f[4]),
                low=float(f[5]),
                volume=float(f[8]),
                amount=float(f[9]),
                date=f[30],
                time=f[31],
            )
        except (ValueError, IndexError):
            continue
    return out


class Profiles(dict):
    """{code: [(交易分钟, 累计成交额中位数), ...]}，另带 .dates = 参与基准的交易日。"""

    def __init__(self, *args, dates: list[str] | None = None, **kw):
        super().__init__(*args, **kw)
        self.dates: list[str] = list(dates or [])
        self.sample_days: dict[str, int] = {}


def fetch_direction(codes: list[str], timeout: int = 5, trade_date: str | None = None) -> dict[str, dict]:
    """腾讯行情里的外盘/内盘（手）。外盘 = 按卖价成交 = 主动买，内盘 = 主动卖。

    新浪快照没有这两个字段，所以单独拉一次，一个请求拿全部标的。
    外盘/内盘是各家行情商按 3 秒快照估算的，口径不统一：2026-09-11 同一时刻，
    510300 腾讯 49%、通达信 55%，科创50 腾讯 51%、通达信 59%（深市 159919 两家一致）。
    所以只看一边倒的极端值（DIR_STRONG），别拿 50% 当买卖分界。
    返回 {sh510300: {buy, sell, buy_ratio}}；拉不到的标的不在里面。
    """
    r = _SESSION.get(TENCENT_URL.format(codes=",".join(codes)), timeout=timeout)
    r.encoding = "gbk"
    out: dict[str, dict] = {}
    for line in r.text.split(";"):
        if '="' not in line:
            continue
        head, _, body = line.partition('="')
        f = body.rstrip('"').split("~")
        if len(f) < 9:
            continue
        if trade_date and (len(f) <= 30 or f[30][:8] != trade_date.replace("-", "")):
            continue
        code = head.strip().split("_")[-1]  # v_sh510300 → sh510300
        try:
            buy, sell = float(f[7]), float(f[8])
        except ValueError:
            continue
        if buy + sell > 0:
            out[code] = {"buy": buy, "sell": sell, "buy_ratio": buy / (buy + sell)}
    return out


def direction_note(buy_ratio: float | None, chg: float) -> str:
    """告警文字里的方向说明，比如"，外盘 63%·主动买为主（逆势）"。"""
    if buy_ratio is None:
        return ""
    note = f"，外盘 {buy_ratio:.0%}"
    if buy_ratio >= DIR_STRONG:
        note += "·主动买为主" + ("（逆势）" if chg < 0 else "")
    elif buy_ratio <= 1 - DIR_STRONG:
        note += "·主动卖为主"
    return note


def build_profiles(
    store,
    codes: list[str],
    freq: int = 5,
    exclude_date: str | None = None,
    days: int | None = 60,
) -> Profiles:
    """算每只标的的日内累计成交额曲线。

    返回 {code: [(交易分钟, 累计成交额中位数), ...]}，按交易分钟升序。
    用中位数而不是均值 —— 历史里只要有一天巨量，均值就会被拉高，基准失真。

    只取最近 days 个完整交易日：库会一直攒下去，全量取中位数的话，一年后的基准
    就是去年的成交量水平，跟不上份额和市场热度的漂移。days=None 表示不限。
    """
    since = None
    if days:
        # 多取一些日期，给不完整日和 exclude_date 留余量，免得全表读进 pandas
        recent = store.conn.execute(
            "SELECT DISTINCT date FROM etf_intraday WHERE freq=? ORDER BY date DESC LIMIT ?",
            (freq, days + 15),
        ).fetchall()
        since = recent[-1][0] if recent else None

    df = store.intraday_df(freq, codes=codes, since=since)
    if df.empty or df["amount"].isna().all():
        return Profiles()

    t = df["dt"].str[11:19]
    g = t.groupby([df["code"], df["date"]], observed=True)
    df = df[day_complete(g.transform("size"), g.transform("min"), g.transform("max"), freq)]
    if exclude_date:
        df = df[df["date"] != exclude_date]
    if days:
        df = df[df["date"].isin(sorted(df["date"].unique())[-days:])]
    if df.empty:
        return Profiles()

    df = df.sort_values(["code", "date", "dt"]).copy()
    df["tmin"] = df["dt"].str[11:19].map(trading_minute)
    df["cum"] = df.groupby(["code", "date"], observed=True)["amount"].cumsum()

    profiles = Profiles(dates=sorted(df["date"].unique()))
    for code, sub in df.groupby("code", observed=True):
        profiles.sample_days[code] = int(sub["date"].nunique())
        med = sub.groupby("tmin", observed=True)["cum"].median().sort_index()
        if profiles.sample_days[code] >= 3:
            profiles[code] = list(zip(med.index.tolist(), med.tolist()))
    return profiles


def expected_amount(profile: list[tuple[int, float]], tmin: int) -> float | None:
    """按交易分钟在日内曲线上插值，取该时点的历史累计成交额基准。"""
    if not profile:
        return None
    if tmin <= profile[0][0]:
        # 开盘第一根 bar 之内，按比例摊
        t0, v0 = profile[0]
        return v0 * (tmin / t0) if t0 else v0
    prev_t, prev_v = profile[0]
    for t, v in profile:
        if t >= tmin:
            if t == prev_t:
                return v
            w = (tmin - prev_t) / (t - prev_t)
            return prev_v + (v - prev_v) * w
        prev_t, prev_v = t, v
    return profile[-1][1]

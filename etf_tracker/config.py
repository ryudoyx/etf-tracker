from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Etf:
    code: str
    name: str
    group: str
    enabled: bool = True


@dataclass
class Config:
    etfs: list[Etf]
    intraday_freqs: list[int]
    daily_fill_amount: bool
    request: dict
    db_path: Path
    baseline_days: int = 60  # 盘中基准取最近多少个完整交易日
    backup_keep: int = 7     # data/backup 里保留几份每日备份，0 = 不备份
    share_alert_min: float = 20e8  # 份额异动告警：某组当天估算申赎不少于这么多元
    share_alert_mult: float = 4    # 且超过常态（近 60 日 |日申赎| 中位数）的这么多倍
    indexes: dict = field(default_factory=dict)  # 组 → 跟踪指数（新浪代码）
    im_strategy: dict = field(default_factory=dict)

    @property
    def backup_dir(self) -> Path:
        return self.db_path.parent / "backup"

    def index_of(self, code: str) -> str | None:
        """这只 ETF 跟踪的指数（sh000300 这种），按组查 config 的 indexes。"""
        return self.indexes.get(self.group_of(code))

    @property
    def active(self) -> list[Etf]:
        return [e for e in self.etfs if e.enabled]

    def name_of(self, code: str) -> str:
        for e in self.etfs:
            if e.code == code:
                return e.name
        return code

    def group_of(self, code: str) -> str:
        for e in self.etfs:
            if e.code == code:
                return e.group
        return "?"

    @property
    def req_kw(self) -> dict:
        r = self.request
        return {
            "max_retries": r.get("max_retries", 4),
            "timeout": r.get("timeout", 15),
            "sleep_between": r.get("sleep_between", 0.6),
        }


def load(path: str | Path | None = None) -> Config:
    p = Path(path) if path else ROOT / "config.yaml"
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    db = Path(raw.get("db_path", "data/etf.sqlite"))
    if not db.is_absolute():
        db = ROOT / db
    share_alert = raw.get("share_alert") or {}
    return Config(
        etfs=[Etf(**e) for e in raw["etfs"]],
        intraday_freqs=list(raw.get("intraday_freqs", [1, 5])),
        daily_fill_amount=bool(raw.get("daily_fill_amount", True)),
        request=raw.get("request", {}),
        db_path=db,
        baseline_days=int(raw.get("baseline_days", 60)),
        backup_keep=int(raw.get("backup_keep", 7)),
        share_alert_min=float(share_alert.get("min_yi", 20)) * 1e8,
        share_alert_mult=float(share_alert.get("mult", 4)),
        indexes=dict(raw.get("indexes") or {}),
        im_strategy=dict(raw.get("im_strategy") or {}),
    )

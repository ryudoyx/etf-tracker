"""终端排版小工具。中文是全角，占 2 列，用 f-string 的 :<20 会错位。"""

from __future__ import annotations

import unicodedata


def width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in str(s))


def pad(s, w: int, align: str = "<") -> str:
    s = str(s)
    fill = " " * max(0, w - width(s))
    return s + fill if align == "<" else fill + s

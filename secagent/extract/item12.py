"""10-K Item 12 (Security Ownership...): find it and tell whether it points to the proxy."""

from __future__ import annotations

import re
from dataclasses import dataclass

from secagent.extract.html_text import CELL_SEP

MAX_SECTION_CHARS = 30_000

_ITEM12_RE = re.compile(r"item\s*12\s*[.:\-–—]?\s*(\|\s*)?security\s+ownership", re.I)
_ITEM13_RE = re.compile(r"item\s*13\s*[.:\-–—]?\s*(\|\s*)?certain\s+relationships", re.I)
_BY_REFERENCE_RE = re.compile(
    r"incorporated\s+(herein\s+)?by\s+reference|"
    r"will\s+be\s+(set\s+forth|included|contained)\b.{0,200}?proxy|"
    r"(set\s+forth|included|contained)\s+in\b.{0,200}?proxy|"
    r"refer\s+to\s+.{0,120}?(proxy|item\s*10\b)",
    re.I | re.S,
)


@dataclass
class Item12:
    text: str
    incorporated_by_reference: bool
    has_table: bool


def _has_real_table(text: str) -> bool:
    rows = [ln for ln in text.splitlines() if CELL_SEP in ln]
    return text.count("%") >= 3 and len(rows) >= 5


def find_item12(text: str) -> Item12 | None:
    """Item 12 body from 10-K text (html_to_text output).

    Each candidate runs to the next Item 12 or Item 13 heading. Candidates that end at an
    Item 13 heading are preferred (a mid-sentence mention is not a section); among those
    the longest wins, which skips the table of contents.
    """
    starts = [m.start() for m in _ITEM12_RE.finditer(text)]
    best: tuple[bool, int, str] | None = None
    for i, start in enumerate(starts):
        next12 = starts[i + 1] if i + 1 < len(starts) else len(text)
        end13 = _ITEM13_RE.search(text, start + 10)
        ends_at_13 = end13 is not None and end13.start() <= next12
        end = end13.start() if ends_at_13 else next12
        body = text[start:end]
        key = (ends_at_13, len(body), body)
        if best is None or key[:2] > best[:2]:
            best = key
    if best is None:
        return None
    best = best[2][:MAX_SECTION_CHARS]
    has_table = _has_real_table(best)
    by_ref = bool(_BY_REFERENCE_RE.search(best[:3000])) and not has_table
    return Item12(text=best, incorporated_by_reference=by_ref, has_table=has_table)

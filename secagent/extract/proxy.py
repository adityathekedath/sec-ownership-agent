"""DEF 14A beneficial ownership table: find the section in code; the prompt, schema and checks
shared by every LLM provider (the calls themselves live in secagent/llm/)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from secagent.extract.html_text import CELL_SEP

WINDOW_CHARS = 30_000
SCORE_CHARS = 8_000
MIN_SCORE = 15
HEADING_SKIP_CHARS = 1_500

_HEADING_RE = re.compile(
    r"security\s+ownership\s+of\s+certain\s+beneficial\s+owners|"
    r"security\s+ownership\s+of\s+(management|directors|principal|executive\s+officers|officers)|"
    r"ownership\s+of\s+(our\s+|the\s+)?company\s+(common\s+)?stock|"
    r"common\s+stock\s+ownership\s+(by|of)\s+(directors|management|executive|certain|principal)|"
    r"information\s+(on|concerning|regarding)\s+(share|stock|security)\s+ownership|"
    r"(persons|holders|owners)\s+(owning|of)\s+more\s+than\s+(five|5)\s*(percent|%)|"
    r"stock\s+ownership\s+of\s+(certain\s+beneficial\s+owners|directors|management|principal|executive)|"
    r"beneficial\s+ownership\s+of\s+(our\s+)?(common\s+stock|securities|shares)|"
    r"principal\s+(stockholders|shareholders)|"
    r"stock\s+ownership\s+information|"
    r"ownership\s+of\s+(our\s+)?common\s+stock|"
    r"director\s+and\s+executive\s+officer\s+stock\s+ownership|"
    # Short headings seen on real proxies; only when they stand alone on a line.
    r"^[ \t]*(securit(y|ies)\s+ownership|ownership\s+of\s+(our\s+)?(equity\s+)?securities|stock\s+ownership|"
    r"(certain\s+)?beneficial\s+owners)[ \t]*$",
    re.I | re.M,
)
_TOC_LINE_RE = re.compile(r"\|\s*\d{1,3}\s*(\||$)")
# The rest of a table-of-contents heading line: 'Stock Ownership Information 32'
_TOC_REST_RE = re.compile(r"^[\s.·…]*\d{1,3}\s*$")
# A table-of-contents line: '27 | Lead Director Letter', 'Pay Ratio 65', 'A-1 | APPENDIX A'
_TOC_ENTRY_RE = re.compile(r"^\s*([A-Z]-)?\d{1,3}\s*\|\s*\S|^.{3,100}\s\d{1,3}\s*$")


def _is_toc(text: str, start: int, end: int) -> bool:
    """A heading match that is a table-of-contents entry, not the section itself."""
    line_end = text.find("\n", end)
    rest = text[end : line_end if line_end != -1 else len(text)]
    if _TOC_LINE_RE.search(rest) or _TOC_REST_RE.match(rest):
        return True
    following = [ln for ln in text[end : end + 800].splitlines()[1:] if ln.strip()][:6]
    return sum(1 for ln in following if _TOC_ENTRY_RE.match(ln)) >= 3
_END_RE = re.compile(
    r"^\s*(equity\s+compensation\s+plan\s+information|certain\s+relationships|"
    r"related\s+(person|party)\s+transactions|transactions\s+with\s+related\s+persons|"
    r"executive\s+compensation|compensation\s+discussion\s+and\s+analysis|"
    r"delinquent\s+section\s+16|section\s+16\(a\)|proposal\s+(no\.?\s*)?\d+|item\s+\d+\s*[-:.–—]|"
    r"audit\s+committee\s+report|director\s+compensation|other\s+matters)\b",
    re.I | re.M,
)
_SIGNAL_RE = re.compile(r"beneficial|shares|%", re.I)


@dataclass
class Section:
    text: str
    score: int
    start: int


def _score(window: str) -> int:
    rows = [ln for ln in window.splitlines() if CELL_SEP in ln]
    pct_rows = sum(
        1 for ln in rows if "%" in ln or any(c.strip() == "*" for c in ln.split(CELL_SEP))
    )
    return 5 * pct_rows + len(rows) + min(len(_SIGNAL_RE.findall(window)), 40)


MAX_EXTRA_SECTIONS = 2  # e.g. Caterpillar: 5% holders and insiders under separate headings


def _section_end(text: str, start: int) -> int:
    window = text[start : start + WINDOW_CHARS]
    for end in _END_RE.finditer(window, HEADING_SKIP_CHARS):
        line_end = window.find("\n", end.start(1))
        line = window[end.start(1) : line_end if line_end != -1 else len(window)]
        if CELL_SEP not in line:  # 'Executive compensation | Security ownership' is a page header
            return start + end.start()
    return start + len(window)


def find_ownership_section(text: str) -> Section | None:
    """Best-scoring ownership section in proxy text (html_to_text output), or None.

    Some proxies put the 5% holders and the directors/officers under separate headings, so
    other non-overlapping sections that also score at least MIN_SCORE are appended (in
    document order), keeping the total within WINDOW_CHARS."""
    found: list[Section] = []
    for m in _HEADING_RE.finditer(text):
        if _is_toc(text, m.start(), m.end()):
            continue  # table-of-contents entry: 'Security Ownership | 75'
        score = _score(text[m.start() : m.start() + SCORE_CHARS])
        if score >= MIN_SCORE:
            found.append(Section(text="", score=score, start=m.start()))
    if not found:
        return None
    chosen: list[tuple[int, int]] = []
    best = max(found, key=lambda sec: sec.score)
    for sec in [best] + sorted(found, key=lambda sec: -sec.score):
        if len(chosen) > MAX_EXTRA_SECTIONS:
            break
        end = _section_end(text, sec.start)
        if any(sec.start < e and s < end for s, e in chosen):
            continue  # overlaps a section already taken
        if chosen and sum(e - s for s, e in chosen) + (end - sec.start) > WINDOW_CHARS:
            continue
        chosen.append((sec.start, end))
    chosen.sort()
    best.text = "\n\n".join(text[s:e] for s, e in chosen)
    best.start = chosen[0][0]
    return best


# ---------------------------------------------------------------- LLM extraction

ROLES = ["holder_5pct", "director", "officer", "director_and_officer", "all_directors_officers_group"]

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "as_of_date": {
            "type": ["string", "null"],
            "description": "Date the table is as of, YYYY-MM-DD, or null if not stated",
        },
        "shares_outstanding": {
            "type": ["number", "null"],
            "description": "Shares outstanding used for the percentages, as printed, or null",
        },
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "owner_name": {"type": "string"},
                    "owner_type": {"type": "string", "enum": ["person", "institution", "group"]},
                    "role": {"type": "string", "enum": ROLES},
                    "share_class": {"type": ["string", "null"]},
                    "shares": {"type": ["number", "null"]},
                    "percent": {"type": ["number", "null"]},
                    "under_1pct": {"type": "boolean"},
                    "footnote": {"type": ["string", "null"]},
                },
                "required": [
                    "owner_name", "owner_type", "role", "share_class",
                    "shares", "percent", "under_1pct", "footnote",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["as_of_date", "shares_outstanding", "rows"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You extract the beneficial ownership table from a US proxy statement \
(the "Security Ownership of Certain Beneficial Owners and Management" section).

Rules:
- Copy names and numbers exactly as printed. Never compute, sum, round or guess a value.
- One row per owner per share class. If the table has columns for several classes, emit one \
row for each class the owner has a value in, with share_class set to that class.
- Use the "Total" / "Aggregate" beneficial ownership column for shares; ignore the component \
columns (options, RSUs, etc.) unless they are the only share count.
- shares: the number as printed, without commas. percent: the number without '%'.
- If the percent cell is '*' or says less than 1%, set percent to null and under_1pct to true.
- role: holder_5pct for 5%+ holders listed as such; director, officer or director_and_officer \
for named individuals (use the table's own labels or footnotes; a named executive who also \
sits on the board is director_and_officer); all_directors_officers_group for the \
"all directors and executive officers as a group" row; if the table has no such row but the \
text states the group's total holding in a sentence, emit one group row from that sentence.
- owner_type: person for individuals, institution for firms and funds, group for the \
all-directors-and-officers group row.
- footnote: a one-sentence summary of the footnote attached to that row, or null.
- Skip header rows, blank rows and subtotals other than the group row.
- as_of_date: the record date the table is stated as of. shares_outstanding: the share count \
the percentages are based on, if the text states it."""


# ---------------------------------------------------------------- checks


@dataclass
class CheckResult:
    confidence: float
    problems: list[str] = field(default_factory=list)


def check_result(result: dict[str, Any]) -> CheckResult:
    """Confidence 0..1 and the problems found (brief section 6, step 3)."""
    rows = result.get("rows") or []
    if not rows:
        return CheckResult(0.0, ["no rows"])
    confidence = 1.0
    problems: list[str] = []
    bad = [
        r for r in rows
        if (r.get("percent") is not None and not 0 <= r["percent"] <= 100)
        or (r.get("shares") is not None and r["shares"] < 0)
    ]
    if bad:
        confidence -= 0.5
        problems.append(f"{len(bad)} rows with percent outside 0-100 or negative shares")
    if not any(r.get("role") == "all_directors_officers_group" for r in rows):
        confidence -= 0.1
        problems.append("no all-directors-and-officers group row")
    outstanding = result.get("shares_outstanding")
    if outstanding:
        checked = [r for r in rows if r.get("percent") is not None and r["percent"] >= 1 and r.get("shares")]
        off = [
            r for r in checked
            if abs(r["shares"] / outstanding * 100 - r["percent"]) > max(0.6, 0.2 * r["percent"])
        ]
        if checked and len(off) / len(checked) > 0.3:
            confidence -= 0.3
            problems.append(f"{len(off)}/{len(checked)} rows disagree with shares outstanding")
    return CheckResult(round(max(confidence, 0.0), 2), problems)

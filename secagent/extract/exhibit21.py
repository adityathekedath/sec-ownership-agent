"""Exhibit 21 (subsidiaries of the registrant): plain code, no LLM."""

from __future__ import annotations

import re
from typing import TypedDict

from bs4 import BeautifulSoup

from secagent.extract.html_text import CELL_SEP, html_to_text, looks_like_html, parse_number
from secagent.names import normalize_name


class Subsidiary(TypedDict):
    name: str
    jurisdiction: str | None
    percent_owned: float | None


_HEADER_NAME_RE = re.compile(
    r"^(name|names|subsidiar(y|ies)|company|company name|entity|entity name|legal name|"
    r"percent|percentage|registrant|corporate name)\b",
    re.I,
)
_HEADER_JURIS_RE = re.compile(
    r"(jurisdiction|incorporat|organi[sz]|state or|country|domicile|place of|laws of|"
    r"percent|ownership|owned|doing business)",
    re.I,
)
_LEGAL_SUFFIX = (
    r"(inc|incorporated|corp|corporation|co|company|llc|l\.l\.c|ltd|limited|plc|gmbh|ag|se|"
    r"s\.?a|s\.?a\.?s|s\.?a\.?u|s\.?a\.? de c\.?v|s\.?r\.?l|s\.?p\.?a|b\.?v|n\.?v|l\.?p|llp|"
    r"pty|pte|k\.?k|kk|ab|as|a/s|oy|sdn\.? bhd|bhd|trust|partnership|lp|ulc|kg|"
    r"gmbh & co\.? kg|s\.? de r\.?l\.?(?: de c\.?v)?|ltda|unlimited company|holdings)\.?"
)
_BARE_NAME_RE = re.compile(rf"^[A-Z0-9][^|]{{1,100}}\b{_LEGAL_SUFFIX}\)?$", re.I)
_PAREN_JURIS_RE = re.compile(r"^(?P<name>.+?)\s*\((?P<juris>[A-Za-z][^()]{1,60})\)$")
_A_JURIS_RE = re.compile(
    r"^(?P<name>.+?),?\s+an?\s+(?P<juris>[A-Z][A-Za-z .]{1,40}?)\s+"
    r"(corporation|limited liability company|limited partnership|general partnership|"
    r"partnership|statutory trust|business trust|trust|company|limited company|"
    r"public limited company|unlimited company)\b",
)
_LEADER_RE = re.compile(r"^(?P<name>.+?)\s*(?:\.{3,}|_{3,}|\t+| {3,})\s*(?P<juris>[^.\t].*?)$")
_FOOTNOTE_TAIL_RE = re.compile(r"(\s*(\(\s*[0-9a-z]{1,2}\s*\)|\*+|†+|\[\d+\]),?)+$", re.I)
_BULLET_RE = re.compile(r"^(\s*[•·▪●\-–—*>]+\s*|\s*\d{1,3}[.)]\s+)")
_NOT_A_NAME_RE = re.compile(
    r"^(exhibit|ex-21|page|the following|pursuant|subsidiaries of|list of|as of|"
    r"significant subsidiar|document|omitted|note|\(\d+\)\s)", re.I
)


def clean_name(text: str) -> str:
    """Strip footnote marks, bullets and stray punctuation around a subsidiary name."""
    t = _BULLET_RE.sub("", text.strip())
    t = _FOOTNOTE_TAIL_RE.sub("", t)
    t = re.sub(r"^\*+", "", t)
    return t.strip(" ,;:").strip()


def _clean_juris(text: str) -> str | None:
    t = _FOOTNOTE_TAIL_RE.sub("", text.strip()).strip(" ,;:")
    return t or None


def _is_percent_cell(cell: str) -> float | None:
    if not re.fullmatch(r"[\d.,\s%()*<>~]+", cell):
        return None
    value = parse_number(cell.replace("<", "").replace(">", "").replace("~", ""))
    if value is not None and 0 <= value <= 100:
        return value
    return None


def _is_header(cells: list[str]) -> bool:
    if _HEADER_NAME_RE.match(cells[0]) and not _BARE_NAME_RE.match(cells[0]):
        return True
    return any(_HEADER_JURIS_RE.search(c) for c in cells[1:]) and not any(
        _is_percent_cell(c) is not None for c in cells[1:]
    )


def parse_table_row(line: str) -> Subsidiary | None:
    cells = [c.strip() for c in line.split(CELL_SEP) if c.strip()]
    if len(cells) < 2 or _is_header(cells):
        return None
    name = clean_name(cells[0])
    if not name or _is_percent_cell(name) is not None or _NOT_A_NAME_RE.match(name):
        return None
    jurisdiction: str | None = None
    percent: float | None = None
    for cell in cells[1:]:
        pct = _is_percent_cell(cell)
        if pct is not None:
            if percent is None:
                percent = pct
        elif jurisdiction is None and len(cell) <= 80:
            jurisdiction = _clean_juris(cell)
    if jurisdiction is None and percent is None:
        return None
    return {"name": name, "jurisdiction": jurisdiction, "percent_owned": percent}


def parse_text_line(line: str) -> Subsidiary | None:
    raw = _BULLET_RE.sub("", line.rstrip())
    if not raw.strip() or len(raw) > 200 or _NOT_A_NAME_RE.match(raw.strip()):
        return None
    m = _LEADER_RE.match(raw.strip("\n"))
    if m and not _is_percent_cell(m.group("juris")):
        name = clean_name(m.group("name"))
        if name and len(m.group("juris")) <= 60:
            return {"name": name, "jurisdiction": _clean_juris(m.group("juris")), "percent_owned": None}
    stripped = _FOOTNOTE_TAIL_RE.sub("", raw.strip())
    m = _A_JURIS_RE.match(stripped)
    if m:
        return {"name": clean_name(m.group("name")), "jurisdiction": m.group("juris").strip(), "percent_owned": None}
    m = _PAREN_JURIS_RE.match(stripped)
    if m and not re.fullmatch(r"[\d\s,a-z]{1,3}", m.group("juris")):
        return {"name": clean_name(m.group("name")), "jurisdiction": _clean_juris(m.group("juris")), "percent_owned": None}
    name = clean_name(stripped)
    if _BARE_NAME_RE.match(name) and len(name.split()) <= 12:
        return {"name": name, "jurisdiction": None, "percent_owned": None}
    return None


def _single_cell_rows(soup: BeautifulSoup) -> list[str]:
    """Table rows with exactly one non-empty cell (e.g. a name whose jurisdiction is blank)."""
    out = []
    for tr in soup.find_all("tr"):
        if tr.find("table"):
            continue
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        cells = [c for c in cells if c]
        if len(cells) == 1:
            out.append(cells[0])
    return out


def _source_lines(raw: str) -> tuple[list[str], list[str], list[str]]:
    """(table lines, one-cell table rows, text lines). Plain text and <pre> keep their spacing
    for column layouts."""
    if not looks_like_html(raw):
        return [], [], raw.splitlines()
    soup = BeautifulSoup(raw, "lxml")
    pre_lines = [ln for pre in soup.find_all("pre") for ln in pre.get_text().splitlines()]
    singles = _single_cell_rows(soup)
    text = html_to_text(raw).splitlines()
    table = [ln for ln in text if CELL_SEP in ln]
    other = [ln for ln in text if CELL_SEP not in ln]
    return table, singles, pre_lines + other


def _dedupe(rows: list[Subsidiary], parent_name: str | None) -> list[Subsidiary]:
    parent_key = normalize_name(parent_name) if parent_name else None
    seen: set[tuple[str, str]] = set()
    out: list[Subsidiary] = []
    for r in rows:
        key = normalize_name(r["name"])
        if not key or key == parent_key:
            continue
        k = (key, (r["jurisdiction"] or "").lower())
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def parse_exhibit21(raw: str, parent_name: str | None = None) -> list[Subsidiary]:
    """Subsidiaries listed in an Exhibit 21 document (HTML or text)."""
    table_lines, single_cells, text_lines = _source_lines(raw)
    from_tables = [r for r in map(parse_table_row, table_lines) if r]
    if len(from_tables) >= 3:
        # A one-cell row inside the table counts only if it is a bare company name.
        named = [r for r in map(parse_text_line, single_cells) if r and r["jurisdiction"] is None]
        return _dedupe(from_tables + named, parent_name)
    from_text = [r for r in map(parse_text_line, text_lines) if r]
    return _dedupe(from_tables + from_text, parent_name)

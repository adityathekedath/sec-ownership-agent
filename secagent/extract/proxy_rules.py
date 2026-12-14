"""Free, rule-based reader for the proxy beneficial ownership table (no LLM).

Input: the section text from find_ownership_section (tables already turned into
'cell | cell' lines by html_to_text). Output: a dict shaped like OUTPUT_SCHEMA, so the same
validation, checks and saving code is used as for an LLM.

How it works, line by line:
- Lines that are not data rows (headings, prose, table headers, page headers) collect in a
  'buffer'. When the next data row arrives, the buffer decides:
    * whether this table is an ownership table (its headers mention beneficial ownership,
      percent, owned ...) or something else (equity plan, 401(k), non-GAAP tables);
    * the role context ('5% Shareholders', 'NEOs', 'Non-Employee Director' ...);
    * the header row used to pick the shares column.
- In each data row, footnote marks in their own cells are removed, then:
    shares = the 'total / aggregate beneficial' column if the header lines up with the row,
             else the 'shares owned / common stock' column if it lines up,
             else the number just before the percent cell,
             else the first number.
  A dash means 0 shares. '*' means under 1%.
- Names are cleaned of footnote marks and trailing addresses.
- Exxon-style tables without a group row: the group total is read from the sentence
  '... directors and executive officers (24 people) together owned 1,315,797 shares ...'.

Roles: when the table does not say who is a director and who is an officer, the row gets the
role 'director_or_officer' rather than a guess.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from secagent.extract.html_text import CELL_SEP
from secagent.names import looks_like_institution

WARN_NO_GROUP = "no all-directors-and-officers group row was read; the table may be split or unusual"
WARN_FEW_INSIDERS = "only {n} director/officer rows were read; part of the table may be missing"
MIN_INSIDER_ROWS = 5  # boards alone have 8+ members
_INSIDER_ROLES = frozenset({"director", "officer", "director_and_officer", "director_or_officer"})
WARN_MULTI_CLASS = "table has several share classes; rows were not split by class"

_SUPERSCRIPTS = str.maketrans("", "", "¹²³⁴⁵⁶⁷⁸⁹⁰")
_DASHES = {"—", "–", "-", "--", "n/a", "N/A", "None", "none", "—(1)"}
_MARKER_CELL_RE = re.compile(r"^(\(\s*\d{1,2}\s*\))+$|^\(\s*[a-z]\s*\)$")
_SMALL_INT_RE = re.compile(r"^[1-9]\d?(,[1-9]\d?)*$")
_TRAILING_MARKS_RE = re.compile(r"(\s*\(\s*\d{1,2}\s*\))+$|\s+\d{1,2}(,\s?\d{1,2})*$")
_NUMBER_RE = re.compile(r"^\$?\d{1,3}(,\d{3})+(\.\d+)?$|^\$?\d+(\.\d+)?$")
_PERCENT_RE = re.compile(r"^(\d+(\.\d+)?)\s*%$")
_UNDER_1_RE = re.compile(r"^\*+$|^less than 1\s*%$|^<\s*1\s*%$|^\*\s*%$", re.I)

_OWNERSHIP_KW_RE = re.compile(r"benefic|percent|% of|\bowned\b|ownership|outstanding shares", re.I)
_JUNK_NAME_RE = re.compile(
    r"^outstanding\b|proxy statement|table of contents|notice of|annual meeting|compensation plan|plan category|"
    r"^total\b|^subtotal|\bpage\b|^name\b|^\W*$",
    re.I,
)
_GROUP_RE = re.compile(
    r"as a group|^all (current )?(directors|executive|officers)|^group\b|\(\d+\s+(persons|people|individuals)\)",
    re.I,
)
# A role column cell: 'Director', 'Chief Financial Officer', 'Chair and CEO'
_ROLE_DIRECTOR_RE = re.compile(r"\bdirector\b|\bchair(man|woman|person)?\b|\bnominee\b", re.I)
_ROLE_OFFICER_RE = re.compile(
    r"officer|\bchief\b|\bpresident\b|\b(ceo|cfo|coo|cto|clo|gc)\b|counsel|treasurer|secretary|"
    r"controller|executive vice|\bevp\b|\bsvp\b",
    re.I,
)
# The tail of a name split over lines: 'Malvern, PA 19355 | 136,061,098 | 8.57%'
_ADDRESS_TAIL_RE = re.compile(r"^([A-Z][A-Za-z .'-]+,\s*[A-Z]{2}\s+\d{5}|\d{1,6}\s+[A-Z]|c/o\b|P\.?O\.? Box)")

_FIVE_LABEL_RE = re.compile(
    r"5\s?%|five percent|principal (stock|share)(holders|owners)|major (stock|share)holders|"
    r"^\W*(certain )?beneficial owners\W*$|beneficial owners of more than",
    re.I,
)
_BOTH_LABEL_RE = re.compile(
    r"(director|board).*(officer|neo|executive|management)|(officer|neos?\b|executive|management).*director",
    re.I,
)
_OFFICER_LABEL_RE = re.compile(r"\bneos?\b|named executive|executive officer", re.I)
_DIRECTOR_LABEL_RE = re.compile(r"director", re.I)

_STRONG_COL_RE = re.compile(r"total.*benefic|benefic.*total|aggregate|amount and nature|^\W*total\b", re.I)
_WEAK_COL_RE = re.compile(r"shares|common stock|\bowned\b|benefic", re.I)
_NOT_SHARES_COL_RE = re.compile(
    r"unit|option|acquirable|exercis|percent|right|issuable|additional|shared voting|address|%", re.I
)
_ADDRESS_RE = re.compile(r"\s+(\d{1,6}\s+[A-Z0-9]|c/o\b|P\.?\s?O\.? Box)")

_DATE_RE = re.compile(
    r"as\s+of\s+(?:the close of business on\s+)?"
    r"((?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},\s+\d{4}|\d{1,2}/\d{1,2}/\d{4})",
    re.I,
)
_OUTSTANDING_RE = re.compile(
    r"(\d{1,3}(?:,\d{3}){2,})\s+(?:shares|Shares)\b[^.;]{0,80}?\boutstanding", re.I
)
_GROUP_SENTENCE_RE = re.compile(
    r"directors and (?:executive )?officers[^.]{0,120}?\b(?:together|collectively|as a group)?\s*"
    r"(?:beneficially\s+)?own(?:ed)?\s+(?:a total of\s+)?(\d{1,3}(?:,\d{3})+)\s+shares"
    r"(?:[^.]{0,200}?(\d+(?:\.\d+)?)\s*(?:%|percent))?",
    re.I,
)
_FOOTNOTE_LINE_RE = re.compile(r"^\((\d{1,2})\)\s*(?:\|\s*)?(.*)$")
_CLASS_RE = re.compile(r"\b[Cc]lass\s+([A-Z])\b")


# ---------------------------------------------------------------- cells


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.split(CELL_SEP)]


def _clean_value(cell: str) -> str:
    cell = cell.translate(_SUPERSCRIPTS).replace(" ", " ").strip()
    stripped = _TRAILING_MARKS_RE.sub("", cell).strip()
    # '151,434,588 1' -> '151,434,588' (footnote digit), but keep a bare '5'
    return stripped if stripped and stripped != cell and _NUMBER_RE.match(stripped) else cell


def _is_number(cell: str) -> bool:
    return bool(_NUMBER_RE.match(_clean_value(cell)))


def _is_dash(cell: str) -> bool:
    return _clean_value(cell) in _DASHES


def _number(cell: str) -> float:
    value = float(_clean_value(cell).replace("$", "").replace(",", ""))
    return int(value) if value.is_integer() else value


def _drop_marker_cells(cells: list[str]) -> list[str]:
    """Remove footnote marks sitting in their own cells: '(3)', or '6' right after a number."""
    kept: list[str] = []
    for cell in cells:
        clean = cell.translate(_SUPERSCRIPTS).strip()
        if not clean or _MARKER_CELL_RE.match(clean):
            continue
        if kept and _SMALL_INT_RE.match(clean) and _is_number(kept[-1]):
            continue
        kept.append(cell)
    return kept


def _percent(cell: str) -> tuple[bool, float | None, bool]:
    """(is a percent cell, value, under 1%)."""
    clean = _clean_value(cell)
    if _UNDER_1_RE.match(clean):
        return True, None, True
    m = _PERCENT_RE.match(clean)
    if m:
        value = float(m.group(1))
        return True, value, False
    return False, None, False


def clean_name(cell: str) -> str:
    name = cell.translate(_SUPERSCRIPTS).replace(" ", " ")
    marker = re.search(r"\(\s*\d{1,2}\s*\)", name)
    if marker:
        name = name[: marker.start()]
    address = _ADDRESS_RE.search(name)
    if address and address.start() > 2:
        name = name[: address.start()]
    name = re.sub(r"\s+\d{1,2}(,\s?\d{1,2})*\s*$", "", name)  # trailing footnote digits
    name = re.sub(r"\s+", " ", name).strip(" ,;:*")
    return name


_PAGE_LINE_RE = re.compile(r"proxy statement|notice of .{0,40}annual meeting|table of contents", re.I)


def _is_data_row(cells: list[str]) -> bool:
    if len(cells) < 2 or _PAGE_LINE_RE.search(" ".join(cells)):
        return False
    name = clean_name(cells[0])
    if len(re.findall(r"[A-Za-z]", name)) < 2 or name[0] in "(*•" or name[0].isdigit():
        return False
    if _JUNK_NAME_RE.search(name) or len(name) > 140:
        return False
    return any(_is_number(c) or _is_dash(c) or _percent(c)[0] for c in cells[1:])


# ---------------------------------------------------------------- header / context


def _role_context(buffer: list[str], previous: str | None) -> str | None:
    """Role label from the lines before a table block ('5% Shareholders', 'NEOs:' ...)."""
    context = previous
    for line in buffer:
        if CELL_SEP in line:
            candidates = [_cells(line)[0]]  # 'Named Executive Officer | Shares Owned'
            allow_five = False
        else:
            candidates = [line]
            allow_five = True
        for text in candidates:
            text = text.strip()
            # labels are short headings ('5% Shareholders', 'NEOs:'), not wrapped sentences
            if not text or len(text) > 80 or text.endswith(".") or not (text[0].isupper() or text[0].isdigit()):
                continue
            if allow_five and _FIVE_LABEL_RE.search(text):
                context = "holder_5pct"
            elif _BOTH_LABEL_RE.search(text):
                context = "director_or_officer"
            elif _OFFICER_LABEL_RE.search(text):
                context = "officer"
            elif _DIRECTOR_LABEL_RE.search(text):
                context = "director"
    return context


def _header_row(buffer: list[str]) -> list[str] | None:
    for line in reversed(buffer):
        if CELL_SEP in line and not _FOOTNOTE_LINE_RE.match(line):
            return _drop_marker_cells(_cells(line))
    return None


def _shares_column(header: list[str] | None, width: int) -> int | None:
    if not header or len(header) != width:
        return None
    for pattern in (_STRONG_COL_RE,):
        for i, h in enumerate(header[1:], start=1):
            if pattern.search(h) and not re.search(r"percent|%", h, re.I):
                if re.search(r"total", h, re.I) and not re.search(r"benefic", h, re.I):
                    # plain 'Total' loses to 'Total beneficial ownership' when both exist
                    if any(re.search(r"total.*benefic|benefic.*total", x, re.I) for x in header):
                        continue
                return i
    for i, h in enumerate(header[1:], start=1):
        if _WEAK_COL_RE.search(h) and not _NOT_SHARES_COL_RE.search(h):
            return i
    return None


# ---------------------------------------------------------------- rows


def _role_cell(cells: list[str]) -> str | None:
    """Role from a role column ('Director', 'EVP and CFO'), if the table has one."""
    for cell in cells[1:]:
        text = cell.strip()
        if not re.search(r"[A-Za-z]{3}", text) or len(text) > 60:
            continue
        director, officer = _ROLE_DIRECTOR_RE.search(text), _ROLE_OFFICER_RE.search(text)
        if director and officer:
            return "director_and_officer"
        if director:
            return "director"
        if officer:
            return "officer"
    return None


def _row(cells: list[str], header: list[str] | None, context: str | None) -> dict[str, Any] | None:
    name_cell, values = cells[0], _drop_marker_cells(cells[1:])
    row_cells = [name_cell] + values
    pct_index = next((i for i, c in enumerate(row_cells) if i > 0 and _percent(c)[0]), None)
    percent, under = None, False
    if pct_index is not None:
        _, percent, under = _percent(row_cells[pct_index])
    elif len(row_cells) > 2 and _is_number(row_cells[-1]) and "." in _clean_value(row_cells[-1]):
        value = _number(row_cells[-1])
        if 0 <= value <= 100:  # '9.86' under a 'Percent owned (%)' header
            pct_index, percent = len(row_cells) - 1, float(value)

    def value_at(i: int) -> float | None:
        cell = row_cells[i]
        if _is_number(cell):
            return _number(cell)
        return 0 if _is_dash(cell) else None

    shares = None
    col = _shares_column(header, len(row_cells))
    if col is not None and col != pct_index:
        shares = value_at(col)
    if shares is None and pct_index is not None:
        for i in range(pct_index - 1, 0, -1):
            if _is_number(row_cells[i]) or _is_dash(row_cells[i]):
                shares = value_at(i)
                break
    if shares is None:
        for i in range(1, len(row_cells)):
            if i != pct_index and (_is_number(row_cells[i]) or _is_dash(row_cells[i])):
                shares = value_at(i)
                break
    if shares is None and percent is None and not under:
        return None

    name = clean_name(name_cell)
    markers = re.findall(r"\(\s*(\d{1,2})\s*\)", " ".join(cells))
    if _GROUP_RE.search(name):
        role, owner_type = "all_directors_officers_group", "group"
    else:
        initials = re.match(r"^([A-Z]\.\s?){1,3}[A-Z][a-z]", name)  # 'N.A. Chapman' is not a bank
        institution = looks_like_institution(name) and not initials
        owner_type = "institution" if institution else "person"
        role_cell = None if institution else _role_cell(cells)
        below_five = under or (percent is not None and percent < 5)
        if institution or (context == "holder_5pct" and not below_five):
            # a person under 1% (or below 5%) is not a 5% holder, whatever the label above says
            role = "holder_5pct"
        elif role_cell:
            role = role_cell
        elif context in ("director", "officer", "director_or_officer"):
            role = context
        elif percent is not None and percent >= 5:
            role = "holder_5pct"
        else:
            role = "director_or_officer"
    return {
        "owner_name": name,
        "owner_type": owner_type,
        "role": role,
        "share_class": None,
        "shares": shares,
        "percent": None if under else percent,
        "under_1pct": under,
        "footnote": None,
        "_markers": markers,
    }


def _footnotes(lines: list[str]) -> dict[str, str]:
    notes: dict[str, str] = {}
    for i, line in enumerate(lines):
        m = _FOOTNOTE_LINE_RE.match(line.strip())
        if not m:
            continue
        text = m.group(2).strip()
        if not text and i + 1 < len(lines) and not _FOOTNOTE_LINE_RE.match(lines[i + 1].strip()):
            text = lines[i + 1].strip()
        if text and m.group(1) not in notes:
            notes[m.group(1)] = text
    return notes


def _as_of(text: str) -> str | None:
    m = _DATE_RE.search(text)
    if not m:
        return None
    for fmt in ("%B %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(re.sub(r"\s+", " ", m.group(1)), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _shares_outstanding(text: str) -> float | None:
    m = _OUTSTANDING_RE.search(text)
    return float(m.group(1).replace(",", "")) if m else None


def _looks_like_header(line: str) -> bool:
    """A table header line has words, not numbers ('Total | 314,770 | 58,534' is not one)."""
    return sum(1 for c in _cells(line) if _is_number(c) or _percent(c)[0]) <= 1


def _page_footers(lines: list[str]) -> set[str]:
    """Lines like 'Linde plc | 81' that repeat with different page numbers."""
    seen: dict[str, set[str]] = {}
    for ln in lines:
        cells = _cells(ln) if CELL_SEP in ln else []
        if len(cells) == 2 and re.fullmatch(r"\d{1,3}", cells[1].strip()):
            seen.setdefault(cells[0].strip().lower(), set()).add(ln)
        elif len(cells) == 2 and re.fullmatch(r"\d{1,3}", cells[0].strip()):
            seen.setdefault(cells[1].strip().lower(), set()).add(ln)
    return {ln for group in seen.values() if len(group) >= 2 for ln in group}


def parse_ownership_table(section_text: str) -> dict[str, Any]:
    """Read every ownership row in the section. Returns an OUTPUT_SCHEMA-shaped dict plus
    'warnings' (list of strings) for things the pipeline should flag for review."""
    lines = [ln for ln in section_text.splitlines() if ln.strip()]
    footers = _page_footers(lines)
    lines = [ln for ln in lines if ln not in footers]
    rows: list[dict[str, Any]] = []
    buffer: list[str] = []
    in_ownership_table = False
    context: str | None = None
    header: list[str] | None = None
    classes: set[str] = set()
    block = 0
    block_lines: dict[int, list[str]] = {0: []}

    for line in lines:
        cells = _cells(line) if CELL_SEP in line else [line]
        address_tail = bool(_ADDRESS_TAIL_RE.match(cells[0]))
        if len(cells) > 1 and (address_tail or re.match(r"^(\(\d+ (persons|people|individuals)\)|[a-z])", cells[0])):
            # name split over lines: 'All Directors and' / 'as a group' / '(24 persons) | 43,221,904',
            # or 'The Vanguard Group' / '100 Vanguard Blvd.' / 'Malvern, PA 19355 | 136,061,098'
            limit = 60 if address_tail else 40
            fragments: list[str] = []
            while (buffer and CELL_SEP not in buffer[-1] and len(buffer[-1]) <= limit
                   and (address_tail or not buffer[-1].endswith("."))  # 'Blvd.', 'Inc.' end in '.'
                   and not re.search(r"\(\d{1,2}\)\s*$", buffer[-1])):  # 'Outstanding (1)': a header
                fragments.insert(0, buffer.pop().strip())
                if len(fragments) == 4:
                    break
            if fragments:
                cells[0] = " ".join(fragments + [cells[0]])
        if not _is_data_row(cells):
            buffer.append(line)
            block_lines.setdefault(block, []).append(line)  # footnotes follow their table
            continue
        if buffer:
            starts_table = any(
                CELL_SEP in b and not _FOOTNOTE_LINE_RE.match(b) and _looks_like_header(b) for b in buffer
            )
            if starts_table:
                block += 1
                recent = [b for b in buffer if not _FOOTNOTE_LINE_RE.match(b) and not b.startswith("*")][-8:]
                in_ownership_table = bool(_OWNERSHIP_KW_RE.search(" ".join(recent)))
                header = _header_row(buffer)
                context = _role_context(recent, None)
                classes |= set(_CLASS_RE.findall(" ".join(recent)))
            else:
                context = _role_context(buffer, context)
            buffer = []
        if not in_ownership_table:
            continue
        row = _row(cells, header, context)
        if row is not None:
            row["_block"] = block
            rows.append(row)

    notes = {b: _footnotes(ls) for b, ls in block_lines.items()}
    seen: set[tuple[str, str, Any]] = set()
    result_rows: list[dict[str, Any]] = []
    for row in rows:
        key = (row["owner_name"].lower(), row["role"], row["shares"])
        if key in seen:
            continue
        seen.add(key)
        block_notes = notes.get(row.pop("_block"), {})
        texts = [block_notes[m] for m in row.pop("_markers") if m in block_notes]
        row["footnote"] = " ".join(texts)[:300] or None
        result_rows.append(row)

    if not any(r["role"] == "all_directors_officers_group" for r in result_rows):
        m = _GROUP_SENTENCE_RE.search(section_text)
        if m:
            result_rows.append({
                "owner_name": "All directors and executive officers as a group",
                "owner_type": "group",
                "role": "all_directors_officers_group",
                "share_class": None,
                "shares": int(m.group(1).replace(",", "")),
                "percent": float(m.group(2)) if m.group(2) else None,
                "under_1pct": False,
                "footnote": m.group(0)[:300],
            })

    warnings = [WARN_MULTI_CLASS] if len(classes) > 1 else []
    insiders = [r for r in result_rows if r["role"] in _INSIDER_ROLES]
    if not any(r["role"] == "all_directors_officers_group" for r in result_rows):
        warnings.append(WARN_NO_GROUP)
    if len(insiders) < MIN_INSIDER_ROWS:
        warnings.append(WARN_FEW_INSIDERS.format(n=len(insiders)))
    return {
        "as_of_date": _as_of(section_text[:6000]),
        "shares_outstanding": _shares_outstanding(section_text),
        "rows": result_rows,
        "warnings": warnings,
    }

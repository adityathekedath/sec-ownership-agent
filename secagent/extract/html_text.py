"""Turn filing HTML into plain text: each table row becomes one 'cell | cell' line."""

from __future__ import annotations

import re
import warnings

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)  # inline XBRL documents

CELL_SEP = " | "
_BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
    "table", "tr", "center", "section", "article", "blockquote", "pre", "hr", "title",
}
_HIDDEN_RE = re.compile(r"display\s*:\s*none", re.I)
_WS_RE = re.compile(r"[ \t\r\f\v    ​]+")


def looks_like_html(raw: str) -> bool:
    head = raw[:5000].lower()
    return "<html" in head or "<table" in head or "<div" in head or "<p" in head or "<body" in head


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _glue_cells(cells: list[str]) -> list[str]:
    """Join split cells: a lone '%' or ')' onto the cell before, a lone '$' or '(' onto the next."""
    out: list[str] = []
    carry = ""
    for c in cells:
        if c in ("$", "("):
            carry += c
            continue
        c = carry + c
        carry = ""
        if out and c in ("%", ")", "%)", ")%"):
            out[-1] += c
        else:
            out.append(c)
    if carry:
        out.append(carry)
    return out


def _row_line(tr: Tag) -> str:
    cells = []
    for cell in tr.find_all(["td", "th"], recursive=False):
        text = _norm_ws(cell.get_text(" "))
        if text:
            cells.append(text)
    return CELL_SEP.join(_glue_cells(cells))


def _table_lines(table: Tag) -> list[str]:
    rows = table.find_all("tr")
    # find_all("tr") also returns rows of nested tables; keep rows whose nearest table is this one.
    lines = []
    for tr in rows:
        if tr.find_parent("table") is not table:
            continue
        line = _row_line(tr)
        if line:
            lines.append(line)
    return lines


def html_to_text(raw: str) -> str:
    """HTML -> text with one line per table row. Plain-text input passes through."""
    if not looks_like_html(raw):
        return "\n".join(_norm_ws(line) for line in raw.splitlines()).strip()
    soup = BeautifulSoup(raw, "lxml")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    for tag in soup.find_all(style=_HIDDEN_RE):
        tag.decompose()
    # Reverse document order handles nested tables first, so outer ones see them as text.
    for table in reversed(soup.find_all("table")):
        lines = _table_lines(table)
        table.replace_with(NavigableString("\n" + "\n".join(lines) + "\n"))
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    text = soup.get_text()
    lines = (_norm_ws(line) for line in text.split("\n"))
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


_NUM_RE = re.compile(r"^\(?-?\$?\s*\(?([0-9][0-9,]*(?:\.[0-9]+)?|\.[0-9]+)\)?\s*%?\)?$")


def parse_number(text: str | None) -> float | None:
    """'1,234' -> 1234.0, '8.1%' -> 8.1, '(5)' -> -5.0. Footnote marks like '(1)' after a number
    and '*' are stripped. Returns None if it is not a number."""
    if text is None:
        return None
    t = _norm_ws(str(text)).replace("—", "").replace("–", "")
    t = re.sub(r"(\S)\s*\(\d{1,2}\)$", r"\1", t)  # trailing footnote '(1)'
    t = t.rstrip("*").strip()
    if not t:
        return None
    negative = t.startswith("(") and t.endswith(")") or t.startswith("-")
    m = _NUM_RE.match(t.replace(" ", ""))
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    return -value if negative else value

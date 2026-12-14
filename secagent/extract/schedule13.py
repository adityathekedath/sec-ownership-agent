"""Schedule 13D / 13G: structured XML (Dec 2024 on) and old text/HTML cover pages."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from lxml import etree

from secagent.extract.html_text import html_to_text, parse_number


@dataclass
class ReportingPerson:
    name: str
    shares: float | None
    percent: float | None
    type: str | None = None  # IN = individual; IA, HC, CO, PN, OO ... = entities
    citizenship: str | None = None
    cik: int | None = None


@dataclass
class Schedule13:
    issuer_cik: int | None = None
    issuer_name: str | None = None
    share_class: str | None = None
    event_date: date | None = None
    persons: list[ReportingPerson] = field(default_factory=list)


# ---------------------------------------------------------------- dates

_DATE_FORMATS = ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y", "%b. %d, %Y")


def parse_any_date(text: str | None) -> date | None:
    t = re.sub(r"\s+", " ", (text or "").strip()).strip(" .")
    t = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", t)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- XML

_NAME_TAGS = {"reportingpersonname", "nameofreportingperson"}
_SHARES_TAG_RE = re.compile(r"aggregate.*(amount|number|shares)")
_PERCENT_TAGS = {"classpercent", "percentofclass"}


def _local(el: etree._Element) -> str:
    return etree.QName(el).localname.lower() if isinstance(el.tag, str) else ""


def _text(el: etree._Element | None) -> str | None:
    if el is None or el.text is None:
        return None
    return el.text.strip() or None


def _find_first(root: etree._Element, names: set[str]) -> etree._Element | None:
    for el in root.iter():
        if _local(el) in names:
            return el
    return None


def _shares_in(block: etree._Element) -> float | None:
    for el in block.iter():
        if _SHARES_TAG_RE.search(_local(el)):
            value = parse_number(_text(el))
            if value is not None:
                return value
    return None


def _person_block(name_el: etree._Element) -> etree._Element:
    """Climb from the name's parent until the block holds a share count, without taking in a
    second person."""
    block = name_el.getparent()
    while block is not None:
        names = [e for e in block.iter() if _local(e) in _NAME_TAGS]
        if len(names) > 1:
            break
        if _shares_in(block) is not None:
            return block
        block = block.getparent()
    return name_el.getparent()


def parse_schedule13_xml(xml: bytes | str) -> Schedule13:
    """Parse a 13D/13G primary_doc.xml. Tags are matched by local name, any namespace."""
    if isinstance(xml, str):
        xml = xml.encode("utf-8")
    root = etree.fromstring(xml, parser=etree.XMLParser(recover=True, huge_tree=True))
    out = Schedule13()
    cik = _text(_find_first(root, {"issuercik"}))
    out.issuer_cik = int(cik) if cik and cik.isdigit() else None
    out.issuer_name = _text(_find_first(root, {"issuername"}))
    out.share_class = _text(_find_first(root, {"securitiesclasstitle"}))
    out.event_date = parse_any_date(
        _text(_find_first(root, {"eventdaterequiresfilingthisstatement", "dateofevent"}))
    )
    for name_el in [e for e in root.iter() if _local(e) in _NAME_TAGS]:
        name = _text(name_el)
        if not name or any("signature" in _local(a) for a in name_el.iterancestors()):
            continue
        block = _person_block(name_el)
        if _shares_in(block) is None and _find_first(block, _PERCENT_TAGS) is None:
            continue
        pct_el = _find_first(block, _PERCENT_TAGS)
        type_el = _find_first(block, {"typeofreportingperson"})
        cik_el = _find_first(block, {"reportingpersoncik"})
        person_cik = _text(cik_el)
        out.persons.append(
            ReportingPerson(
                name=name,
                shares=_shares_in(block),
                percent=parse_number(_text(pct_el)),
                type=(_text(type_el) or "").split()[0].upper() if _text(type_el) else None,
                citizenship=_text(_find_first(block, {"citizenshipororganization"})),
                cik=int(person_cik) if person_cik and person_cik.isdigit() else None,
            )
        )
    return out


# ---------------------------------------------------------------- old text / HTML

_PERSON_LABEL_RE = re.compile(
    r"names?\s+of\s+reporting\s+persons?|item\s*1\s*:\s*reporting\s+person\s*[-\u2013:]", re.I
)
_IRS_LABEL_RE = re.compile(
    r"^(\(?\d{1,2}[.)]?\s*)?((s\.?s\.?|i\.?r\.?s\.?)\s+(or\s+)?)*(i\.?r\.?s\.?\s+)?identification\s+no[s.]*"
    r"(\s+of\s+(the\s+)?above\s+persons?)?(\s*\(entities\s+only\))?[.:]?\s*",
    re.I,
)
_AGG_LABEL_RE = re.compile(
    r"aggregated?\s+amount\s+beneficially\s+owned(\s+by\s+each\s+(reporting\s+)?person)?[.:]?|"
    r"(?<![\w(])item\s*9\s*:",
    re.I,
)
_PCT_LABEL_RE = re.compile(
    r"percent\s+of\s+class\s+represented\s+by\s+amount\s+in\s+row\s*\(?\s*(9|11)\s*\)?[.:]?|"
    r"(?<![\w(])item\s*11\s*:",
    re.I,
)
_TYPE_LABEL_RE = re.compile(
    r"type\s+of\s+reporting\s+persons?(\s*\(see\s+instructions\))?[.:]?|(?<![\w(])item\s*12\s*:", re.I
)
_CLASS_LABEL_RE = re.compile(r"title\s+of\s+class\s+of\s+securities[.:]?", re.I)
_EVENT_LABEL_RE = re.compile(
    r"date\s+of\s+event\s+which\s+requires\s+filing\s+of\s+this\s+statement", re.I
)
_NEXT_ROW_RE = re.compile(
    r"(^|\n)\s*\(?(1[0-4]|[2-9])[.)](?=\s)|(?<![\w(])item\s*\d{1,2}\s*:|"
    r"check\s+(the\s+)?(appropriate\s+)?(box|line)|citizenship|sole\s+voting|type\s+of\s+reporting",
    re.I,
)
_EIN_RE = re.compile(r"\s*[-–,]?\s*(\(?(i\.?r\.?s\.?|ein|tax)[^)]*\)?\s*)?#?\s*\d{2}-\d{7}\)?\s*$", re.I)
_TYPE_CODE_RE = re.compile(r"\b(IN|IA|HC|CO|PN|OO|BD|BK|IC|EP|IV|CP|SA|FI|GP|LP|LLC)\b")
_NUMBER_RE = re.compile(r"(?<![\w(])(\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\w)])")


def _clean_label_noise(line: str) -> str:
    line = _IRS_LABEL_RE.sub("", line.strip())
    return line.strip(" .:|-–")


def _value_after(text: str, label: re.Pattern[str], window: int = 400) -> str:
    m = label.search(text)
    if not m:
        return ""
    return text[m.end() : m.end() + window]


def _number_before_next_row(segment: str, allow_percent: bool = False) -> float | None:
    stop = _NEXT_ROW_RE.search(segment)
    region = segment[: stop.start()] if stop else segment[:200]
    region = re.sub(r"\(\s*\d{1,2}\s*\)|\brow\s*\(?\d+\)?", " ", region, flags=re.I)
    if allow_percent:
        m = re.search(r"(?<![\w])(\d+(?:\.\d+)?|\.\d+)\s*%", region) or re.search(
            r"(?<![\w(])(\d+(?:\.\d+)?|\.\d+)(?![\w)])", region
        )
        if m:
            value = float(m.group(1))
            return value if 0 <= value <= 100 else None
        return None
    m = _NUMBER_RE.search(region)
    return parse_number(m.group(0)) if m else None


def _person_name(block: str, label_end: int) -> str | None:
    for raw in block[label_end : label_end + 600].splitlines():
        line = _clean_label_noise(raw)
        line = re.sub(r"^\(?\d{1,2}[.)]\s*", "", line)
        if not line or re.fullmatch(r"[\W\d]*", line):
            continue
        if re.match(r"(check|sec\s+use|citizenship|\(?[a-b]\)\s*\[)", line, re.I):
            return None
        return _EIN_RE.sub("", line).strip(" .,|") or None
    return None


_ISSUER_LABEL_RE = re.compile(r"name\s+of\s+issuer[.:]?", re.I)
_FILLER_LINE_RE = re.compile(r"^[\s\-_=|*.]*$")


def _usable(line: str) -> str | None:
    line = line.strip(" |:")
    if not line or _FILLER_LINE_RE.match(line) or line.startswith("(") or re.match(r"item\s*\d", line, re.I):
        return None
    return line


def _cover_values(text: str, label: re.Pattern[str]) -> list[str]:
    """Candidate values for a cover-page label, nearest first. A label in parentheses, like
    '(Title of Class of Securities)', sits under its value; otherwise the value follows it."""
    out: list[str] = []
    for m in label.finditer(text):
        before_label = text[max(0, m.start() - 3) : m.start()]
        same_line = text[m.end() : text.find("\n", m.end()) if "\n" in text[m.end() :] else len(text)]
        if "(" in before_label:
            prev = text[max(0, m.start() - 400) : m.start()].splitlines()[:-1]
            out += [v for v in (_usable(ln) for ln in reversed(prev[-3:])) if v]
        else:
            if _usable(same_line):
                out.append(_usable(same_line))  # type: ignore[arg-type]
            following = text[m.end() : m.end() + 400].splitlines()[1:4]
            out += [v for v in (_usable(ln) for ln in following) if v]
    return out


def parse_schedule13_text(raw: str) -> Schedule13:
    """Best effort on old cover pages: rows (1) name, (9) shares, (11) percent, (12) type."""
    text = html_to_text(raw)
    out = Schedule13()
    out.share_class = next(iter(_cover_values(text, _CLASS_LABEL_RE)), None)
    out.issuer_name = next(iter(_cover_values(text, _ISSUER_LABEL_RE)), None)
    for candidate in _cover_values(text, _EVENT_LABEL_RE):
        out.event_date = parse_any_date(candidate)
        if out.event_date:
            break

    labels = list(_PERSON_LABEL_RE.finditer(text))
    for i, m in enumerate(labels):
        end = labels[i + 1].start() if i + 1 < len(labels) else min(len(text), m.end() + 6000)
        block = text[m.start() : end]
        name = _person_name(block, m.end() - m.start())
        if not name:
            continue
        shares = _number_before_next_row(_value_after(block, _AGG_LABEL_RE))
        percent = _number_before_next_row(_value_after(block, _PCT_LABEL_RE), allow_percent=True)
        type_seg = _value_after(block, _TYPE_LABEL_RE, 120)
        type_match = _TYPE_CODE_RE.search(type_seg)
        if shares is None and percent is None:
            continue
        out.persons.append(
            ReportingPerson(
                name=name,
                shares=shares,
                percent=percent,
                type=type_match.group(1) if type_match else None,
            )
        )
    return out


def is_schedule13_xml(raw: bytes | str) -> bool:
    head = raw[:2000] if isinstance(raw, str) else raw[:2000].decode("utf-8", "ignore")
    return "<edgarSubmission" in head or "edgarSubmission" in head

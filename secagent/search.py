"""Search logic behind GET /search (brief section 7). No HTTP here, so it is easy to test.

search(conn, q, kind, min_percent, as_of, role) -> dict (JSON-ready).

Resolution:
- company: all digits -> CIK; else exact ticker; else name contains q (tracked companies and
  exact normalized names first). Related CIKs (ExxonMobil's old and new CIK) count as one company.
- owner: exact norm_name (with aliases) together with owners containing every word of q
  (longer than 2 letters); if none, difflib close matches (cutoff 0.75) on the whole name,
  then word by word against the words used in owner names (catches 'vangard').
- subsidiary: subsidiaries whose normalized name contains every word of q.

"latest" (the default):
- 5% holders and 13D/13G reporting persons: the newest row per (owner, share class), by
  as-of date then filing date, across proxy and 13D/13G rows. A proxy lists every 5% holder
  as of its date, so rows older than the company's newest proxy are dropped (a holder the
  newest proxy no longer lists has fallen below 5%). Share classes count as the same unless
  they name a class letter ("Common Stock" = no class given).
- directors, officers and the group row: the rows of the newest proxy (or 10-K Item 12) only,
  so people who left the board do not linger.
A year (e.g. 2025) gives the same picture as of December 31 of that year. "all" returns
every row, newest first.
"""

from __future__ import annotations

import difflib
import re
from datetime import date
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.engine import Connection

from secagent import db
from secagent.names import normalize_name

KINDS = ("auto", "holders", "holdings", "subsidiaries")
INSIDER_ROLES = frozenset(
    {"director", "officer", "director_and_officer", "director_or_officer", "all_directors_officers_group"}
)
HOLDER_ROLES = frozenset({"holder_5pct", "reporting_person"})

# CIKs that are the same company for search purposes. ExxonMobil: ticker XOM now maps to the
# holding company (2115436); its 10-Ks and proxies are filed under the original CIK 34088.
RELATED_CIKS: dict[int, tuple[int, ...]] = {
    2115436: (34088,),
    34088: (2115436,),
}

FUZZY_CUTOFF = 0.75


class SearchError(Exception):
    status_code = 400


class BadRequest(SearchError):
    status_code = 400


class NotFound(SearchError):
    status_code = 404


# ---------------------------------------------------------------- helpers


def source_url(cik: int, accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}-index.htm"


def parse_as_of(as_of: str | None) -> str | int:
    """'latest' | 'all' | a year. Raises BadRequest otherwise."""
    value = (as_of or "latest").strip().lower()
    if value in ("latest", "all"):
        return value
    if re.fullmatch(r"(19|20)\d\d", value):
        return int(value)
    raise BadRequest(f"as_of must be 'latest', 'all' or a year like 2025, not {as_of!r}")


def _words(q: str) -> list[str]:
    return [w for w in normalize_name(q, apply_aliases=False).split() if len(w) > 2]


def _company_dict(row: Any) -> dict[str, Any]:
    return {"cik": row.cik, "ticker": row.ticker, "name": row.name, "tracked": bool(row.tracked),
            "state_of_incorporation": row.state_of_inc}


def _cik_group(cik: int) -> tuple[int, ...]:
    return (cik, *RELATED_CIKS.get(cik, ()))


# ---------------------------------------------------------------- resolution


def resolve_company(conn: Connection, q: str, tracked_only: bool = False) -> dict[str, Any] | None:
    """The best company match, with 'ciks' (the company plus any related CIKs), or None."""
    c = db.companies.c
    q = q.strip()
    row = None
    if q.isdigit():
        row = conn.execute(select(db.companies).where(c.cik == int(q))).first()
    if row is None and re.fullmatch(r"[A-Za-z][A-Za-z0-9.\-]{0,9}", q):
        row = conn.execute(
            select(db.companies).where(func.upper(c.ticker) == q.upper()).order_by(c.tracked.desc())
        ).first()
    if row is None and len(q) >= 3:
        query = select(db.companies).where(func.lower(c.name).like(f"%{q.lower()}%"))
        if tracked_only:
            query = query.where(c.tracked == 1)
        candidates = conn.execute(query.limit(200)).all()
        key = normalize_name(q)
        candidates.sort(key=lambda r: (normalize_name(r.name) != key, not r.tracked, len(r.name)))
        row = candidates[0] if candidates else None
    if row is None:
        return None
    company = _company_dict(row)
    company["ciks"] = list(_cik_group(row.cik))
    return company


def resolve_owners(conn: Connection, q: str, fuzzy: bool = True) -> list[dict[str, Any]]:
    """Owners matching q (groups excluded). See module docstring for the rules."""
    o = db.owners.c
    not_group = or_(o.owner_type.is_(None), o.owner_type != "group")
    key = normalize_name(q)
    words = _words(q)
    conditions = [o.norm_name == key]
    if words:
        conditions.append(and_(*[o.norm_name.like(f"%{w}%") for w in words]))
    rows = conn.execute(select(db.owners).where(not_group, or_(*conditions))).all()
    if words:  # LIKE matched substrings; keep owners that contain each word as a whole word
        rows = [r for r in rows if r.norm_name == key or all(w in r.norm_name.split() for w in words)]
    if not rows and key and fuzzy:
        names = conn.execute(select(o.norm_name).where(not_group)).scalars().all()
        close = difflib.get_close_matches(key, names, n=5, cutoff=FUZZY_CUTOFF)
        if not close and words:  # word by word: 'vangard' -> 'vanguard'
            vocabulary = sorted({w for n in names for w in n.split() if len(w) > 2})
            fixed = []
            for w in words:
                match = difflib.get_close_matches(w, vocabulary, n=1, cutoff=FUZZY_CUTOFF)
                if not match:
                    fixed = []
                    break
                fixed.append(match[0])
            close = [n for n in names if fixed and all(w in n.split() for w in fixed)]
        if close:
            rows = conn.execute(select(db.owners).where(o.norm_name.in_(close))).all()
    return [
        {"owner_id": r.owner_id, "name": r.display_name, "norm_name": r.norm_name, "owner_type": r.owner_type}
        for r in sorted(rows, key=lambda r: (r.norm_name != key, r.norm_name))
    ]


# ---------------------------------------------------------------- positions


def _position_rows(conn: Connection, where: Any) -> list[Any]:
    p, o, c, f = db.ownership_positions.c, db.owners.c, db.companies.c, db.filings.c
    query = (
        select(
            p.issuer_cik, c.name.label("issuer_name"), c.ticker.label("issuer_ticker"),
            p.owner_id, o.display_name, o.owner_type, p.role, p.share_class, p.shares, p.percent,
            p.under_1pct, p.as_of_date, p.footnote, p.source_form, p.source_accession, p.method,
            p.confidence, f.filing_date,
        )
        .select_from(
            db.ownership_positions.join(db.owners, p.owner_id == o.owner_id)
            .join(db.companies, p.issuer_cik == c.cik)
            .join(db.filings, p.source_accession == f.accession_no)
        )
        .where(where)
    )
    return conn.execute(query).all()


def _when(row: Any) -> tuple[date, date]:
    return (row.as_of_date or date.min, row.filing_date or date.min)


_CLASS_LETTER_RE = re.compile(r"\bclass\s+([a-z0-9])\b", re.I)


def _class_key(share_class: str | None) -> str:
    m = _CLASS_LETTER_RE.search(share_class or "")
    return m.group(1).upper() if m else ""


def _issuer_key(cik: int) -> int:
    return min(_cik_group(cik))


def _select(rows: list[Any], as_of: str | int) -> list[Any]:
    """Apply latest / year / all (see module docstring)."""
    if as_of == "all":
        return sorted(rows, key=_when, reverse=True)
    if isinstance(as_of, int):
        cutoff = date(as_of, 12, 31)
        rows = [r for r in rows if r.as_of_date is None or r.as_of_date <= cutoff]
    keep: list[Any] = []
    # directors / officers / group: only the newest insider filing per issuer
    newest_insider: dict[int, tuple[tuple[date, date], str]] = {}
    for r in rows:
        if r.role in INSIDER_ROLES:
            k = _issuer_key(r.issuer_cik)
            if k not in newest_insider or _when(r) > newest_insider[k][0]:
                newest_insider[k] = (_when(r), r.source_accession)
    keep += [r for r in rows if r.role in INSIDER_ROLES
             and newest_insider[_issuer_key(r.issuer_cik)][1] == r.source_accession]
    # 5% holders / reporting persons: newest per (issuer, owner, share class)
    newest: dict[tuple, Any] = {}
    for r in rows:
        if r.role in HOLDER_ROLES:
            k = (_issuer_key(r.issuer_cik), r.owner_id, _class_key(r.share_class))
            snapshot = newest_insider.get(k[0])
            if snapshot and _when(r)[0] < snapshot[0][0]:
                continue  # superseded by the newest proxy
            if k not in newest or _when(r) > _when(newest[k]):
                newest[k] = r
    keep += newest.values()
    return keep


def _related_tickers(conn: Connection) -> dict[int, str]:
    """For CIKs without a ticker, the ticker of a related CIK (old ExxonMobil CIK -> XOM)."""
    c = db.companies.c
    related = {cik for pair in RELATED_CIKS.items() for cik in (pair[0], *pair[1])}
    tickers = dict(conn.execute(select(c.cik, c.ticker).where(c.cik.in_(related))).all())
    return {
        cik: next((tickers[o] for o in others if tickers.get(o)), None)
        for cik, others in RELATED_CIKS.items()
        if not tickers.get(cik)
    }


def _row_dict(r: Any, tickers: dict[int, str]) -> dict[str, Any]:
    return {
        "issuer_cik": r.issuer_cik,
        "issuer": r.issuer_name,
        "issuer_ticker": r.issuer_ticker or tickers.get(r.issuer_cik),
        "owner": r.display_name,
        "owner_type": r.owner_type,
        "role": r.role,
        "share_class": r.share_class,
        "shares": r.shares,
        "percent": r.percent,
        "under_1pct": bool(r.under_1pct),
        "as_of_date": r.as_of_date.isoformat() if r.as_of_date else None,
        "source_form": r.source_form,
        "method": r.method,
        "confidence": r.confidence,
        "footnote": r.footnote,
        "source": source_url(r.issuer_cik, r.source_accession),
    }


def _finish(conn: Connection, rows: list[Any], min_percent: float | None, role: str | None,
            as_of: str | int) -> list[dict]:
    if role:
        rows = [r for r in rows if r.role == role]
    if min_percent is not None:
        rows = [r for r in rows if r.percent is not None and r.percent >= min_percent]
    if as_of != "all":
        rows = sorted(rows, key=lambda r: (r.percent is None, -(r.percent or 0), -(r.shares or 0)))
    tickers = _related_tickers(conn)
    return [_row_dict(r, tickers) for r in rows]


def _newest_proxy_dates(conn: Connection, ciks: set[int], as_of: str | int) -> dict[int, date]:
    """Issuer key -> as-of date of its newest proxy-type table (rows with insider roles)."""
    group = {c for cik in ciks for c in _cik_group(cik)}
    if not group:
        return {}
    p = db.ownership_positions.c
    rows = _position_rows(conn, and_(p.issuer_cik.in_(group), p.role.in_(INSIDER_ROLES)))
    out: dict[int, date] = {}
    for r in rows:
        when = _when(r)[0]
        if isinstance(as_of, int) and when > date(as_of, 12, 31):
            continue
        k = _issuer_key(r.issuer_cik)
        out[k] = max(out.get(k, date.min), when)
    return out


def holders(conn: Connection, company: dict[str, Any], as_of: str | int,
            min_percent: float | None = None, role: str | None = None) -> list[dict]:
    rows = _position_rows(conn, db.ownership_positions.c.issuer_cik.in_(company["ciks"]))
    return _finish(conn, _select(rows, as_of), min_percent, role, as_of)


def holdings(conn: Connection, owners: list[dict[str, Any]], as_of: str | int,
             min_percent: float | None = None, role: str | None = None) -> list[dict]:
    ids = [o["owner_id"] for o in owners]
    rows = _position_rows(conn, db.ownership_positions.c.owner_id.in_(ids))
    if as_of == "all":
        selected = _select(rows, as_of)
    else:  # newest per (owner, issuer, share class, holder-vs-insider)
        if isinstance(as_of, int):
            rows = [r for r in rows if r.as_of_date is None or r.as_of_date <= date(as_of, 12, 31)]
        snapshots = _newest_proxy_dates(conn, {r.issuer_cik for r in rows}, as_of)
        newest: dict[tuple, Any] = {}
        for r in rows:
            insider = r.role in INSIDER_ROLES
            issuer = _issuer_key(r.issuer_cik)
            snapshot = snapshots.get(issuer)
            if snapshot and _when(r)[0] < snapshot:
                continue  # an older row the issuer's newest proxy replaces
            k = (r.owner_id, issuer, _class_key(r.share_class), insider)
            if k not in newest or _when(r) > _when(newest[k]):
                newest[k] = r
        selected = list(newest.values())
    return _finish(conn, selected, min_percent, role, as_of)


# ---------------------------------------------------------------- subsidiaries


def _subsidiary_dict(r: Any) -> dict[str, Any]:
    return {
        "name": r.name,
        "jurisdiction": r.jurisdiction or None,
        "percent_owned": r.percent_owned,
        "fiscal_year": r.fiscal_year,
        "source": source_url(r.parent_cik, r.source_accession),
    }


def company_subsidiaries(conn: Connection, company: dict[str, Any], as_of: str | int) -> dict[str, Any]:
    s = db.subsidiaries.c
    years = sorted(
        {y for y in conn.execute(select(s.fiscal_year).where(s.parent_cik.in_(company["ciks"]))).scalars()
         if y is not None},
        reverse=True,
    )
    query = select(db.subsidiaries).where(s.parent_cik.in_(company["ciks"]))
    if as_of == "latest":
        year = years[0] if years else None
    elif isinstance(as_of, int):
        year = max((y for y in years if y <= as_of), default=None)
    else:
        year = None
    if as_of != "all":
        if year is None:
            return {"fiscal_year": None, "fiscal_years_available": years, "subsidiaries": []}
        query = query.where(s.fiscal_year == year)
    rows = conn.execute(query.order_by(s.fiscal_year.desc(), s.name)).all()
    if as_of != "all":  # a year can have a 10-K and a 10-K/A: keep one row per name + place
        seen: set[tuple[str, str]] = set()
        unique = []
        for r in rows:
            if (r.norm_name, r.jurisdiction) not in seen:
                seen.add((r.norm_name, r.jurisdiction))
                unique.append(r)
        rows = unique
    return {"fiscal_year": year, "fiscal_years_available": years,
            "subsidiaries": [_subsidiary_dict(r) for r in rows]}


def subsidiary_parents(conn: Connection, q: str, as_of: str | int) -> list[dict[str, Any]]:
    """Companies with a subsidiary whose name contains every word of q (newest year per parent)."""
    s, c = db.subsidiaries.c, db.companies.c
    words = _words(q) or [normalize_name(q, apply_aliases=False)]
    if not any(words):
        return []
    query = (
        select(db.subsidiaries, c.name.label("parent_name"), c.ticker.label("parent_ticker"))
        .join(db.companies, s.parent_cik == c.cik)
        .where(and_(*[s.norm_name.like(f"%{w}%") for w in words]))
    )
    if isinstance(as_of, int):
        query = query.where(s.fiscal_year <= as_of)
    rows = [r for r in conn.execute(query).all() if all(w in r.norm_name.split() for w in words)]
    if as_of != "all":
        newest: dict[tuple, Any] = {}
        for r in rows:
            k = (_issuer_key(r.parent_cik), r.norm_name, r.jurisdiction)
            if k not in newest or (r.fiscal_year or 0) > (newest[k].fiscal_year or 0):
                newest[k] = r
        rows = list(newest.values())
    rows.sort(key=lambda r: (r.parent_name, r.name, -(r.fiscal_year or 0)))
    return [
        {"parent_cik": r.parent_cik, "parent": r.parent_name, "parent_ticker": r.parent_ticker,
         **_subsidiary_dict(r)}
        for r in rows
    ]


# ---------------------------------------------------------------- entry point


NO_INSIDER_TABLE = (
    "not available: no proxy (DEF 14A) or 10-K ownership table on file for this company. "
    "Foreign companies file a 20-F instead and have none; 5% holders may still come from 13D/13G."
)


def _insider_note(conn: Connection, company: dict[str, Any]) -> dict[str, str]:
    """'directors_and_officers': 'not available ...' when no proxy-type table was ever read."""
    p = db.ownership_positions.c
    has = conn.execute(
        select(p.id).where(p.issuer_cik.in_(company["ciks"]), p.role.in_(INSIDER_ROLES)).limit(1)
    ).first()
    return {} if has else {"directors_and_officers": NO_INSIDER_TABLE}


def search(
    conn: Connection,
    q: str,
    kind: str = "auto",
    min_percent: float | None = None,
    as_of: str | None = "latest",
    role: str | None = None,
) -> dict[str, Any]:
    q = (q or "").strip()
    if not q:
        raise BadRequest("q is required")
    if kind not in KINDS:
        raise BadRequest(f"kind must be one of {', '.join(KINDS)}, not {kind!r}")
    if min_percent is not None and not 0 <= min_percent <= 100:
        raise BadRequest("min_percent must be between 0 and 100")
    if role is not None and role not in db.ROLES:
        raise BadRequest(f"role must be one of {', '.join(sorted(db.ROLES))}, not {role!r}")
    when = parse_as_of(as_of)
    out: dict[str, Any] = {"query": q, "kind": kind, "as_of": when}

    if kind == "holders":
        company = resolve_company(conn, q)
        if company is None:
            raise NotFound(f"no company matches {q!r}")
        rows = holders(conn, company, when, min_percent, role)
        return {**out, "company": company, "holders": rows, **_insider_note(conn, company)}

    if kind == "holdings":
        owners = resolve_owners(conn, q)
        if not owners:
            raise NotFound(f"no owner matches {q!r}")
        return {**out, "owners": owners, "holdings": holdings(conn, owners, when, min_percent, role)}

    if kind == "subsidiaries":
        company = resolve_company(conn, q)
        if company is not None:
            return {**out, "company": company, **company_subsidiaries(conn, company, when)}
        parents = subsidiary_parents(conn, q, when)
        if not parents:
            raise NotFound(f"no company or subsidiary matches {q!r}")
        return {**out, "subsidiary_matches": parents}

    # auto: a company first (name matches only among tracked companies), then owners, then
    # subsidiaries, then owners again allowing typos (so 'Braeburn' finds Apple's subsidiary
    # before typo-matching an owner named Braun)
    company = resolve_company(conn, q, tracked_only=True)
    if company is not None:
        return {
            **out, "matched": "company", "company": company,
            "holders": holders(conn, company, when, min_percent, role),
            **_insider_note(conn, company),
            **company_subsidiaries(conn, company, when),
        }
    owners = resolve_owners(conn, q, fuzzy=False)
    if owners:
        return {**out, "matched": "owner", "owners": owners,
                "holdings": holdings(conn, owners, when, min_percent, role)}
    parents = subsidiary_parents(conn, q, when)
    if parents:
        return {**out, "matched": "subsidiary", "subsidiary_matches": parents}
    owners = resolve_owners(conn, q)
    if owners:
        return {**out, "matched": "owner", "owners": owners,
                "holdings": holdings(conn, owners, when, min_percent, role)}
    company = resolve_company(conn, q)  # an untracked company: known, but nothing collected yet
    if company is not None:
        return {**out, "matched": "company", "company": company, "holders": [],
                **company_subsidiaries(conn, company, when)}
    raise NotFound(f"nothing matches {q!r}")


def health(conn: Connection) -> dict[str, Any]:
    return {"status": "ok", "tables": db.table_counts(conn)}


__all__ = ["search", "health", "SearchError", "BadRequest", "NotFound", "KINDS", "RELATED_CIKS"]

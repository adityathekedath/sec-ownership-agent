"""Find filings: the company list, per-company submissions, and the daily index."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Iterator

from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.engine import Connection

from secagent import db
from secagent.config import FORMS_SCHEDULE13, WANTED_FORMS
from secagent.sec_client import SecClient, SecError

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
DAILY_INDEX_URL = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/master.{ymd}.idx"
# From 2026-12-07 the SEC publishes only company.idx and index.json per day (no master.idx).
# index.json exists for older days too, so it is read first; master.idx is the fallback.
DAILY_JSON_URL = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/index.{ymd}.json"


def parse_date(value: str | None) -> date | None:
    """Parse 'YYYY-MM-DD' or 'YYYYMMDD'; empty or bad input gives None."""
    value = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- company list


def parse_company_tickers(data: dict[str, Any]) -> dict[int, dict[str, str]]:
    """company_tickers.json -> {cik: {ticker, name}}; the first ticker listed per CIK wins."""
    out: dict[int, dict[str, str]] = {}
    for entry in data.values():
        cik = int(entry["cik_str"])
        if cik not in out:
            out[cik] = {"ticker": str(entry["ticker"]).upper(), "name": str(entry["title"])}
    return out


def load_company_list(conn: Connection, client: SecClient) -> tuple[int, int]:
    """Insert new companies (tracked = 0) and refresh ticker/name of known ones.

    Returns (inserted, updated). Never changes `tracked`.
    """
    listed = parse_company_tickers(client.get_json(TICKERS_URL))
    known = {
        row.cik: (row.ticker, row.name)
        for row in conn.execute(select(db.companies.c.cik, db.companies.c.ticker, db.companies.c.name))
    }
    new_rows = [
        {"cik": cik, "ticker": v["ticker"], "name": v["name"], "tracked": 0}
        for cik, v in listed.items()
        if cik not in known
    ]
    if new_rows:
        conn.execute(insert(db.companies), new_rows)
    updated = 0
    for cik, v in listed.items():
        if cik in known and known[cik] != (v["ticker"], v["name"]):
            conn.execute(
                update(db.companies)
                .where(db.companies.c.cik == cik)
                .values(ticker=v["ticker"], name=v["name"])
            )
            updated += 1
    return len(new_rows), updated


def track(conn: Connection, identifiers: Iterable[str]) -> tuple[list[int], list[str]]:
    """Mark companies tracked by ticker or CIK. Returns (ciks tracked, identifiers not found)."""
    found: list[int] = []
    missing: list[str] = []
    for ident in identifiers:
        ident = ident.strip()
        if ident.isdigit():
            cond = db.companies.c.cik == int(ident)
        else:
            cond = func.upper(db.companies.c.ticker) == ident.upper()
        cik = conn.execute(select(db.companies.c.cik).where(cond)).scalar_one_or_none()
        if cik is None and ident.isdigit():
            # A CIK with no ticker (e.g. a predecessor company): discover fills in the name.
            cik = int(ident)
            conn.execute(insert(db.companies).values(cik=cik, name=f"CIK {cik}", tracked=1))
        if cik is None:
            missing.append(ident)
            continue
        conn.execute(update(db.companies).where(db.companies.c.cik == cik).values(tracked=1))
        found.append(int(cik))
    return found, missing


def track_all(conn: Connection) -> int:
    return conn.execute(update(db.companies).values(tracked=1)).rowcount


def tracked_ciks(conn: Connection) -> set[int]:
    return set(conn.execute(select(db.companies.c.cik).where(db.companies.c.tracked == 1)).scalars())


# ---------------------------------------------------------------- submissions API


def iter_submission_rows(block: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Turn the parallel arrays of a submissions block into one dict per filing."""
    n = len(block.get("accessionNumber", []))
    for i in range(n):
        yield {
            "accession_no": block["accessionNumber"][i],
            "form_type": block["form"][i],
            "filing_date": parse_date(block["filingDate"][i]),
            "report_date": parse_date((block.get("reportDate") or [""] * n)[i]),
            "primary_document": (block.get("primaryDocument") or [""] * n)[i] or None,
        }


def add_wanted(conn: Connection, cik: int, rows: Iterable[dict[str, Any]], since: date) -> int:
    added = 0
    for r in rows:
        if r["form_type"] not in WANTED_FORMS:
            continue
        if r["filing_date"] is None or r["filing_date"] < since:
            continue
        if db.add_filing_if_new(conn, cik=cik, **r):
            added += 1
    return added


def discover_company(conn: Connection, client: SecClient, cik: int, since: date) -> int:
    """Add wanted filings of one company filed on/after `since`. Returns how many were new."""
    data = client.get_json(SUBMISSIONS_URL.format(cik=cik))
    tickers = data.get("tickers") or []
    values: dict[str, Any] = {
        "name": data.get("name") or None,
        "state_of_inc": data.get("stateOfIncorporation") or None,
        "fiscal_year_end": data.get("fiscalYearEnd") or None,
        "last_checked": datetime.now(timezone.utc),
    }
    if tickers:
        values["ticker"] = tickers[0]
    values = {k: v for k, v in values.items() if v is not None}
    exists = conn.execute(select(db.companies.c.cik).where(db.companies.c.cik == cik)).first()
    if exists:
        conn.execute(update(db.companies).where(db.companies.c.cik == cik).values(**values))
    else:
        values.setdefault("name", f"CIK {cik}")
        conn.execute(insert(db.companies).values(cik=cik, tracked=1, **values))

    filings_block = data.get("filings", {})
    added = add_wanted(conn, cik, iter_submission_rows(filings_block.get("recent", {})), since)
    for page in filings_block.get("files", []):
        filing_to = parse_date(page.get("filingTo"))
        if filing_to is not None and filing_to < since:
            continue
        older = client.get_json(SUBMISSIONS_PAGE_URL.format(name=page["name"]))
        added += add_wanted(conn, cik, iter_submission_rows(older), since)
    return added


def discover_tracked(engine: Engine, client: SecClient, since: date, limit: int | None = None) -> dict[str, int]:
    """Run discover_company for tracked companies, least recently checked first."""
    with engine.connect() as conn:
        q = (
            select(db.companies.c.cik)
            .where(db.companies.c.tracked == 1)
            .order_by(db.companies.c.last_checked.is_(None).desc(), db.companies.c.last_checked)
        )
        if limit:
            q = q.limit(limit)
        ciks = list(conn.execute(q).scalars())
    totals = {"companies": 0, "new_filings": 0, "errors": 0}
    for cik in ciks:
        try:
            with engine.begin() as conn:
                n = discover_company(conn, client, cik, since)
        except SecError as exc:
            log.error("discover %s failed: %s", cik, exc)
            totals["errors"] += 1
            continue
        totals["companies"] += 1
        totals["new_filings"] += n
        log.info("CIK %s: %d new filings", cik, n)
    return totals


# ---------------------------------------------------------------- daily index


def parse_master_index(text: str) -> Iterator[dict[str, Any]]:
    """Rows of a master.idx file: CIK|Company Name|Form Type|Date Filed|Filename."""
    in_body = False
    for line in text.splitlines():
        if not in_body:
            if line.startswith("-----"):
                in_body = True
            continue
        parts = line.split("|")
        if len(parts) != 5 or not parts[0].strip().isdigit():
            continue
        cik, name, form, filed, filename = (p.strip() for p in parts)
        yield {
            "cik": int(cik),
            "company_name": name,
            "form_type": form,
            "filing_date": parse_date(filed),
            "accession_no": filename.rsplit("/", 1)[-1].removesuffix(".txt"),
        }


def parse_daily_json(data: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Rows of a daily index.json: {cik, companyName, formType, dateFiled, fileName, url}."""
    for item in data:
        cik = str(item.get("cik", "")).strip()
        if not cik.isdigit():
            continue
        yield {
            "cik": int(cik),
            "company_name": item.get("companyName"),
            "form_type": (item.get("formType") or "").strip(),
            "filing_date": parse_date(item.get("dateFiled")),
            "accession_no": (item.get("fileName") or "").rsplit("/", 1)[-1].removesuffix(".txt"),
        }


def daily_rows(client: SecClient, day: date) -> list[dict[str, Any]] | None:
    """One day's filings from index.json, else master.idx. None if the day has no index."""
    q = (day.month - 1) // 3 + 1
    ymd = day.strftime("%Y%m%d")
    data = client.get_json(DAILY_JSON_URL.format(y=day.year, q=q, ymd=ymd), allow_404=True)
    if data is not None:
        return list(parse_daily_json(data))
    text = client.get_text(DAILY_INDEX_URL.format(y=day.year, q=q, ymd=ymd), allow_404=True)
    return None if text is None else list(parse_master_index(text))


def schedule13_subject(client: SecClient, cik: int, accession_no: str) -> int | None:
    """The subject company's CIK, read from the filing's index page."""
    from secagent.download import index_page_url, parse_index_page  # (download imports us)

    return parse_index_page(client.get_text(index_page_url(cik, accession_no))).cik_with_role("subject")


def _ensure_company(conn: Connection, cik: int, name: str | None) -> None:
    """A placeholder (untracked) company row, so a filing can point at it."""
    if conn.execute(select(db.companies.c.cik).where(db.companies.c.cik == cik)).first() is None:
        conn.execute(insert(db.companies).values(cik=cik, name=name or f"CIK {cik}", tracked=0))


def discover_day(
    conn: Connection, client: SecClient, day: date, tracked: set[int], workers: int = 4
) -> int | None:
    """Add wanted filings of tracked companies from one day's index. None if no index.

    The daily index lists a 13D/13G once, sometimes under the investor that filed it rather
    than the company it is about. So for a 13D/13G listed under an untracked CIK, the index
    page is read to find the subject company (~50-100 a day, fetched by `workers` threads;
    database work stays on this thread)."""
    rows = daily_rows(client, day)
    if rows is None:
        return None
    known = set(
        conn.execute(
            select(db.filings.c.accession_no).where(db.filings.c.filing_date == day)
        ).scalars()
    )
    keep: list[tuple[dict[str, Any], int]] = []
    lookups: list[dict[str, Any]] = []
    for row in rows:
        if row["form_type"] not in WANTED_FORMS or not row["accession_no"]:
            continue
        if row["cik"] in tracked:
            keep.append((row, row["cik"]))
        elif row["form_type"] in FORMS_SCHEDULE13 and row["accession_no"] not in known:
            lookups.append(row)

    def lookup(row: dict[str, Any]) -> int | SecError:
        try:
            return schedule13_subject(client, row["cik"], row["accession_no"]) or -1
        except SecError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(lookup, lookups))
    for row, subject in zip(lookups, results):
        if isinstance(subject, SecError):
            # Don't let one unreadable page fail the whole day: queue the filing under the
            # investor. Download reads the subject later (skips it if untracked, retries
            # temporary errors on later nights, and lists it in `review` if it gives up).
            log.warning("13D/13G %s: subject lookup failed (%s); queued under CIK %s",
                        row["accession_no"], subject, row["cik"])
            _ensure_company(conn, row["cik"], row.get("company_name"))
            keep.append((row, row["cik"]))
        elif subject in tracked:
            keep.append((row, subject))

    added = 0
    for row, cik in keep:
        if db.add_filing_if_new(
            conn,
            accession_no=row["accession_no"],
            cik=cik,
            form_type=row["form_type"],
            filing_date=row["filing_date"],
        ):
            added += 1
    return added


def discover_daily(
    engine: Engine, client: SecClient, days: int, today: date | None = None, workers: int | None = None
) -> dict[str, int]:
    """Daily index for the last `days` days, today included."""
    today = today or date.today()
    if workers is None:
        from secagent.config import get_settings

        try:
            workers = get_settings().download_workers
        except Exception:  # noqa: BLE001 - settings are optional here
            workers = 4
    with engine.connect() as conn:
        tracked = tracked_ciks(conn)
    totals = {"days_found": 0, "days_missing": 0, "days_failed": 0, "new_filings": 0}
    for back in range(days - 1, -1, -1):
        day = today - timedelta(days=back)
        try:
            with engine.begin() as conn:
                n = discover_day(conn, client, day, tracked, workers)
        except SecError as exc:  # one bad day must not stop the rest
            log.error("daily index %s failed: %s", day, exc)
            totals["days_failed"] += 1
            continue
        if n is None:
            totals["days_missing"] += 1
        else:
            totals["days_found"] += 1
            totals["new_filings"] += n
    return totals

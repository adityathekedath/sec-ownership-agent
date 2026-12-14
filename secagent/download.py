"""Download the documents we need for each `new` filing into RAW_DIR."""

from __future__ import annotations

import gzip
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from sqlalchemy import Engine, select, update
from sqlalchemy.engine import Connection

from secagent import db
from secagent.discover import parse_date
from secagent.config import FORMS_10K, FORMS_PROXY, FORMS_SCHEDULE13, get_settings
from secagent.sec_client import SecClient, SecError

log = logging.getLogger(__name__)

ARCHIVE_ROOT = "https://www.sec.gov/Archives/edgar/data"


@dataclass
class IndexDocument:
    seq: str
    description: str
    document: str  # file name, from the link text
    type: str
    size: str
    href: str


@dataclass
class IndexPage:
    documents: list[IndexDocument] = field(default_factory=list)
    companies: list[dict[str, Any]] = field(default_factory=list)  # {name, cik, role}
    period_of_report: str | None = None

    def cik_with_role(self, *roles: str) -> int | None:
        for c in self.companies:
            if c["role"] in roles:
                return int(c["cik"])
        return None


def filing_folder_url(cik: int, accession_no: str) -> str:
    return f"{ARCHIVE_ROOT}/{int(cik)}/{accession_no.replace('-', '')}/"


def index_page_url(cik: int, accession_no: str) -> str:
    return f"{filing_folder_url(cik, accession_no)}{accession_no}-index.htm"


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def parse_index_page(html: str) -> IndexPage:
    """Parse a filing's -index.htm: document table(s), companies (subject/filer), period."""
    soup = BeautifulSoup(html, "lxml")
    page = IndexPage()
    for table in soup.find_all("table", class_="tableFile"):
        for tr in table.find_all("tr"):
            cells = tr.find_all("td")
            if len(cells) < 4:
                continue
            link = cells[2].find("a")
            name = _clean(link.get_text() if link else cells[2].get_text())
            if not name:
                continue
            page.documents.append(
                IndexDocument(
                    seq=_clean(cells[0].get_text()),
                    description=_clean(cells[1].get_text()),
                    document=name.split()[0],
                    type=_clean(cells[3].get_text()),
                    size=_clean(cells[4].get_text()) if len(cells) > 4 else "",
                    href=link.get("href", "") if link else "",
                )
            )
    for span in soup.find_all("span", class_="companyName"):
        text = _clean(span.get_text(" "))
        cik_match = re.search(r"\b(\d{10})\b", text)
        role_match = re.search(r"\((Subject|Filer|Filed by|Reporting|Issuer)\)", text, re.I)
        if cik_match:
            page.companies.append(
                {
                    "name": _clean(text.split("(")[0]),
                    "cik": int(cik_match.group(1)),
                    "role": role_match.group(1).lower() if role_match else "",
                }
            )
    for head in soup.find_all("div", class_="infoHead"):
        if _clean(head.get_text()).lower() == "period of report":
            info = head.find_next_sibling("div", class_="info")
            if info:
                page.period_of_report = _clean(info.get_text())
    return page


def _base_form(form_type: str) -> str:
    return form_type.upper().removesuffix("/A")


def choose_documents(form_type: str, documents: list[IndexDocument]) -> list[IndexDocument]:
    """Pick the documents a form needs, by the index's Type column."""
    form = form_type.upper()
    base = _base_form(form)
    chosen: list[IndexDocument] = []

    def is_main(d: IndexDocument) -> bool:
        t = d.type.upper()
        return t in (form, base) or _base_form(t) == base

    for d in documents:
        if re.search(r"/xsl[^/]+/", d.href):  # rendered view of an XML document, not a file
            continue
        if d.document.lower().endswith(".pdf"):  # courtesy copies; the HTML is the filing
            continue
        t = d.type.upper()
        name = d.document.lower()
        if form in FORMS_10K and (is_main(d) or t.startswith("EX-21")):
            chosen.append(d)
        elif form in FORMS_PROXY and is_main(d):
            chosen.append(d)
        elif form in FORMS_SCHEDULE13 and (
            is_main(d) or (name.endswith(".xml") and not t.startswith("EX-101"))
        ):
            chosen.append(d)

    if not chosen:  # old filings: fall back to the complete submission text file
        chosen = [d for d in documents if "complete submission" in d.description.lower()][:1]

    seen: set[str] = set()
    unique = []
    for d in chosen:
        if d.document not in seen:
            seen.add(d.document)
            unique.append(d)
    return unique


def _document_url(folder: str, doc: IndexDocument) -> str:
    """Prefer the archive href (handles sub-folders like xsl*/); unwrap /ix?doc= links."""
    href = doc.href
    if href.startswith("/ix?doc="):
        href = href[len("/ix?doc=") :]
    if href.startswith("/Archives/"):
        return "https://www.sec.gov" + href
    return folder + doc.document


@dataclass
class Fetched:
    """What fetch_filing found. No database work happens while fetching."""

    status: str  # 'downloaded' | 'skipped'
    notes: dict[str, Any]
    cik: int  # the CIK the filing is stored under (a 13D/13G's subject company)
    raw_dir: str | None = None
    report_date: Any = None
    error: str | None = None


def fetch_filing(client: SecClient, filing: Any, tracked: set[int], raw_root: Path) -> Fetched:
    """Network and disk part of a download: read the index page, pick and save documents.
    Safe to run in worker threads (each filing has its own folder)."""
    accession = filing.accession_no
    cik = int(filing.cik)
    index_html = client.get_text(index_page_url(cik, accession))
    page = parse_index_page(index_html)
    notes: dict[str, Any] = {}

    if filing.form_type in FORMS_SCHEDULE13:
        subject = page.cik_with_role("subject")
        filers = [c["cik"] for c in page.companies if c["role"] in ("filed by", "filer")]
        notes.update(subject_cik=subject, filer_ciks=filers)
        if subject is not None and subject != cik:
            if subject not in tracked:
                return Fetched(
                    "skipped", notes, cik,
                    error=f"filed by CIK {cik} about CIK {subject}, which is not tracked",
                )
            cik = subject  # key the filing on the issuer it is about

    report_date = None
    if page.period_of_report and filing.report_date is None:
        report_date = parse_date(page.period_of_report)

    docs = choose_documents(filing.form_type, page.documents)
    if not docs:
        raise SecError("no usable document in filing index")

    target = raw_root / str(cik) / accession
    target.mkdir(parents=True, exist_ok=True)
    (target / "index.htm").write_text(index_html, encoding="utf-8")
    folder = filing_folder_url(cik, accession)
    manifest_docs = []
    for d in docs:
        content = client.get_bytes(_document_url(folder, d))
        save_document(target, d.document, content or b"")
        manifest_docs.append({"file": d.document, "type": d.type, "description": d.description})

    if filing.form_type in FORMS_10K:
        notes["has_ex21"] = any(d["type"].upper().startswith("EX-21") for d in manifest_docs)
    manifest = {
        "accession_no": accession,
        "cik": cik,
        "form_type": filing.form_type,
        "documents": manifest_docs,
        "companies": page.companies,
    }
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return Fetched("downloaded", notes, cik, raw_dir=str(target), report_date=report_date)


def apply_fetched(conn: Connection, filing: Any, result: Fetched) -> str:
    """Database part of a download: one short write per filing."""
    values: dict[str, Any] = {}
    if result.cik != int(filing.cik):
        values["cik"] = result.cik
    if result.report_date is not None:
        values["report_date"] = result.report_date
    if values:
        conn.execute(
            update(db.filings).where(db.filings.c.accession_no == filing.accession_no).values(**values)
        )
    db.set_filing_status(
        conn, filing.accession_no, result.status, error=result.error, raw_dir=result.raw_dir,
        notes=result.notes,
    )
    return result.status


def _tracked(conn: Connection) -> set[int]:
    return set(conn.execute(select(db.companies.c.cik).where(db.companies.c.tracked == 1)).scalars())


def download_filing(conn: Connection, client: SecClient, filing: Any, raw_root: Path) -> str:
    """Download one filing. Returns the new status ('downloaded' or 'skipped')."""
    return apply_fetched(conn, filing, fetch_filing(client, filing, _tracked(conn), raw_root))


def download_pending(
    engine: Engine, client: SecClient, limit: int | None = None, workers: int | None = None
) -> dict[str, int]:
    """Download every `new` filing (oldest first).

    `workers` threads fetch in parallel (default SEC_DOWNLOAD_WORKERS, 4). Requests wait
    for the network more than for the rate limit, so this is ~3x faster while the shared
    rate limiter still keeps the total under SEC_REQUESTS_PER_SECOND. All database writes
    happen here, on one thread, one short transaction per filing."""
    raw_root = Path(get_settings().raw_dir)
    workers = workers or getattr(get_settings(), "download_workers", 4) or 1  # tests pass a stub
    with engine.connect() as conn:
        q = select(db.filings).where(db.filings.c.status == "new").order_by(
            db.filings.c.filing_date, db.filings.c.accession_no
        )
        if limit:
            q = q.limit(limit)
        pending = conn.execute(q).all()
        tracked = _tracked(conn)
    totals: dict[str, int] = {"downloaded": 0, "skipped": 0, "failed": 0}

    def record(filing: Any, outcome: Fetched | BaseException) -> None:
        if isinstance(outcome, Fetched):
            with engine.begin() as conn:
                status = apply_fetched(conn, filing, outcome)
        else:
            log.error("download %s failed: %s", filing.accession_no, outcome)
            attempts = int(json.loads(filing.notes or "{}").get("download_attempts", 0)) + 1
            with engine.begin() as conn:
                db.set_filing_status(
                    conn, filing.accession_no, "failed", error=f"download: {outcome}"[:1000],
                    notes={"download_attempts": attempts},
                )
            status = "failed"
        totals[status] += 1
        log.info("%s %s %s -> %s", filing.cik, filing.form_type, filing.accession_no, status)

    def fetch(filing: Any) -> Fetched | BaseException:
        try:
            return fetch_filing(client, filing, tracked, raw_root)
        except (SecError, OSError, ValueError) as exc:
            return exc

    if workers <= 1:
        for filing in pending:
            record(filing, fetch(filing))
        return totals
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for filing, outcome in zip(pending, pool.map(fetch, pending)):
            record(filing, outcome)  # results arrive in order; writes stay on this thread
    return totals


def save_document(target: Path, name: str, content: bytes) -> None:
    """Save a downloaded document gzip-compressed as `name.gz` (HTML shrinks ~85%).
    The manifest keeps the original name; read_document finds either form."""
    with gzip.open(target / f"{name}.gz", "wb", compresslevel=6) as fh:
        fh.write(content)


def read_document(raw_dir: str, name: str) -> bytes:
    """Bytes of a saved document, whether stored plain (older downloads) or gzipped."""
    path = Path(raw_dir) / name
    if path.exists():
        return path.read_bytes()
    with gzip.open(path.with_name(path.name + ".gz"), "rb") as fh:
        return fh.read()


def manifest_of(raw_dir: str) -> dict[str, Any]:
    return json.loads((Path(raw_dir) / "manifest.json").read_text(encoding="utf-8"))


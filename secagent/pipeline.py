"""Extraction stage: turn downloaded filings into database rows."""

from __future__ import annotations

import difflib
import logging
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, case, select
from sqlalchemy.engine import Connection

from secagent import db
from secagent.config import FORMS_10K, FORMS_PROXY, FORMS_SCHEDULE13, get_settings
from secagent.download import manifest_of, read_document
from secagent.extract.exhibit21 import parse_exhibit21
from secagent.extract.html_text import html_to_text
from secagent.extract.item12 import find_item12
from secagent.extract.proxy import CheckResult, check_result, find_ownership_section
from secagent.llm import (
    LLMError,
    LLMUnavailable,
    OwnershipLLM,
    make_provider,
    models_for,
    validate_output,
)
from secagent.extract.schedule13 import (
    Schedule13,
    is_schedule13_xml,
    parse_schedule13_text,
    parse_schedule13_xml,
)
from secagent.names import looks_like_institution, normalize_name

log = logging.getLogger(__name__)

PARSER_VERSION = "5"
WAITING_FOR_KEY = "waiting for LLM credentials (e.g. ANTHROPIC_API_KEY)"
MIN_CONFIDENCE = 0.7
CROSSCHECK_DAYS = 548  # ~18 months
CROSSCHECK_MAX_GAP = 2.0  # percentage points
CROSSCHECK_CONFIDENCE = 0.6


def _read(raw_dir: str, file: str) -> str:
    return read_document(raw_dir, file).decode("utf-8", errors="replace")


def fiscal_year(filing: Any) -> int | None:
    if filing.report_date is not None:
        return filing.report_date.year
    if filing.filing_date is not None:
        return filing.filing_date.year - 1
    return None


# ---------------------------------------------------------------- LLM ownership tables


@dataclass
class LLMRun:
    result: dict[str, Any] | None
    check: CheckResult
    model: str | None
    attempts: list[dict[str, Any]]
    method: str = "llm"


class OwnershipExtractor:
    """Cheap model first; the fallback model when the checks score under MIN_CONFIDENCE.
    Works with any provider that meets secagent.llm.base.OwnershipLLM."""

    def __init__(self, provider: OwnershipLLM, model: str, fallback_model: str | None) -> None:
        self.provider = provider
        self.model = model
        self.fallback_model = fallback_model

    def _attempt(self, model: str, text: str, company: str | None, is_fallback: bool) -> tuple[dict | None, CheckResult, dict]:
        def failed(problem: str) -> tuple[None, CheckResult, dict]:
            return None, CheckResult(0.0, [f"{model}: {problem}"[:300]]), {"model": model, "error": problem[:300]}

        try:
            raw = self.provider.extract(text, model, company, is_fallback=is_fallback)
        except LLMUnavailable:
            raise
        except (LLMError, ValueError) as exc:
            return failed(f"{type(exc).__name__}: {exc}")
        result, problems = validate_output(raw)
        if result is None:
            return failed("; ".join(problems))
        check = check_result(result)
        if problems:  # rows dropped or reader warnings: never trust the result fully
            # below MIN_CONFIDENCE, so a warning always means review
            check = CheckResult(round(max(min(check.confidence - 0.3, 0.6), 0.0), 2), check.problems + problems)
        return result, check, {"model": model, "confidence": check.confidence, "rows": len(result["rows"])}

    def run(self, text: str, company: str | None) -> LLMRun:
        result, check, info = self._attempt(self.model, text, company, is_fallback=False)
        attempts, best = [info], (result, check, self.model)
        if check.confidence < MIN_CONFIDENCE and self.fallback_model and self.fallback_model != self.model:
            r2, c2, info2 = self._attempt(self.fallback_model, text, company, is_fallback=True)
            attempts.append(info2)
            if c2.confidence > check.confidence:
                best = (r2, c2, self.fallback_model)
        method = getattr(self.provider, "method", "llm")
        return LLMRun(result=best[0], check=best[1], model=best[2], attempts=attempts, method=method)


def make_llm() -> OwnershipExtractor | None:
    """The configured provider (LLM_PROVIDER), or None when its credentials are missing."""
    settings = get_settings()
    provider = make_provider(settings)
    if provider is None:
        return None
    model, fallback = models_for(settings)
    return OwnershipExtractor(provider, model, fallback)


def _parse_iso(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def crosscheck_with_schedule13(conn: Connection, issuer_cik: int, filed: date | None, rows: list[dict[str, Any]]) -> list[str]:
    """Compare each 5% holder row with the owner's own 13D/13G from the prior ~18 months.
    Lowers the row's confidence when the percents differ by more than 2 points."""
    notes: list[str] = []
    if filed is None:
        return notes
    p = db.ownership_positions.c
    for row in rows:
        if row["role"] != "holder_5pct" or row.get("percent") is None:
            continue
        own = conn.execute(
            select(p.percent, p.as_of_date, p.source_accession)
            .where(
                p.issuer_cik == issuer_cik,
                p.owner_id == row["owner_id"],
                p.role == "reporting_person",
                p.percent.is_not(None),
                p.as_of_date <= filed,
                p.as_of_date >= filed - timedelta(days=CROSSCHECK_DAYS),
            )
            .order_by(p.as_of_date.desc())
            .limit(1)
        ).first()
        if own is None:
            continue
        gap = abs(own.percent - row["percent"])
        if gap > CROSSCHECK_MAX_GAP:
            row["confidence"] = min(row["confidence"], CROSSCHECK_CONFIDENCE)
            notes.append(
                f"{row['_name']}: table says {row['percent']}%, own 13D/13G {own.source_accession} "
                f"({own.as_of_date}) says {own.percent}%"
            )
    return notes


def save_llm_rows(conn: Connection, filing: Any, run: LLMRun) -> tuple[str, str | None, dict[str, Any]]:
    """Store an LLM result as ownership rows. Returns (status, error, notes)."""
    notes: dict[str, Any] = {
        "llm_attempts": run.attempts,
        "llm_model": run.model,
        "confidence": run.check.confidence,
        "problems": run.check.problems,
    }
    if run.result is None or run.check.confidence == 0.0:
        db.replace_positions(conn, filing.accession_no, [])
        return "failed", "; ".join(run.check.problems) or "no rows extracted", notes
    as_of = _parse_iso(run.result.get("as_of_date"))
    if as_of is None:
        as_of = filing.filing_date
        notes["as_of_from_filing_date"] = True
    rows: list[dict[str, Any]] = []
    for r in run.result["rows"]:
        name = r["owner_name"].strip()
        owner_id = db.get_or_create_owner(
            conn, display_name=name, norm_name=normalize_name(name) or name.lower(), owner_type=r["owner_type"]
        )
        under = bool(r.get("under_1pct"))
        rows.append(
            {
                "_name": name,
                "issuer_cik": filing.cik,
                "owner_id": owner_id,
                "role": r["role"],
                "share_class": r.get("share_class"),
                "shares": r.get("shares"),
                "percent": None if under else r.get("percent"),
                "under_1pct": int(under),
                "as_of_date": as_of,
                "footnote": r.get("footnote"),
                "source_form": filing.form_type,
                "method": run.method,
                "confidence": run.check.confidence,
            }
        )
    cross = crosscheck_with_schedule13(conn, filing.cik, filing.filing_date, rows)
    if cross:
        notes["crosscheck"] = cross
    for r in rows:
        r.pop("_name")
    db.replace_positions(conn, filing.accession_no, rows)
    notes["rows"] = len(rows)
    if run.check.confidence < MIN_CONFIDENCE:
        return "review", "; ".join(run.check.problems), notes
    return "extracted", None, notes


def _company_name(conn: Connection, cik: int) -> str | None:
    return conn.execute(select(db.companies.c.name).where(db.companies.c.cik == cik)).scalar_one_or_none()


def extract_proxy(conn: Connection, filing: Any, llm: OwnershipExtractor | None) -> tuple[str, str | None, dict[str, Any]]:
    manifest = manifest_of(filing.raw_dir)
    main = [d for d in manifest["documents"] if d["type"].upper() in FORMS_PROXY] or manifest["documents"][:1]
    section = find_ownership_section(html_to_text(_read(filing.raw_dir, main[0]["file"])))
    if section is None:
        db.replace_positions(conn, filing.accession_no, [])
        return "review", "beneficial ownership section not found", {}
    if llm is None:
        return "downloaded", WAITING_FOR_KEY, {"section_chars": len(section.text)}
    status, error, notes = save_llm_rows(conn, filing, llm.run(section.text, _company_name(conn, filing.cik)))
    notes.update(section_chars=len(section.text), section_score=section.score)
    return status, error, notes


def extract_10k(conn: Connection, filing: Any, llm: OwnershipExtractor | None = None) -> tuple[str, str | None, dict[str, Any]]:
    """Exhibit 21 subsidiaries + Item 12 check. Returns (status, error, notes)."""
    manifest = manifest_of(filing.raw_dir)
    parent_name = conn.execute(
        select(db.companies.c.name).where(db.companies.c.cik == filing.cik)
    ).scalar_one_or_none()
    notes: dict[str, Any] = {}
    status, error = "extracted", None

    ex21_docs = [d for d in manifest["documents"] if d["type"].upper().startswith("EX-21")]
    year = fiscal_year(filing)
    rows: list[dict[str, Any]] = []
    for doc in ex21_docs:
        for sub in parse_exhibit21(_read(filing.raw_dir, doc["file"]), parent_name):
            rows.append(
                {
                    "parent_cik": filing.cik,
                    "name": sub["name"],
                    "norm_name": normalize_name(sub["name"]),
                    "jurisdiction": sub["jurisdiction"],
                    "percent_owned": sub["percent_owned"],
                    "fiscal_year": year,
                }
            )
    saved = db.replace_subsidiaries(conn, filing.accession_no, rows)
    notes.update(has_ex21=bool(ex21_docs), subsidiaries=saved)
    if ex21_docs and saved == 0:
        status, error = "review", "Exhibit 21 present but no subsidiaries were read"

    main = [d for d in manifest["documents"] if d["type"].upper() in FORMS_10K]
    item12 = find_item12(html_to_text(_read(filing.raw_dir, main[0]["file"]))) if main else None
    if item12 is None:
        notes["item12_found"] = False
    else:
        notes.update(
            item12_found=True,
            item12_incorporated_by_reference=item12.incorporated_by_reference,
            item12_has_table=item12.has_table,
        )
        if item12.has_table:
            if llm is None:
                return "downloaded", WAITING_FOR_KEY, notes
            st, err, llm_notes = save_llm_rows(
                conn, filing, llm.run(item12.text, _company_name(conn, filing.cik))
            )
            notes.update({f"item12_{k}": v for k, v in llm_notes.items()})
            if st != "extracted" and status == "extracted":
                status, error = st, f"Item 12: {err}"
    return status, error, notes


def same_company(a: str, b: str) -> bool:
    """Loose match of two spellings of a company name ('Walt Disney Co/The' ~ 'Walt Disney Co')."""
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return True
    return na == nb or na.startswith(nb) or nb.startswith(na) or (
        difflib.SequenceMatcher(None, na, nb).ratio() >= 0.85
    )


def _parse_schedule13_docs(raw_dir: str, manifest: dict[str, Any]) -> tuple[Schedule13, str]:
    docs = manifest["documents"]
    for d in docs:
        if d["file"].lower().endswith(".xml"):
            raw = read_document(raw_dir, d["file"])
            if is_schedule13_xml(raw):
                return parse_schedule13_xml(raw), "xml"
    main = [d for d in docs if not d["file"].lower().endswith(".xml")]
    if not main:
        raise ValueError("no Schedule 13D/13G document in the download")
    return parse_schedule13_text(_read(raw_dir, main[0]["file"])), "text"


def _owner_type(type_code: str | None, name: str) -> str:
    if type_code:
        return "person" if type_code.upper() == "IN" else "institution"
    return "institution" if looks_like_institution(name) else "person"


def extract_schedule13(conn: Connection, filing: Any) -> tuple[str, str | None, dict[str, Any]]:
    """One ownership row per reporting person. Returns (status, error, notes)."""
    parsed, method = _parse_schedule13_docs(filing.raw_dir, manifest_of(filing.raw_dir))
    notes: dict[str, Any] = {"method": method, "reporting_persons": len(parsed.persons)}
    company = conn.execute(
        select(db.companies.c.name).where(db.companies.c.cik == filing.cik)
    ).scalar_one_or_none()

    if parsed.issuer_cik is not None and parsed.issuer_cik != filing.cik:
        db.replace_positions(conn, filing.accession_no, [])
        return "review", f"document is about CIK {parsed.issuer_cik}, filing is keyed to {filing.cik}", notes
    if method == "text" and parsed.issuer_name and company and not same_company(parsed.issuer_name, company):
        db.replace_positions(conn, filing.accession_no, [])
        notes["issuer_in_document"] = parsed.issuer_name
        return "review", f"document names issuer {parsed.issuer_name!r}, filing is keyed to {company!r}", notes
    if not parsed.persons:
        db.replace_positions(conn, filing.accession_no, [])
        return "review", "no reporting persons were read", notes

    as_of = parsed.event_date
    if as_of is None:
        as_of = filing.filing_date
        notes["as_of_from_filing_date"] = True
    rows = []
    for person in parsed.persons:
        owner_id = db.get_or_create_owner(
            conn,
            display_name=person.name,
            norm_name=normalize_name(person.name) or person.name.lower(),
            owner_type=_owner_type(person.type, person.name),
            owner_cik=person.cik,
        )
        rows.append(
            {
                "issuer_cik": filing.cik,
                "owner_id": owner_id,
                "role": "reporting_person",
                "share_class": parsed.share_class,
                "shares": person.shares,
                "percent": person.percent,
                "under_1pct": 0,
                "as_of_date": as_of,
                "source_form": filing.form_type,
                "method": method,
                "confidence": 1.0 if method == "xml" else 0.8,
            }
        )
    db.replace_positions(conn, filing.accession_no, rows)
    return "extracted", None, notes


def extract_filing(conn: Connection, filing: Any, llm: OwnershipExtractor | None = None) -> str:
    """Extract one filing inside the caller's transaction. Returns the new status."""
    if filing.form_type in FORMS_10K:
        status, error, notes = extract_10k(conn, filing, llm)
    elif filing.form_type in FORMS_SCHEDULE13:
        status, error, notes = extract_schedule13(conn, filing)
    elif filing.form_type in FORMS_PROXY:
        status, error, notes = extract_proxy(conn, filing, llm)
    else:
        status, error, notes = "skipped", f"no extractor for {filing.form_type}", {}
    db.set_filing_status(
        conn, filing.accession_no, status, error=error, notes=notes, parser_version=PARSER_VERSION
    )
    return status


def extract_pending(
    engine: Engine,
    limit: int | None = None,
    retry_failed: bool = False,
    llm: OwnershipExtractor | None | str = "auto",
) -> dict[str, int]:
    """Extract `downloaded` filings (and `failed` ones if asked): 13D/13G first, proxies last.

    llm="auto" builds the Claude client from settings (None if no API key)."""
    if llm == "auto":
        llm = make_llm()
    f = db.filings.c
    statuses = ["downloaded", "failed"] if retry_failed else ["downloaded"]
    order = case(
        (f.form_type.in_(sorted(FORMS_SCHEDULE13)), 0),
        (f.form_type.in_(sorted(FORMS_PROXY)), 2),
        else_=1,
    )
    with engine.connect() as conn:
        q = (
            select(db.filings)
            .where(f.status.in_(statuses), f.raw_dir.is_not(None))
            .order_by(order, f.filing_date, f.accession_no)
        )
        pending = conn.execute(q).all()
    totals: dict[str, int] = {}
    done = 0
    for filing in pending:
        if limit is not None and done >= limit:
            break
        try:
            with engine.begin() as conn:
                status = extract_filing(conn, filing, llm)  # type: ignore[arg-type]
        except LLMUnavailable as exc:
            log.error("stopping LLM extraction: %s", exc)
            llm = None
            with engine.begin() as conn:
                db.set_filing_status(conn, filing.accession_no, "downloaded", error=str(exc)[:1000])
            status = "downloaded"
        except Exception as exc:  # one bad filing must not stop the run
            log.exception("extract %s failed", filing.accession_no)
            with engine.begin() as conn:
                db.set_filing_status(
                    conn, filing.accession_no, "failed", error=f"{type(exc).__name__}: {exc}"[:1000]
                )
            status = "failed"
        done += 1
        totals[status] = totals.get(status, 0) + 1
        log.info("%s %s %s -> %s", filing.cik, filing.form_type, filing.accession_no, status)
    return totals

"""Database tables (SQLAlchemy Core, portable SQLite/PostgreSQL) and helpers."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Engine,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    delete,
    event,
    insert,
    select,
    update,
)
from sqlalchemy.engine import Connection
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import IntegrityError

from secagent.config import get_settings

FILING_STATUSES = frozenset({"new", "downloaded", "extracted", "review", "failed", "skipped"})
ROLES = frozenset(
    {
        "holder_5pct",
        "director",
        "officer",
        "director_or_officer",
        "director_and_officer",
        "all_directors_officers_group",
        "reporting_person",
    }
)
OWNER_TYPES = frozenset({"person", "institution", "group"})
METHODS = frozenset({"xml", "text", "llm"})

metadata = MetaData()

companies = Table(
    "companies",
    metadata,
    Column("cik", BigInteger, primary_key=True, autoincrement=False),
    Column("ticker", String(20), index=True),
    Column("name", String(300), nullable=False),
    Column("state_of_inc", String(50)),
    Column("fiscal_year_end", String(4)),
    Column("tracked", Integer, nullable=False, server_default="1"),
    Column("last_checked", DateTime(timezone=True)),
)

filings = Table(
    "filings",
    metadata,
    Column("accession_no", String(25), primary_key=True),
    Column("cik", BigInteger, ForeignKey("companies.cik"), nullable=False, index=True),
    Column("form_type", String(30), nullable=False, index=True),
    Column("filing_date", Date),
    Column("report_date", Date),
    Column("primary_document", String(300)),
    Column("raw_dir", String(500)),
    Column("status", String(20), nullable=False, server_default="new", index=True),
    Column("error", Text),
    Column("notes", Text),
    Column("parser_version", String(20)),
    Column("updated_at", DateTime(timezone=True)),
)

owners = Table(
    "owners",
    metadata,
    Column("owner_id", Integer, primary_key=True, autoincrement=True),
    Column("display_name", String(500), nullable=False),
    Column("norm_name", String(500), nullable=False, unique=True),
    Column("owner_type", String(20)),
    Column("owner_cik", BigInteger),
)

ownership_positions = Table(
    "ownership_positions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("issuer_cik", BigInteger, ForeignKey("companies.cik"), nullable=False, index=True),
    Column("owner_id", Integer, ForeignKey("owners.owner_id"), nullable=False, index=True),
    Column("role", String(40), nullable=False),
    Column("share_class", String(200)),
    Column("shares", Numeric(24, 4, asdecimal=False)),
    Column("percent", Float),
    Column("under_1pct", Integer, nullable=False, server_default="0"),
    Column("as_of_date", Date),
    Column("footnote", Text),
    Column("source_form", String(30)),
    Column(
        "source_accession",
        String(25),
        ForeignKey("filings.accession_no"),
        nullable=False,
        index=True,
    ),
    Column("method", String(10)),
    Column("confidence", Float),
)

subsidiaries = Table(
    "subsidiaries",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("parent_cik", BigInteger, ForeignKey("companies.cik"), nullable=False, index=True),
    Column("name", String(500), nullable=False),
    Column("norm_name", String(500), nullable=False, index=True),
    Column("jurisdiction", String(200), nullable=False, server_default=""),
    Column("percent_owned", Float),
    Column("fiscal_year", Integer),
    Column(
        "source_accession",
        String(25),
        ForeignKey("filings.accession_no"),
        nullable=False,
        index=True,
    ),
    UniqueConstraint("source_accession", "norm_name", "jurisdiction", name="uq_subsidiary_source"),
)


# ---------------------------------------------------------------- engine


def _enable_sqlite_fks(dbapi_conn: Any, _record: Any) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


def make_engine(database_url: str | None = None) -> Engine:
    """Create an engine; for a file-based SQLite URL, create its folder first."""
    url = make_url(database_url or get_settings().database_url)
    if url.get_backend_name() == "sqlite":
        if url.database and url.database != ":memory:":
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url)
        event.listen(engine, "connect", _enable_sqlite_fks)
        return engine
    return create_engine(url, pool_pre_ping=True)


def init_db(engine: Engine) -> None:
    metadata.create_all(engine)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- helpers


def add_filing_if_new(
    conn: Connection,
    accession_no: str,
    cik: int,
    form_type: str,
    filing_date: date | None = None,
    report_date: date | None = None,
    primary_document: str | None = None,
) -> bool:
    """Insert a filing with status 'new'. Returns False if it was already known."""
    exists = conn.execute(
        select(filings.c.accession_no).where(filings.c.accession_no == accession_no)
    ).first()
    if exists:
        return False
    try:
        with conn.begin_nested():
            conn.execute(
                insert(filings).values(
                    accession_no=accession_no,
                    cik=cik,
                    form_type=form_type,
                    filing_date=filing_date,
                    report_date=report_date,
                    primary_document=primary_document,
                    status="new",
                    updated_at=_now(),
                )
            )
    except IntegrityError:
        return False
    return True


def set_filing_status(
    conn: Connection,
    accession_no: str,
    status: str,
    error: str | None = None,
    notes: Mapping[str, Any] | None = None,
    raw_dir: str | None = None,
    parser_version: str | None = None,
) -> None:
    """Move a filing to a new status. Error is cleared unless given; notes are merged."""
    if status not in FILING_STATUSES:
        raise ValueError(f"unknown status {status!r}")
    values: dict[str, Any] = {"status": status, "error": error, "updated_at": _now()}
    if raw_dir is not None:
        values["raw_dir"] = raw_dir
    if parser_version is not None:
        values["parser_version"] = parser_version
    if notes is not None:
        current = conn.execute(
            select(filings.c.notes).where(filings.c.accession_no == accession_no)
        ).scalar_one_or_none()
        merged = json.loads(current) if current else {}
        merged.update(notes)
        values["notes"] = json.dumps(merged, sort_keys=True, default=str)
    result = conn.execute(
        update(filings).where(filings.c.accession_no == accession_no).values(**values)
    )
    if result.rowcount == 0:
        raise KeyError(f"no filing {accession_no}")


def get_or_create_owner(
    conn: Connection,
    display_name: str,
    norm_name: str,
    owner_type: str | None = None,
    owner_cik: int | None = None,
) -> int:
    """Return the owner_id for norm_name, creating the owner if needed.

    Fills in owner_type / owner_cik on an existing owner when they were unknown.
    """
    if not norm_name:
        raise ValueError("norm_name must not be empty")
    if owner_type is not None and owner_type not in OWNER_TYPES:
        raise ValueError(f"unknown owner_type {owner_type!r}")
    row = conn.execute(
        select(owners.c.owner_id, owners.c.owner_type, owners.c.owner_cik).where(
            owners.c.norm_name == norm_name
        )
    ).first()
    if row is None:
        try:
            with conn.begin_nested():
                return int(
                    conn.execute(
                        insert(owners).values(
                            display_name=display_name,
                            norm_name=norm_name,
                            owner_type=owner_type,
                            owner_cik=owner_cik,
                        )
                    ).inserted_primary_key[0]
                )
        except IntegrityError:  # created concurrently
            row = conn.execute(
                select(owners.c.owner_id, owners.c.owner_type, owners.c.owner_cik).where(
                    owners.c.norm_name == norm_name
                )
            ).one()
    fill: dict[str, Any] = {}
    if row.owner_type is None and owner_type is not None:
        fill["owner_type"] = owner_type
    if row.owner_cik is None and owner_cik is not None:
        fill["owner_cik"] = owner_cik
    if fill:
        conn.execute(update(owners).where(owners.c.owner_id == row.owner_id).values(**fill))
    return int(row.owner_id)


def _full_rows(table: Table, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give every row the same keys (bulk insert needs that); unknown keys are an error."""
    cols = [c.name for c in table.columns if not c.primary_key]
    for r in rows:
        extra = set(r) - set(cols)
        if extra:
            raise ValueError(f"unknown {table.name} columns: {sorted(extra)}")
    return [{c: r.get(c) for c in cols} for r in rows]


def replace_positions(
    conn: Connection, source_accession: str, rows: Iterable[Mapping[str, Any]]
) -> int:
    """Replace every ownership row from one filing. Returns the number inserted."""
    rows = [dict(r, source_accession=source_accession) for r in rows]
    for r in rows:
        if r.get("role") not in ROLES:
            raise ValueError(f"unknown role {r.get('role')!r}")
        if r.get("method") is not None and r["method"] not in METHODS:
            raise ValueError(f"unknown method {r['method']!r}")
        r["under_1pct"] = int(bool(r.get("under_1pct", 0)))
    rows = _full_rows(ownership_positions, rows)
    conn.execute(
        delete(ownership_positions).where(ownership_positions.c.source_accession == source_accession)
    )
    if rows:
        conn.execute(insert(ownership_positions), rows)
    return len(rows)


def replace_subsidiaries(
    conn: Connection, source_accession: str, rows: Iterable[Mapping[str, Any]]
) -> int:
    """Replace every subsidiary row from one filing, dropping in-batch duplicates."""
    seen: set[tuple[str, str]] = set()
    clean: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r, source_accession=source_accession)
        d["jurisdiction"] = d.get("jurisdiction") or ""
        key = (d["norm_name"], d["jurisdiction"])
        if key in seen:
            continue
        seen.add(key)
        clean.append(d)
    clean = _full_rows(subsidiaries, clean)
    conn.execute(delete(subsidiaries).where(subsidiaries.c.source_accession == source_accession))
    if clean:
        conn.execute(insert(subsidiaries), clean)
    return len(clean)


def table_counts(conn: Connection) -> dict[str, int]:
    from sqlalchemy import func

    return {
        t.name: int(conn.execute(select(func.count()).select_from(t)).scalar_one())
        for t in metadata.sorted_tables
    }

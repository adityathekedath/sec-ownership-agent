"""Milestone 4: Schedule 13D / 13G parsing and extraction."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from secagent import db, pipeline
from secagent.extract.schedule13 import parse_any_date, parse_schedule13_text, parse_schedule13_xml

FIX = Path(__file__).parent / "fixtures"


def raw(name: str) -> bytes:
    return (FIX / name).read_bytes()


def text(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8", errors="replace")


# ------------------------------------------------------------------ XML


def test_13g_xml_two_persons_skips_signature():
    r = parse_schedule13_xml(raw("13g_two_persons.xml"))
    assert r.issuer_cik == 1 and r.share_class == "Class A Common Stock"
    assert r.event_date == date(2025, 9, 30)
    assert [(p.name, p.shares, p.percent, p.type) for p in r.persons] == [
        ("Example Capital Management LLC", 1_500_000, 6.2, "IA"),
        ("Jane Q. Example", 1_500_000, 6.2, "IN"),
    ]


def test_13d_xml_real_walmart():
    """Real 13D: tags differ from 13G (aggregateAmountOwned, percentOfClass, dateOfEvent)."""
    r = parse_schedule13_xml(raw("13d_real_walmart.xml"))
    assert r.issuer_cik == 104169 and r.event_date == date(2024, 12, 18)
    assert [(p.name, p.shares, p.percent, p.cik) for p in r.persons] == [
        ("Walton Enterprises, LLC", 3_606_663_095, 44.9, 1535243),
        ("Walton Family Holdings Trust", 603_989_702, 7.52, None),
    ]


def test_13g_xml_real_four_persons_not_signatures():
    r = parse_schedule13_xml(raw("13g_real_walmart_4persons.xml"))
    assert len(r.persons) == 4  # 4 more names sit in the signature block
    assert r.persons[0].name == "WALTON S ROBSON" and r.persons[0].shares == 7_029_557
    assert r.persons[0].percent == 0.09 and r.persons[0].type == "IN"
    assert all(p.shares is not None and p.percent is not None for p in r.persons)


# ------------------------------------------------------------------ old text / HTML


def test_text_vanguard_html():
    r = parse_schedule13_text(text("sc13g_real_vanguard.htm"))
    assert r.issuer_name == "Apple Inc." and r.share_class == "Common Stock"
    assert r.event_date == date(2022, 12, 30)
    assert [(p.name, p.shares, p.percent, p.type) for p in r.persons] == [
        ("The Vanguard Group", 1_278_250_538, 8.04, "IA")  # EIN '- 23-1945930' stripped
    ]


def test_text_state_street_aggregated_spelling():
    r = parse_schedule13_text(text("sc13g_real_statestreet.txt"))
    assert r.event_date == date(2023, 12, 31) and r.issuer_name == "PFIZER INC"
    assert [(p.name, p.shares, p.percent, p.type) for p in r.persons] == [
        ("STATE STREET CORPORATION", 287_875_814, 5.10, "HC")
    ]


def test_text_fmr_compact_item_layout():
    r = parse_schedule13_text(text("sc13g_real_fmr.txt"))
    assert [(p.name, p.shares, p.percent, p.type) for p in r.persons] == [
        ("FMR LLC", 998_190_803, 4.069, "HC"),
        ("Abigail P. Johnson", 998_190_803, 4.069, "IN"),
    ]
    assert r.event_date is None  # no event-date label in this layout


@pytest.mark.parametrize(
    "value,expected",
    [("12/31/2024", date(2024, 12, 31)), ("December 30, 2022", date(2022, 12, 30)),
     ("Dec. 31, 2023", date(2023, 12, 31)), ("2025-03-31", date(2025, 3, 31)), ("soon", None)],
)
def test_parse_any_date(value, expected):
    assert parse_any_date(value) == expected


def test_same_company():
    assert pipeline.same_company("Walt Disney Co/The", "Walt Disney Co")
    assert pipeline.same_company("EXXON MOBIL CORPORATION", "EXXON MOBIL CORP")
    assert not pipeline.same_company("Imperial Oil Limited", "EXXON MOBIL CORP")


# ------------------------------------------------------------------ pipeline


@pytest.fixture
def engine():
    e = db.make_engine("sqlite://")
    db.init_db(e)
    return e


def _add(engine, tmp_path, acc, cik, name, form, files: dict[str, str]):
    folder = tmp_path / acc
    folder.mkdir()
    docs = []
    for fname, fixture in files.items():
        (folder / fname).write_bytes(raw(fixture))
        docs.append({"file": fname, "type": form, "description": form})
    (folder / "manifest.json").write_text(json.dumps({"documents": docs}))
    with engine.begin() as conn:
        if not conn.execute(select(db.companies.c.cik).where(db.companies.c.cik == cik)).first():
            conn.execute(db.companies.insert().values(cik=cik, name=name))
        db.add_filing_if_new(conn, acc, cik, form, date(2025, 2, 13))
        db.set_filing_status(conn, acc, "downloaded", raw_dir=str(folder))


def _positions(engine):
    with engine.connect() as conn:
        return conn.execute(
            select(db.ownership_positions, db.owners.c.norm_name, db.owners.c.owner_type)
            .join(db.owners)
            .order_by(db.ownership_positions.c.id)
        ).all()


def test_extract_13g_xml_idempotent(engine, tmp_path):
    _add(engine, tmp_path, "0000000002-25-000001", 1, "Acme Holdings, Inc.", "SCHEDULE 13G",
         {"primary_doc.xml": "13g_two_persons.xml"})
    assert pipeline.extract_pending(engine) == {"extracted": 1}
    with engine.begin() as conn:
        filing = conn.execute(select(db.filings)).one()
        pipeline.extract_filing(conn, filing)  # re-run: replaced, not duplicated
    rows = _positions(engine)
    assert len(rows) == 2
    assert [(r.norm_name, r.owner_type, r.role, r.method) for r in rows] == [
        ("example capital management", "institution", "reporting_person", "xml"),
        ("jane q example", "person", "reporting_person", "xml"),
    ]
    assert rows[0].shares == 1_500_000 and rows[0].percent == 6.2
    assert rows[0].as_of_date == date(2025, 9, 30) and rows[0].share_class == "Class A Common Stock"


def test_extract_13g_text_falls_back_to_filing_date(engine, tmp_path):
    _add(engine, tmp_path, "0000315066-24-002826", 1045810, "NVIDIA CORP", "SC 13G/A",
         {"filing.txt": "sc13g_real_fmr.txt"})
    pipeline.extract_pending(engine)
    rows = _positions(engine)
    assert [r.norm_name for r in rows] == ["fmr", "abigail p johnson"]
    assert rows[0].as_of_date == date(2025, 2, 13) and rows[0].method == "text"
    with engine.connect() as conn:
        assert json.loads(conn.execute(select(db.filings.c.notes)).scalar_one())["as_of_from_filing_date"]


def test_extract_wrong_issuer_goes_to_review(engine, tmp_path):
    """EDGAR keyed this to Exxon, but the document is about Imperial Oil."""
    _add(engine, tmp_path, "0001434592-24-000002", 34088, "EXXON MOBIL CORP", "SC 13G",
         {"x.txt": "sc13g_real_wrong_issuer.txt"})
    assert pipeline.extract_pending(engine) == {"review": 1}
    assert _positions(engine) == []
    with engine.connect() as conn:
        assert "Imperial Oil" in conn.execute(select(db.filings.c.error)).scalar_one()


def test_extract_xml_issuer_cik_mismatch(engine, tmp_path):
    _add(engine, tmp_path, "0000000002-25-000002", 999, "Other Co", "SCHEDULE 13G",
         {"primary_doc.xml": "13g_two_persons.xml"})
    assert pipeline.extract_pending(engine) == {"review": 1}


def test_extract_order_13g_before_10k(engine, tmp_path):
    _add(engine, tmp_path, "0000000002-25-000003", 1, "Acme Holdings, Inc.", "SCHEDULE 13G",
         {"primary_doc.xml": "13g_two_persons.xml"})
    from sqlalchemy import update
    with engine.begin() as conn:  # make the 13G the newer filing
        conn.execute(update(db.filings).values(filing_date=date(2025, 12, 1)))
        db.add_filing_if_new(conn, "0000000002-25-000004", 1, "10-K", date(2025, 1, 1))
        db.set_filing_status(conn, "0000000002-25-000004", "downloaded", raw_dir=str(tmp_path / "missing"))
    import logging
    seen = []
    handler = logging.Handler()
    handler.emit = lambda rec: seen.append(rec.getMessage())  # type: ignore[assignment]
    logging.getLogger("secagent.pipeline").addHandler(handler)
    logging.getLogger("secagent.pipeline").setLevel(logging.INFO)
    pipeline.extract_pending(engine)
    order = [m.split()[1] for m in seen if "->" in m]
    assert order[:2] == ["SCHEDULE", "10-K"]

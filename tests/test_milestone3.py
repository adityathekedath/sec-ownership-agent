"""Milestone 3: HTML to text, names, Exhibit 21, Item 12, 10-K extraction."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from secagent import db, pipeline
from secagent.extract.exhibit21 import parse_exhibit21, parse_text_line
from secagent.extract.html_text import html_to_text, parse_number
from secagent.extract.item12 import find_item12
from secagent.names import looks_like_institution, normalize_name

FIX = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------ html_text


def test_html_to_text_glues_split_cells_and_drops_hidden():
    html = (
        "<html><body><div style='display: none'>secret</div><table>"
        "<tr><td>Vanguard</td><td>$</td><td>1,000</td><td>8.1</td><td>%</td><td>(</td><td>2</td><td>)</td></tr>"
        "</table><p>after&nbsp;&nbsp; text</p></body></html>"
    )
    text = html_to_text(html)
    assert "Vanguard | $1,000 | 8.1% | (2)" in text
    assert "secret" not in text
    assert "after text" in text


def test_html_to_text_plain_passthrough():
    assert html_to_text("Line one\n  Line   two  ") == "Line one\nLine two"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1,234", 1234.0), ("8.1%", 8.1), ("(5)", -5.0), ("12,345(1)", 12345.0),
        ("$1,000", 1000.0), (".5", 0.5), ("*", None), ("—", None), ("abc", None), (None, None),
    ],
)
def test_parse_number(text, expected):
    assert parse_number(text) == expected


# ------------------------------------------------------------------ names


def test_normalize_name():
    assert normalize_name("The Vanguard Group, Inc.") == "vanguard group"
    assert normalize_name("Vanguard") == "vanguard group"
    assert normalize_name("BlackRock Fund Advisors") == "blackrock"
    assert normalize_name("J.P. Morgan Securities LLC") == "jp morgan securities"
    assert normalize_name("Fidelity Management & Research Company") == "fmr"
    assert normalize_name("Nestlé S.A. (1)") == "nestle"
    assert normalize_name("State Street Corp. Group") == "state street group"  # keeps 'group'
    assert looks_like_institution("Berkshire Hathaway Inc.")
    assert not looks_like_institution("Timothy D. Cook")


# ------------------------------------------------------------------ Exhibit 21


def test_ex21_table():
    subs = parse_exhibit21(fixture("ex21_table.htm"), parent_name="Acme Holdings, Inc.")
    assert subs == [
        {"name": "Acme Widgets LLC", "jurisdiction": "Delaware", "percent_owned": 100.0},
        {"name": "Acme Europe GmbH", "jurisdiction": "Germany", "percent_owned": 80.5},
        {"name": "Acme (Shanghai) Trading Co., Ltd.", "jurisdiction": "People’s Republic of China", "percent_owned": 51.0},
        {"name": "356 Royalty Inc.", "jurisdiction": "Delaware, U.S.", "percent_owned": None},
        {"name": "Acme Brasil Ltda.", "jurisdiction": "Brazil", "percent_owned": 100.0},
        {"name": "Acme Dormant Holdings LLC", "jurisdiction": None, "percent_owned": None},
    ]


def test_ex21_text_layouts():
    subs = parse_exhibit21(fixture("ex21_text.txt"))
    assert [(s["name"], s["jurisdiction"]) for s in subs] == [
        ("Example Services, Inc.", "Delaware"),
        ("Example Realty LLC", "Texas"),
        ("Example Partners, L.P.", "Delaware"),
        ("Example Canada Ltd.", "Ontario, Canada"),
        ("Example UK Limited", "England and Wales"),
        ("Example Japan K.K.", "Japan"),
        ("Example Insurance Company", "Vermont"),
        ("Example Ventures LLC", None),
        ("Example Credit Corp.", None),
    ]


@pytest.mark.parametrize(
    "line",
    [
        "The following are subsidiaries of Example Corp as of December 31, 2024.",
        "(1) Inactive.",
        "EXHIBIT 21",
        "Pursuant to Item 601(b)(21) of Regulation S-K, some subsidiaries are omitted.",
    ],
)
def test_ex21_text_ignores_prose(line):
    assert parse_text_line(line) is None


def test_ex21_real_exxon():
    """Real filing: percent column comes before jurisdiction; '(4) (5)' footnotes on names."""
    subs = parse_exhibit21(fixture("ex21_real_xom.htm"), parent_name="Exxon Mobil Corp")
    assert len(subs) == 112
    by_name = {s["name"]: s for s in subs}
    assert by_name["AKG Marketing Company Limited"] == {
        "name": "AKG Marketing Company Limited", "jurisdiction": "Bahamas", "percent_owned": 87.5,
    }
    assert by_name["Al-Jubail Petrochemical Company"]["percent_owned"] == 50.0
    assert all(s["jurisdiction"] for s in subs)


# ------------------------------------------------------------------ Item 12


def test_item12_incorporated_by_reference_skips_toc_and_mentions():
    item = find_item12(html_to_text(fixture("item12_by_reference.htm")))
    assert item is not None
    assert item.text.startswith("ITEM 12. SECURITY OWNERSHIP")
    assert item.incorporated_by_reference and not item.has_table


def test_item12_with_real_table():
    rows = "\n".join(f"<tr><td>Holder {i}</td><td>{i},000</td><td>{i}.0%</td></tr>" for i in range(1, 7))
    html = (
        "<p>Item 12. Security Ownership of Certain Beneficial Owners and Management</p>"
        f"<p>The following table shows beneficial ownership.</p><table>{rows}</table>"
        "<p>Item 13. Certain Relationships and Related Transactions</p>"
    )
    item = find_item12(html_to_text(html))
    assert item.has_table and not item.incorporated_by_reference


def test_item12_refer_to_item10():
    html = (
        "<p>Item 12. Security Ownership of Certain Beneficial Owners and Management.</p>"
        "<p>Refer to Item 10 for security ownership of certain beneficial owners and management.</p>"
        "<p>Item 13. Certain Relationships and Related Transactions</p>"
    )
    assert find_item12(html_to_text(html)).incorporated_by_reference


# ------------------------------------------------------------------ pipeline


@pytest.fixture
def engine():
    e = db.make_engine("sqlite://")
    db.init_db(e)
    return e


def _make_10k(engine, tmp_path, acc, ex21: str | None, item12_html: str, report_date=date(2024, 12, 31)):
    raw = tmp_path / acc
    raw.mkdir()
    (raw / "main.htm").write_text(item12_html)
    docs = [{"file": "main.htm", "type": "10-K", "description": "10-K"}]
    if ex21 is not None:
        (raw / "ex21.htm").write_text(ex21)
        docs.append({"file": "ex21.htm", "type": "EX-21.1", "description": "EX-21.1"})
    (raw / "manifest.json").write_text(json.dumps({"documents": docs}))
    with engine.begin() as conn:
        if not conn.execute(select(db.companies.c.cik).where(db.companies.c.cik == 1)).first():
            conn.execute(db.companies.insert().values(cik=1, ticker="ACME", name="Acme Holdings, Inc."))
        db.add_filing_if_new(conn, acc, 1, "10-K", date(2025, 2, 20), report_date)
        db.set_filing_status(conn, acc, "downloaded", raw_dir=str(raw))


def test_extract_10k_idempotent(engine, tmp_path):
    _make_10k(engine, tmp_path, "0000000001-25-000001", fixture("ex21_table.htm"), fixture("item12_by_reference.htm"))
    assert pipeline.extract_pending(engine) == {"extracted": 1}
    with engine.begin() as conn:
        filing = conn.execute(select(db.filings)).one()
        assert pipeline.extract_filing(conn, filing) == "extracted"  # re-run replaces rows
        subs = conn.execute(select(db.subsidiaries)).all()
        filing = conn.execute(select(db.filings)).one()
    assert len(subs) == 6
    assert {s.fiscal_year for s in subs} == {2024}
    assert {s.norm_name for s in subs} >= {"acme widgets", "acme brasil ltda"}
    notes = json.loads(filing.notes)
    assert notes["item12_incorporated_by_reference"] is True and notes["subsidiaries"] == 6
    assert filing.parser_version == pipeline.PARSER_VERSION


def test_extract_10k_empty_ex21_goes_to_review(engine, tmp_path):
    _make_10k(engine, tmp_path, "0000000001-25-000002", "<html><p>None.</p></html>", fixture("item12_by_reference.htm"), None)
    assert pipeline.extract_pending(engine) == {"review": 1}
    with engine.connect() as conn:
        assert "no subsidiaries" in conn.execute(select(db.filings.c.error)).scalar_one()


def test_extract_10k_item12_table_waits_for_llm(engine, tmp_path):
    rows = "".join(f"<tr><td>Holder {i}</td><td>{i},000</td><td>{i}.0%</td></tr>" for i in range(1, 7))
    html = (
        "<p>Item 12. Security Ownership of Certain Beneficial Owners</p>"
        f"<table>{rows}</table><p>Item 13. Certain Relationships</p>"
    )
    _make_10k(engine, tmp_path, "0000000001-25-000003", None, html)
    pipeline.extract_pending(engine)
    with engine.connect() as conn:
        row = conn.execute(select(db.filings)).one()
    assert row.status == "downloaded" and row.error == pipeline.WAITING_FOR_KEY


def test_extract_proxy_waits_for_api_key(engine, tmp_path):
    (tmp_path / "proxy.htm").write_text((FIX / "proxy_sample.htm").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({"documents": [{"file": "proxy.htm", "type": "DEF 14A"}]}))
    with engine.begin() as conn:
        conn.execute(db.companies.insert().values(cik=1, name="Acme"))
        db.add_filing_if_new(conn, "0000000001-25-000009", 1, "DEF 14A")
        db.set_filing_status(conn, "0000000001-25-000009", "downloaded", raw_dir=str(tmp_path))
    assert pipeline.extract_pending(engine) == {"downloaded": 1}
    with engine.connect() as conn:
        row = conn.execute(select(db.filings)).one()
    assert row.status == "downloaded" and row.error == pipeline.WAITING_FOR_KEY

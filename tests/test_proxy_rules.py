"""Free rule-based proxy table reader, tested on real ownership sections (tests/fixtures/
proxy_section_*.txt, saved from the filings that broke earlier versions). No network."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from secagent import db, pipeline
from secagent.config import load_settings
from secagent.extract.proxy import check_result
from secagent.extract.proxy_rules import WARN_MULTI_CLASS, clean_name, parse_ownership_table
from secagent.llm import make_provider, models_for, validate_output
from secagent.llm.rules_provider import RulesProvider

FIX = Path(__file__).parent / "fixtures"


def parse(name: str) -> dict:
    return parse_ownership_table((FIX / f"proxy_section_{name}.txt").read_text())


def by_name(result: dict, name: str, role: str | None = None) -> dict:
    rows = [r for r in result["rows"] if r["owner_name"] == name and (role is None or r["role"] == role)]
    assert len(rows) == 1, (name, [r["owner_name"] for r in result["rows"]])
    return rows[0]


def roles(result: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in result["rows"]:
        out[r["role"]] = out.get(r["role"], 0) + 1
    return out


def group(result: dict) -> dict:
    rows = [r for r in result["rows"] if r["role"] == "all_directors_officers_group"]
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("name", ["msft_2026", "jpm_2026", "xom_2026", "ko_2023", "wmt_2026",
                                  "dis_2026", "tsla_2026", "pfe_2026", "nvda_2026"])
def test_every_fixture_passes_validation_and_checks(name):
    clean, problems = validate_output(parse(name))
    assert problems == []
    assert check_result(clean).confidence == 1.0


def test_footnote_marks_in_their_own_cells_are_not_shares():
    """MSFT: 'Reid G. Hoffman | 15,905 | 6 | * | ...': the 6 is footnote 6."""
    r = parse("msft_2026")
    hoffman = by_name(r, "Reid G. Hoffman")
    assert hoffman["shares"] == 15905 and hoffman["under_1pct"] and hoffman["percent"] is None
    assert by_name(r, "John Collison")["shares"] == 0
    assert group(r)["shares"] == 2139607
    vanguard = by_name(r, "Vanguard Capital Management LLC")  # address stripped from the name
    assert (vanguard["role"], vanguard["shares"], vanguard["percent"]) == ("holder_5pct", 555988240, 7.48)
    assert r["as_of_date"] == "2026-09-30"


def test_total_beneficial_column_beats_total_with_stock_units():
    """JPM: 'Total beneficial ownership' is used, not the later 'Total' that adds stock units."""
    r = parse("jpm_2026")
    assert by_name(r, "James Dimon")["shares"] == 6266647  # not 6,920,073
    assert by_name(r, "Michele G. Buck")["shares"] == 5  # a real 5, not a footnote mark
    assert group(r)["shares"] == 8573082
    vanguard = by_name(r, "The Vanguard Group")
    assert (vanguard["shares"], vanguard["percent"]) == (265758185, 9.86)  # '9.86' without a % sign
    assert roles(r)["holder_5pct"] == 2


def test_section_labels_set_roles_and_group_total_from_sentence():
    r = parse("xom_2026")
    assert roles(r) == {"holder_5pct": 3, "officer": 5, "director": 12, "all_directors_officers_group": 1}
    woods = by_name(r, "D.W. Woods")
    assert woods["shares"] == 374437 and woods["footnote"] == "Includes 757 shares held by spouse."
    assert by_name(r, "N.A. Chapman")["owner_type"] == "person"  # initials, not 'National Association'
    assert by_name(r, "M.J. Angelakis")["shares"] == 61292
    g = group(r)
    assert (g["shares"], g["percent"]) == (1315797, 0.03)


def test_name_split_over_lines_and_wrapped_notes():
    """KO 2023: the group name spans four lines; wrapped 'Directors' Plan' notes are not labels."""
    r = parse("ko_2023")
    assert group(r)["shares"] == 43221904
    assert by_name(r, "Herb Allen")["shares"] == 19282444
    assert "director" not in roles(r)
    assert roles(r)["holder_5pct"] == 3


def test_other_tables_in_the_section_are_ignored():
    """WMT: the equity plan table and the 401(k) table are not ownership rows."""
    r = parse("wmt_2026")
    names = [x["owner_name"] for x in r["rows"]]
    assert not any("plan" in n.lower() for n in names)
    assert names.count("Doug McMillon") == 1 and by_name(r, "Doug McMillon")["shares"] == 2297783
    walton = by_name(r, "Walton Enterprises, LLC")
    assert (walton["shares"], walton["percent"]) == (3516197849, 44.11)
    assert group(r)["shares"] == 7044961


def test_page_footers_and_annex_tables_are_ignored():
    r = parse("dis_2026")
    names = [x["owner_name"] for x in r["rows"]]
    assert "The Walt Disney Company" not in names
    assert not any("EPS" in n for n in names)
    assert by_name(r, "Mary T. Barra")["shares"] == 229  # 'Shares' column, not the dash after it
    assert by_name(r, "Jeffrey E. Williams")["shares"] == 0  # a dash means none
    assert roles(r)["holder_5pct"] == 2


def test_person_in_both_5pct_and_insider_lists():
    r = parse("tsla_2026")
    assert by_name(r, "Elon Musk", "holder_5pct")["percent"] == 19.8
    assert by_name(r, "Elon Musk", "director_or_officer")["shares"] == 699580882
    assert by_name(r, "Jack Hartung")["shares"] == 0
    assert group(r)["percent"] == 20.0


def test_dash_means_zero_and_footnote_numbers():
    r = parse("pfe_2026")
    assert by_name(r, "Mortimer J. Buckley")["shares"] == 0
    assert by_name(r, "Ronald E. Blaylock")["shares"] == 32457  # common stock, not stock units
    assert by_name(r, "The Vanguard Group")["percent"] == 8.97
    assert by_name(r, "State Street Corporation")["role"] == "holder_5pct"


def test_neo_and_director_labels():
    r = parse("nvda_2026")
    assert by_name(r, "Jen-Hsun Huang")["role"] == "officer"
    assert by_name(r, "Tench Coxe")["role"] == "director"
    assert group(r)["shares"] == 957313517  # the total column, not 'shares owned'
    assert by_name(r, "BlackRock, Inc.")["shares"] == 1805935550


def test_clean_name():
    assert clean_name("The Vanguard Group (2)  100 Vanguard Blvd.  Malvern, PA 19355") == "The Vanguard Group"
    assert clean_name("James Dimon 3") == "James Dimon"
    assert clean_name("Albert Bourla, DVM, Ph.D.") == "Albert Bourla, DVM, Ph.D."


def test_several_share_classes_are_flagged():
    text = (
        "Security Ownership\nName | Class A Shares | Class A % | Class B Shares | Class B %\n"
        + "\n".join(f"Holder {i} | {i},000 | {i}.0% | {i},500 | {i}.5%" for i in range(1, 6))
    )
    clean, problems = validate_output(parse_ownership_table(text))
    assert WARN_MULTI_CLASS in problems


# ------------------------------------------------------------------ as the default provider


def test_rules_is_the_default_provider(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setattr("secagent.config.load_dotenv", lambda **kw: None)
    settings = load_settings()
    assert settings.llm_provider == "rules"
    assert isinstance(make_provider(settings), RulesProvider)
    assert models_for(settings) == ("rules", None)


def test_pipeline_saves_rules_rows_as_text(tmp_path):
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    (tmp_path / "proxy.htm").write_text((FIX / "proxy_sample.htm").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({"documents": [{"file": "proxy.htm", "type": "DEF 14A"}]}))
    with engine.begin() as conn:
        conn.execute(db.companies.insert().values(cik=1, name="Acme Holdings, Inc."))
        db.add_filing_if_new(conn, "0000000001-25-000100", 1, "DEF 14A", date(2025, 3, 20))
        db.set_filing_status(conn, "0000000001-25-000100", "downloaded", raw_dir=str(tmp_path))
    llm = pipeline.OwnershipExtractor(RulesProvider(), "rules", None)
    # the sample lists only 3 insiders, so the reader flags it; the rows are still saved
    assert pipeline.extract_pending(engine, llm=llm) == {"review": 1}
    with engine.connect() as conn:
        assert "only 3 director/officer rows" in conn.execute(select(db.filings.c.error)).scalar_one()
    with engine.connect() as conn:
        rows = conn.execute(
            select(db.ownership_positions, db.owners.c.display_name).join(db.owners)
        ).all()
    by = {r.display_name: r for r in rows}
    assert {r.method for r in rows} == {"text"}
    assert by["Jane Q. Chair"].shares == 1200000 and by["Jane Q. Chair"].under_1pct == 1
    assert by["The Vanguard Group"].percent == 9.1 and by["The Vanguard Group"].role == "holder_5pct"
    assert by["All directors and executive officers as a group (12 persons)"].role == "all_directors_officers_group"
    assert by["Jane Q. Chair"].as_of_date == date(2025, 2, 28)


def test_label_above_does_not_make_insiders_5pct_holders():
    """Micron: one table, '5% holders' label on top, directors (all '*') below."""
    text = (
        "Security Ownership\nName | Shares | Percent\n5% Shareholders\n"
        "BlackRock, Inc. | 85,904,256 | 7.6%\nSanjay Mehrotra | 962,221 | *\nJane Doe | 1,000 | *\n"
    )
    roles = {r["owner_name"]: r["role"] for r in parse_ownership_table(text)["rows"]}
    assert roles == {"BlackRock, Inc.": "holder_5pct", "Sanjay Mehrotra": "director_or_officer",
                     "Jane Doe": "director_or_officer"}


def test_missing_group_and_few_insiders_are_flagged():
    text = "Security Ownership\nName | Shares | Percent\nBlackRock, Inc. | 85,904,256 | 7.6%\n"
    clean, problems = validate_output(parse_ownership_table(text))
    assert any("no all-directors" in p for p in problems) and any("only 0 director" in p for p in problems)

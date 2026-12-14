"""Milestone 6: name matching, search logic, GET /search, GET /health and the CLI. No network.

A small database is built in memory: two tracked companies (Acme, and Globex, which also
files under an old related CIK), owners and positions over three years, and subsidiaries.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from secagent import cli, db, search as S
from secagent.api import create_app
from secagent.names import normalize_name

ACME, GLOBEX, GLOBEX_OLD, UNTRACKED = 1001, 2002, 2001, 3003


def _filing(conn, acc, cik, form, filed):
    db.add_filing_if_new(conn, acc, cik, form, filed)
    db.set_filing_status(conn, acc, "extracted")


def _pos(conn, acc, cik, form, as_of, owner, role, shares, percent=None, under=0, share_class=None,
         owner_type="institution"):
    oid = db.get_or_create_owner(conn, owner, normalize_name(owner), owner_type)
    conn.execute(db.ownership_positions.insert().values(
        issuer_cik=cik, owner_id=oid, role=role, share_class=share_class, shares=shares,
        percent=percent, under_1pct=under, as_of_date=as_of, source_form=form,
        source_accession=acc, method="text", confidence=1.0,
    ))


def _subs(conn, acc, year, rows):
    db.replace_subsidiaries(conn, acc, [
        {"parent_cik": ACME, "name": n, "norm_name": normalize_name(n), "jurisdiction": j,
         "percent_owned": p, "fiscal_year": year}
        for n, j, p in rows
    ])


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    # a file database, so the API's own thread sees the same data
    monkeypatch.setattr(S, "RELATED_CIKS", {GLOBEX: (GLOBEX_OLD,), GLOBEX_OLD: (GLOBEX,)})
    eng = db.make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    db.init_db(eng)
    with eng.begin() as c:
        c.execute(db.companies.insert(), [
            {"cik": ACME, "ticker": "ACME", "name": "Acme Holdings, Inc.", "tracked": 1},
            {"cik": GLOBEX, "ticker": "GLBX", "name": "Globex Corp", "tracked": 1},
            {"cik": GLOBEX_OLD, "ticker": None, "name": "GLOBEX CORP (old)", "tracked": 1},
            {"cik": UNTRACKED, "ticker": "UNTR", "name": "Untracked Widgets Inc", "tracked": 0},
        ])
        # Acme proxies 2024 and 2025
        _filing(c, "A-24", ACME, "DEF 14A", date(2024, 3, 1))
        _pos(c, "A-24", ACME, "DEF 14A", date(2024, 2, 1), "The Vanguard Group", "holder_5pct", 900, 9.0)
        _pos(c, "A-24", ACME, "DEF 14A", date(2024, 2, 1), "Big Old Fund LLC", "holder_5pct", 600, 6.0)
        _pos(c, "A-24", ACME, "DEF 14A", date(2024, 2, 1), "Retired Director", "director", 10, None, 1,
             owner_type="person")
        _pos(c, "A-24", ACME, "DEF 14A", date(2024, 2, 1), "All directors and officers as a group",
             "all_directors_officers_group", 100, 1.0, owner_type="group")
        _filing(c, "A-25", ACME, "DEF 14A", date(2025, 3, 1))
        _pos(c, "A-25", ACME, "DEF 14A", date(2025, 2, 1), "The Vanguard Group", "holder_5pct", 950, 9.5)
        _pos(c, "A-25", ACME, "DEF 14A", date(2025, 2, 1), "Jane Q. Chair", "director_or_officer", 20,
             None, 1, owner_type="person")
        _pos(c, "A-25", ACME, "DEF 14A", date(2025, 2, 1), "All directors and officers as a group",
             "all_directors_officers_group", 120, 1.2, owner_type="group")
        # a 13G after the 2025 proxy: newer, and it names the class "Common Stock"
        _filing(c, "A-13G", ACME, "SCHEDULE 13G", date(2025, 5, 1))
        _pos(c, "A-13G", ACME, "SCHEDULE 13G", date(2025, 4, 30), "BlackRock, Inc.", "reporting_person",
             700, 7.0, share_class="Common Stock")
        # Globex: proxy under the OLD CIK, 13G under the new one, two share classes
        _filing(c, "G-25", GLOBEX_OLD, "DEF 14A", date(2025, 4, 1))
        _pos(c, "G-25", GLOBEX_OLD, "DEF 14A", date(2025, 3, 1), "The Vanguard Group", "holder_5pct",
             500, 5.5, share_class="Class A")
        _pos(c, "G-25", GLOBEX_OLD, "DEF 14A", date(2025, 3, 1), "The Vanguard Group", "holder_5pct",
             50, 2.0, share_class="Class B")
        _pos(c, "G-25", GLOBEX_OLD, "DEF 14A", date(2025, 3, 1), "All directors and officers as a group",
             "all_directors_officers_group", 30, None, 1, owner_type="group")
        _filing(c, "G-13G", GLOBEX, "SCHEDULE 13G/A", date(2025, 6, 1))
        _pos(c, "G-13G", GLOBEX, "SCHEDULE 13G/A", date(2025, 5, 31), "Vanguard", "reporting_person",
             600, 6.6, share_class="Class A Common Stock")
        # subsidiaries: Acme FY2023 and FY2024
        _filing(c, "A-10K-24", ACME, "10-K", date(2024, 2, 1))
        _filing(c, "A-10K-25", ACME, "10-K", date(2025, 2, 1))
        _subs(c, "A-10K-24", 2023, [("Acme Widgets LLC", "Delaware", None),
                                    ("Acme Old Sub Ltd", "Ireland", None)])
        _subs(c, "A-10K-25", 2024, [("Acme Widgets LLC", "Delaware", None),
                                    ("Roadrunner Logistics GmbH", "Germany", 80.0)])
    return eng


@pytest.fixture()
def conn(engine):
    with engine.connect() as c:
        yield c


def owners_of(result):
    return [(h["owner"], h["role"], h["percent"]) for h in result["holders"]]


# ------------------------------------------------------------ company resolution


@pytest.mark.parametrize("q", ["ACME", "acme", "1001", "Acme Holdings", "acme holdings, inc."])
def test_resolve_company(conn, q):
    assert S.resolve_company(conn, q)["cik"] == ACME


def test_related_ciks_are_one_company(conn):
    assert sorted(S.resolve_company(conn, "GLBX")["ciks"]) == [GLOBEX_OLD, GLOBEX]
    assert S.resolve_company(conn, "ACME")["ciks"] == [ACME]


# ------------------------------------------------------------ holders: latest / year / all


def test_latest_holders(conn):
    r = S.search(conn, "ACME", kind="holders")
    got = owners_of(r)
    # newest proxy's insiders only: the retired director (2024) is gone
    assert ("Retired Director", "director", None) not in got
    assert ("Jane Q. Chair", "director_or_officer", None) in got
    # newest Vanguard row; Big Old Fund (only in the 2024 proxy) is superseded by the 2025 proxy
    assert ("The Vanguard Group", "holder_5pct", 9.5) in got
    assert not any(o == "Big Old Fund LLC" for o, *_ in got)
    # the 13G is newer than the proxy, so it counts
    assert ("BlackRock, Inc.", "reporting_person", 7.0) in got
    groups = [h for h in r["holders"] if h["role"] == "all_directors_officers_group"]
    assert [g["shares"] for g in groups] == [120]
    # sorted by percent, highest first, nulls last
    pcts = [h["percent"] for h in r["holders"]]
    assert pcts == sorted([p for p in pcts if p is not None], reverse=True) + [None] * pcts.count(None)


def test_year_and_all(conn):
    r2024 = owners_of(S.search(conn, "ACME", kind="holders", as_of="2024"))
    assert ("Big Old Fund LLC", "holder_5pct", 6.0) in r2024
    assert ("Retired Director", "director", None) in r2024
    assert not any(o == "BlackRock, Inc." for o, *_ in r2024)
    everything = S.search(conn, "ACME", kind="holders", as_of="all")["holders"]
    assert len(everything) == 8
    dates = [h["as_of_date"] for h in everything]
    assert dates == sorted(dates, reverse=True)


def test_min_percent_and_role(conn):
    r = S.search(conn, "ACME", kind="holders", min_percent=5)
    assert {h["owner"] for h in r["holders"]} == {"The Vanguard Group", "BlackRock, Inc."}
    r = S.search(conn, "ACME", kind="holders", role="all_directors_officers_group", as_of="all")
    assert [h["shares"] for h in r["holders"]] == [120, 100]


def test_share_classes_and_related_cik(conn):
    r = S.search(conn, "GLBX", kind="holders")
    vanguard = [(h["share_class"], h["percent"], h["source_form"]) for h in r["holders"]
                if h["owner"] == "The Vanguard Group"]
    # Class A: the newer 13G/A (filed under the new CIK) replaces the proxy row; Class B stays
    assert sorted(vanguard) == [("Class A Common Stock", 6.6, "SCHEDULE 13G/A"), ("Class B", 2.0, "DEF 14A")]
    proxy_row = next(h for h in r["holders"] if h["source_form"] == "DEF 14A")
    assert proxy_row["issuer_ticker"] == "GLBX"  # the old CIK borrows the ticker


def test_source_links(conn):
    h = S.search(conn, "ACME", kind="holders")["holders"][0]
    assert h["source"].startswith(f"https://www.sec.gov/Archives/edgar/data/{ACME}/")
    assert h["source"].endswith("-index.htm")
    assert S.source_url(320193, "0000320193-25-000079") == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019325000079/0000320193-25-000079-index.htm"
    )


# ------------------------------------------------------------ holdings and owner matching


@pytest.mark.parametrize("q", ["vanguard", "The Vanguard Group", "vangard", "VANGUARD GROUP INC"])
def test_owner_matching(conn, q):
    assert [o["name"] for o in S.resolve_owners(conn, q)] == ["The Vanguard Group"]


def test_holdings(conn):
    r = S.search(conn, "vangard", kind="holdings", min_percent=5)
    got = sorted((h["issuer_ticker"], h["percent"]) for h in r["holdings"])
    assert got == [("ACME", 9.5), ("GLBX", 6.6)]
    assert len(S.search(conn, "vanguard", kind="holdings", as_of="all")["holdings"]) == 5


def test_groups_are_not_owners(conn):
    assert S.resolve_owners(conn, "directors and officers") == []


# ------------------------------------------------------------ subsidiaries


def test_company_subsidiaries(conn):
    r = S.search(conn, "ACME", kind="subsidiaries")
    assert r["fiscal_year"] == 2024 and r["fiscal_years_available"] == [2024, 2023]
    assert {s["name"] for s in r["subsidiaries"]} == {"Acme Widgets LLC", "Roadrunner Logistics GmbH"}
    assert next(s for s in r["subsidiaries"] if s["name"].startswith("Road"))["percent_owned"] == 80.0
    r = S.search(conn, "ACME", kind="subsidiaries", as_of="2023")
    assert {s["name"] for s in r["subsidiaries"]} == {"Acme Widgets LLC", "Acme Old Sub Ltd"}
    assert len(S.search(conn, "ACME", kind="subsidiaries", as_of="all")["subsidiaries"]) == 4


def test_subsidiary_to_parent(conn):
    r = S.search(conn, "Roadrunner", kind="subsidiaries")
    assert [(m["parent"], m["jurisdiction"]) for m in r["subsidiary_matches"]] == [("Acme Holdings, Inc.", "Germany")]
    r = S.search(conn, "roadrunner logistics")  # auto
    assert r["matched"] == "subsidiary"


# ------------------------------------------------------------ auto


def test_auto(conn):
    r = S.search(conn, "acme")
    assert r["matched"] == "company" and r["holders"] and r["subsidiaries"]
    assert S.search(conn, "blackrock")["matched"] == "owner"
    r = S.search(conn, "Untracked Widgets")  # known company, nothing collected
    assert r["matched"] == "company" and r["holders"] == []


# ------------------------------------------------------------ errors


@pytest.mark.parametrize("kwargs", [
    {"kind": "everything"}, {"as_of": "last year"}, {"min_percent": 150}, {"role": "ceo"},
])
def test_bad_requests(conn, kwargs):
    with pytest.raises(S.BadRequest):
        S.search(conn, "ACME", **kwargs)


def test_not_found(conn):
    with pytest.raises(S.NotFound):
        S.search(conn, "zzqqxx")
    with pytest.raises(S.NotFound):
        S.search(conn, "nobody at all", kind="holdings")


# ------------------------------------------------------------ HTTP API


@pytest.fixture()
def client(engine):
    with TestClient(create_app(engine)) as c:
        yield c


def test_api_search(client):
    r = client.get("/search", params={"q": "ACME", "kind": "holders", "min_percent": 5})
    assert r.status_code == 200
    assert {h["owner"] for h in r.json()["holders"]} == {"The Vanguard Group", "BlackRock, Inc."}
    r = client.get("/search", params={"q": "vanguard", "kind": "holdings"})
    assert r.status_code == 200 and r.json()["owners"][0]["name"] == "The Vanguard Group"


def test_api_errors(client):
    assert client.get("/search", params={"q": "ACME", "kind": "nope"}).status_code == 400
    assert client.get("/search", params={"q": "ACME", "as_of": "soon"}).status_code == 400
    r = client.get("/search", params={"q": "zzqqxx"})
    assert r.status_code == 404 and "zzqqxx" in r.json()["detail"]
    assert client.get("/search").status_code == 422  # q missing


def test_api_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["tables"]["companies"] == 4


# ------------------------------------------------------------ CLI


def test_cli_search(engine, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_engine", lambda: engine)
    assert cli.main(["search", "ACME", "--kind", "holders", "--min-percent", "5"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["holders"]) == 2
    assert cli.main(["search", "zzqqxx"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == 404


def test_no_proxy_table_says_not_available(conn):
    r = S.search(conn, "Untracked Widgets", kind="holders")
    assert r["holders"] == [] and r["directors_and_officers"].startswith("not available")
    assert "directors_and_officers" not in S.search(conn, "ACME", kind="holders")

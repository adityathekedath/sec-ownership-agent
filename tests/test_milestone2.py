"""Milestone 2: discovery and download, against saved fixtures (no network)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from secagent import db, discover, download
from secagent.sec_client import SecError

FIX = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class FakeClient:
    """Serves canned responses by URL; unknown URLs act like 404."""

    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.urls: list[str] = []

    def get_text(self, url, allow_404=False):
        self.urls.append(url)
        if url in self.pages:
            return self.pages[url]
        if allow_404:
            return None
        raise SecError(f"HTTP 404 for {url}")

    def get_json(self, url, allow_404=False):
        text = self.get_text(url, allow_404)
        return None if text is None else json.loads(text)

    def get_bytes(self, url, allow_404=False):
        text = self.get_text(url, allow_404)
        return None if text is None else text.encode()


@pytest.fixture
def engine():
    e = db.make_engine("sqlite://")
    db.init_db(e)
    return e


TICKERS = json.dumps(
    {
        "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
        "1": {"cik_str": 789019, "ticker": "MSFT", "title": "MICROSOFT CORP"},
        "2": {"cik_str": 1067983, "ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC"},
        "3": {"cik_str": 1067983, "ticker": "BRK-A", "title": "BERKSHIRE HATHAWAY INC"},
        "4": {"cik_str": 102909, "ticker": "VGRD", "title": "VANGUARD GROUP INC"},
    }
)


def load(conn):
    client = FakeClient({discover.TICKERS_URL: TICKERS})
    return discover.load_company_list(conn, client)


def test_parse_date():
    assert discover.parse_date("2025-02-13") == date(2025, 2, 13)
    assert discover.parse_date("20250213") == date(2025, 2, 13)
    assert discover.parse_date("") is None


def test_load_and_track(engine):
    with engine.begin() as conn:
        assert load(conn) == (4, 0)
        assert load(conn) == (0, 0)
        found, missing = discover.track(conn, ["aapl", "789019", "BRK-B", "NOPE", "34088"])
        assert found == [320193, 789019, 1067983, 34088] and missing == ["NOPE"]
        assert discover.tracked_ciks(conn) == {320193, 789019, 1067983, 34088}
        # reloading never resets tracked
        load(conn)
        assert discover.tracked_ciks(conn) == {320193, 789019, 1067983, 34088}


def test_discover_company(engine):
    client = FakeClient(
        {
            discover.SUBMISSIONS_URL.format(cik=320193): fixture("submissions_sample.json"),
            discover.SUBMISSIONS_PAGE_URL.format(name="CIK0000320193-submissions-001.json"): fixture(
                "submissions_page_001.json"
            ),
        }
    )
    with engine.begin() as conn:
        load(conn)
        n = discover.discover_company(conn, client, 320193, date(2023, 1, 1))
        assert n == 3  # 10-K 2024, 13G/A 2025, DEF 14A 2023 (page 001); 8-K and 2022 10-K skipped
        assert not any("submissions-002" in u for u in client.urls)  # old page not fetched
        rows = {r.accession_no: r for r in conn.execute(select(db.filings))}
        assert rows["0000320193-24-000123"].report_date == date(2024, 9, 28)
        assert rows["0001308179-23-000300"].form_type == "DEF 14A"
        company = conn.execute(select(db.companies).where(db.companies.c.cik == 320193)).one()
        assert company.state_of_inc == "CA" and company.fiscal_year_end == "0928"
        assert discover.discover_company(conn, client, 320193, date(2023, 1, 1)) == 0


def test_master_index_and_daily(engine):
    rows = list(discover.parse_master_index(fixture("master_sample.idx")))
    assert len(rows) == 5
    assert rows[0]["accession_no"] == "0001104659-25-012345"
    assert rows[3]["filing_date"] == date(2025, 2, 13)  # YYYY-MM-DD accepted too

    url = discover.DAILY_INDEX_URL.format(y=2025, q=1, ymd="20250213")
    client = FakeClient({url: fixture("master_sample.idx")})
    with engine.begin() as conn:
        load(conn)
        discover.track(conn, ["AAPL", "MSFT"])
    totals = discover.discover_daily(engine, client, days=2, today=date(2025, 2, 13))
    assert totals == {"days_found": 1, "days_missing": 1, "days_failed": 0, "new_filings": 2}  # 13G/A + DEF 14A


def test_parse_index_page_10k():
    page = download.parse_index_page(fixture("index_10k.htm"))
    assert page.period_of_report == "2024-09-28"
    assert page.companies == [{"name": "Apple Inc.", "cik": 320193, "role": "filer"}]
    assert [d.type for d in page.documents][:3] == ["10-K", "EX-4.4", "EX-21.1"]
    assert page.documents[0].document == "aapl-20240928.htm"  # link text, not the /ix?doc= href
    chosen = download.choose_documents("10-K", page.documents)
    assert [d.document for d in chosen] == ["aapl-20240928.htm", "a10-kexhibit21109282024.htm"]


def test_parse_index_page_13g():
    page = download.parse_index_page(fixture("index_13g.htm"))
    assert page.cik_with_role("subject") == 320193
    assert page.cik_with_role("filed by") == 102909
    chosen = download.choose_documents("SCHEDULE 13G/A", page.documents)
    assert [d.document for d in chosen] == ["primary_doc.xml"]


def test_choose_documents_falls_back_to_full_text():
    docs = [
        download.IndexDocument("", "Complete submission text file", "0000-1.txt", "", "", ""),
    ]
    assert [d.document for d in download.choose_documents("SC 13G", docs)] == ["0000-1.txt"]


def _add(conn, acc, cik, form):
    db.add_filing_if_new(conn, acc, cik, form, date(2025, 2, 13))
    return conn.execute(select(db.filings).where(db.filings.c.accession_no == acc)).one()


def test_download_10k(engine, tmp_path):
    acc = "0000320193-24-000123"
    folder = download.filing_folder_url(320193, acc)
    client = FakeClient(
        {
            download.index_page_url(320193, acc): fixture("index_10k.htm"),
            "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm": "<html>10-K</html>",
            folder + "a10-kexhibit21109282024.htm": "<html>EX-21</html>",
        }
    )
    with engine.begin() as conn:
        load(conn)
        filing = _add(conn, acc, 320193, "10-K")
        assert download.download_filing(conn, client, filing, tmp_path) == "downloaded"
        row = conn.execute(select(db.filings)).one()
    target = tmp_path / "320193" / acc
    assert row.status == "downloaded" and row.raw_dir == str(target)
    assert row.report_date == date(2024, 9, 28)
    assert json.loads(row.notes)["has_ex21"] is True
    manifest = download.manifest_of(row.raw_dir)
    assert [d["type"] for d in manifest["documents"]] == ["10-K", "EX-21.1"]
    # stored gzipped; read_document returns the original bytes
    assert (target / "a10-kexhibit21109282024.htm.gz").exists()
    assert download.read_document(str(target), "a10-kexhibit21109282024.htm") == b"<html>EX-21</html>"


def test_download_13g_rekeyed_to_subject(engine, tmp_path):
    """Discovered under the filer (Vanguard); stored under the tracked subject (Apple)."""
    acc = "0001104659-25-012345"
    folder = download.filing_folder_url(102909, acc)
    client = FakeClient(
        {
            download.index_page_url(102909, acc): fixture("index_13g.htm"),
            "https://www.sec.gov/Archives/edgar/data/320193/000110465925012345/primary_doc.xml": "<xml/>",
        }
    )
    with engine.begin() as conn:
        load(conn)
        discover.track(conn, ["AAPL"])
        filing = _add(conn, acc, 102909, "SCHEDULE 13G/A")
        assert download.download_filing(conn, client, filing, tmp_path) == "downloaded"
        row = conn.execute(select(db.filings)).one()
    assert row.cik == 320193
    assert (tmp_path / "320193" / acc / "primary_doc.xml.gz").exists()
    assert json.loads(row.notes)["filer_ciks"] == [102909]


def test_download_13g_untracked_subject_skipped(engine, tmp_path):
    acc = "0001104659-25-012345"
    client = FakeClient({download.index_page_url(789019, acc): fixture("index_13g.htm")})
    with engine.begin() as conn:
        load(conn)  # Apple not tracked
        filing = _add(conn, acc, 789019, "SCHEDULE 13G/A")
        assert download.download_filing(conn, client, filing, tmp_path) == "skipped"
        assert conn.execute(select(db.filings.c.status)).scalar_one() == "skipped"
    assert len(client.urls) == 1  # only the index page


def test_download_pending_marks_failed(engine, tmp_path, monkeypatch):
    monkeypatch.setenv("RAW_DIR", str(tmp_path))
    with engine.begin() as conn:
        load(conn)
        _add(conn, "0000320193-24-000999", 320193, "10-K")
    totals = download.download_pending(engine, FakeClient({}))
    assert totals == {"downloaded": 0, "skipped": 0, "failed": 1}
    with engine.connect() as conn:
        row = conn.execute(select(db.filings)).one()
    assert row.status == "failed" and "404" in row.error


def test_choose_documents_skips_pdf():
    docs = [
        download.IndexDocument("1", "DEF 14A", "proxy.htm", "DEF 14A", "", ""),
        download.IndexDocument("2", "PDF", "proxy_courtesy.pdf", "DEF 14A", "", ""),
    ]
    assert [d.document for d in download.choose_documents("DEF 14A", docs)] == ["proxy.htm"]


def test_parse_real_13g_index_page():
    """Saved from EDGAR: a Vanguard SCHEDULE 13G/A about Apple."""
    page = download.parse_index_page(fixture("index_13g_real.htm"))
    assert page.cik_with_role("subject") == 320193
    assert page.cik_with_role("filed by", "filer") is not None
    chosen = download.choose_documents("SCHEDULE 13G/A", page.documents)
    assert [d.document for d in chosen] == ["primary_doc.xml"]

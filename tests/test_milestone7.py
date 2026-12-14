"""Milestone 7: the nightly `run` (catch-up, retries, lock, stage isolation) and `review`.
No network: a fake SEC client serves canned pages."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from secagent import cli, db, discover, download, nightly
from secagent.sec_client import SecError

FIX = Path(__file__).parent / "fixtures"
ACC = "0001104659-25-012345"  # the 13G/A in master_sample.idx and index_13g.htm


class FakeClient:
    """Canned pages by URL; unknown URLs are 404; URLs in `broken` fail like a down SEC."""

    def __init__(self, pages: dict[str, str], broken: set[str] = frozenset()):
        self.pages, self.broken, self.urls = pages, set(broken), []

    def get_text(self, url, allow_404=False):
        self.urls.append(url)
        if url in self.broken:
            raise SecError(f"HTTP 503 for {url} after 6 attempts")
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


def daily_url(day: date) -> str:
    return discover.DAILY_INDEX_URL.format(y=day.year, q=(day.month - 1) // 3 + 1, ymd=day.strftime("%Y%m%d"))


def sec_pages() -> dict[str, str]:
    xml = (FIX / "13g_two_persons.xml").read_text().replace(
        "<issuerCik>0000000001<", "<issuerCik>0000320193<"
    )
    return {
        daily_url(date(2025, 2, 13)): (FIX / "master_sample.idx").read_text(),
        download.index_page_url(320193, ACC): (FIX / "index_13g.htm").read_text(),
        f"https://www.sec.gov/Archives/edgar/data/320193/{ACC.replace('-', '')}/primary_doc.xml": xml,
    }


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    eng = db.make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    db.init_db(eng)
    with eng.begin() as conn:
        conn.execute(db.companies.insert(), [
            {"cik": 320193, "ticker": "AAPL", "name": "Apple Inc.", "tracked": 1},
            {"cik": 102909, "ticker": None, "name": "VANGUARD GROUP INC", "tracked": 0},
        ])
    raw = tmp_path / "raw"
    monkeypatch.setattr(download, "get_settings", lambda: SimpleNamespace(raw_dir=str(raw)))
    monkeypatch.setattr(nightly, "data_dir", lambda: tmp_path)
    return eng


def statuses(engine) -> dict[str, str]:
    with engine.connect() as conn:
        return dict(conn.execute(select(db.filings.c.accession_no, db.filings.c.status)).all())


# ------------------------------------------------------------ small pieces


@pytest.mark.parametrize("last, expected", [
    (None, 3),                 # first run
    ("2025-02-13", 3),         # ran last night: minimum 3 days
    ("2025-02-07", 8),         # missed a week: scan back to the last good day
    ("2024-11-01", 30),        # very long gap: capped (use `discover` to backfill further)
])
def test_days_to_scan(last, expected):
    assert nightly.days_to_scan(last, date(2025, 2, 14)) == expected


@pytest.mark.parametrize("error, transient", [
    ("download: HTTP 503 for https://... after 6 attempts", True),
    ("download: HTTP 429 for https://...", True),
    ("download: ReadTimeout: timed out for https://...", True),
    ("download: ConnectionError: Connection reset by peer", True),
    ("download: no usable document in filing index", False),
    ("download: HTTP 404 for https://...", False),
    (None, False),
])
def test_is_transient(error, transient):
    assert nightly.is_transient(error) is transient


def test_requeue_failed_downloads(engine):
    with engine.begin() as conn:
        for acc, error, attempts, raw in [
            ("A-1", "download: HTTP 503 for x after 6 attempts", 1, None),   # retried
            ("A-2", "download: HTTP 503 for x after 6 attempts", 3, None),   # gave up
            ("A-3", "download: no usable document in filing index", 1, None),  # permanent
            ("A-4", "ValueError: bad table", None, "/raw/x"),                # an extract failure
        ]:
            db.add_filing_if_new(conn, acc, 320193, "10-K", date(2025, 1, 1))
            db.set_filing_status(conn, acc, "failed", error=error, raw_dir=raw,
                                 notes={"download_attempts": attempts} if attempts else None)
    assert nightly.requeue_failed_downloads(engine) == 1
    s = statuses(engine)
    assert s["A-1"] == "new" and s["A-2"] == s["A-3"] == s["A-4"] == "failed"


def test_download_failures_count_attempts(engine):
    with engine.begin() as conn:
        db.add_filing_if_new(conn, ACC, 320193, "SCHEDULE 13G/A", date(2025, 2, 13))
    broken = FakeClient({}, broken={download.index_page_url(320193, ACC)})
    for expected in (1, 2):
        assert download.download_pending(engine, broken)["failed"] == 1
        with engine.connect() as conn:
            notes = json.loads(conn.execute(select(db.filings.c.notes)).scalar_one())
        assert notes["download_attempts"] == expected
        nightly.requeue_failed_downloads(engine)


def test_lock_blocks_a_second_run(tmp_path):
    with nightly.run_lock(tmp_path / "run.lock"):
        with pytest.raises(nightly.AlreadyRunning):
            with nightly.run_lock(tmp_path / "run.lock"):
                pass
    with nightly.run_lock(tmp_path / "run.lock"):  # released afterwards
        pass


# ------------------------------------------------------------ the whole run


def test_run_end_to_end(engine, tmp_path):
    client = FakeClient(sec_pages())
    summary = nightly.run_nightly(engine, client, today=date(2025, 2, 14))
    assert summary["ok"], summary["errors"]
    assert summary["days_scanned"] == 3
    assert summary["daily"] == {"days_found": 1, "days_missing": 2, "days_failed": 0, "new_filings": 1}
    assert summary["download"]["downloaded"] == 1
    assert summary["extract"] == {"extracted": 1}
    assert statuses(engine)[ACC] == "extracted"
    with engine.connect() as conn:
        assert conn.execute(select(db.ownership_positions)).all()  # rows saved
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["last_scanned_day"] == "2025-02-13"
    assert json.loads((tmp_path / "logs" / "last_run.json").read_text())["ok"] is True
    # gzip on disk
    assert list((tmp_path / "raw" / "320193" / ACC).glob("primary_doc.xml.gz"))

    # a week later: it scans back to the last good day, and the same filing is not re-added
    again = nightly.run_nightly(engine, FakeClient(sec_pages()), today=date(2025, 2, 21))
    assert again["days_scanned"] == 9 and again["daily"]["new_filings"] == 0


def test_run_survives_an_sec_outage_and_catches_up(engine, tmp_path):
    pages = sec_pages()
    outage = FakeClient(pages, broken={daily_url(date(2025, 2, 13))})
    first = nightly.run_nightly(engine, outage, today=date(2025, 2, 14))
    assert first["daily"]["days_failed"] == 1 and not first["ok"]
    assert "last_scanned_day" not in json.loads((tmp_path / "state.json").read_text())
    # next night the SEC is back; the missed day is read
    second = nightly.run_nightly(engine, FakeClient(pages), today=date(2025, 2, 15))
    assert second["ok"] and second["daily"]["new_filings"] == 1
    assert statuses(engine)[ACC] == "extracted"


def test_download_outage_is_retried_next_night(engine):
    pages = sec_pages()
    index = download.index_page_url(320193, ACC)
    first = nightly.run_nightly(engine, FakeClient(pages, broken={index}), today=date(2025, 2, 14))
    assert first["download"]["failed"] == 1 and statuses(engine)[ACC] == "failed"
    second = nightly.run_nightly(engine, FakeClient(pages), today=date(2025, 2, 15))
    assert second["requeued_downloads"] == 1
    assert statuses(engine)[ACC] == "extracted"


def test_one_broken_stage_does_not_stop_the_others(engine, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(download, "download_pending", boom)
    called = []
    monkeypatch.setattr(nightly.pipeline, "extract_pending", lambda e: called.append(1) or {})
    summary = nightly.run_nightly(engine, FakeClient(sec_pages()), today=date(2025, 2, 14))
    assert not summary["ok"] and "download: RuntimeError: disk full" in summary["errors"][0]
    assert called == [1]


# ------------------------------------------------------------ review + CLI


def test_review_list(engine):
    with engine.begin() as conn:
        db.add_filing_if_new(conn, "R-1", 320193, "DEF 14A", date(2025, 3, 1))
        db.set_filing_status(conn, "R-1", "review", error="no all_directors_officers_group row",
                             raw_dir="/raw/r1", notes={"confidence": 0.6,
                                                       "crosscheck": ["Vanguard: table says 9%, 13G says 7%"]})
        db.add_filing_if_new(conn, "F-1", 320193, "10-K", date(2025, 2, 1))
        db.set_filing_status(conn, "F-1", "failed", error="download: HTTP 503 for x after 6 attempts")
        db.add_filing_if_new(conn, "OK-1", 320193, "10-K", date(2024, 2, 1))
        db.set_filing_status(conn, "OK-1", "extracted")
    items = nightly.review_list(engine)
    assert [i["accession"] for i in items] == ["F-1", "R-1"]
    failed, review = items
    assert failed["retry"].startswith("automatic")
    assert review["problems"] == ["confidence 0.6", "Vanguard: table says 9%, 13G says 7%"]
    assert review["source"].endswith("R-1-index.htm") and review["ticker"] == "AAPL"
    assert [i["accession"] for i in nightly.review_list(engine, ("review",))] == ["R-1"]
    assert nightly.attention_counts(engine) == {"review": 1, "failed": 1}


def test_cli_review_and_run_lock(engine, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "_engine", lambda: engine)
    assert cli.main(["review"]) == 0
    assert "Nothing needs attention." in capsys.readouterr().out
    with nightly.run_lock(tmp_path / "run.lock"):
        assert cli.main(["run"]) == 3  # another run is going: exit quietly
    assert "another run" in capsys.readouterr().out


# ------------------------------------------------------------ the SEC's December 2026 index change


def test_s3_access_denied_is_not_found_but_a_block_is_retried():
    from tests.test_milestone1 import FakeResp, FakeSession, make_settings
    from secagent.sec_client import SecClient

    missing = FakeResp(403, '<?xml version="1.0"?><Error><Code>AccessDenied</Code></Error>')
    client = SecClient(make_settings(), session=FakeSession([missing]), sleep=lambda s: None)
    assert client.get_text("https://www.sec.gov/x.idx", allow_404=True) is None  # one call, no retry
    blocked = FakeResp(403, "<html>Request Rate Threshold Exceeded</html>")
    sess = FakeSession([blocked, FakeResp(200, "ok")])
    client = SecClient(make_settings(), session=sess, sleep=lambda s: None)
    assert client.get_text("https://www.sec.gov/x.idx", allow_404=True) == "ok" and len(sess.calls) == 2


def json_url(day: date) -> str:
    return discover.DAILY_JSON_URL.format(y=day.year, q=(day.month - 1) // 3 + 1, ymd=day.strftime("%Y%m%d"))


def test_daily_json_is_read_first(engine):
    day = date(2026, 12, 11)
    rows = [
        {"cik": "320193", "companyName": "Apple Inc.", "formType": "DEF 14A", "dateFiled": "20261211",
         "fileName": "edgar/data/320193/0000320193-26-000099.txt", "url": "x"},
        {"cik": "320193", "companyName": "Apple Inc.", "formType": "8-K", "dateFiled": "20261211",
         "fileName": "edgar/data/320193/0000320193-26-000100.txt", "url": "x"},
        {"cik": "789019", "companyName": "MICROSOFT", "formType": "10-K", "dateFiled": "20261211",
         "fileName": "edgar/data/789019/0000789019-26-000001.txt", "url": "x"},
    ]
    client = FakeClient({json_url(day): json.dumps(rows)})
    totals = discover.discover_daily(engine, client, days=1, today=day)
    assert totals["new_filings"] == 1 and set(statuses(engine)) == {"0000320193-26-000099"}
    assert daily_url(day) not in client.urls  # master.idx not needed


def test_13g_listed_under_an_untracked_investor_is_found(engine):
    """index.json lists a 13G once, often under the investor. Look up its subject company."""
    day = date(2026, 12, 11)
    rows = [  # Vanguard (CIK 102909) is not tracked; the filing is about Apple
        {"cik": "102909", "companyName": "VANGUARD GROUP INC", "formType": "SCHEDULE 13G/A",
         "dateFiled": "20261211", "fileName": f"edgar/data/102909/{ACC}.txt", "url": "x"},
        {"cik": "102909", "companyName": "VANGUARD GROUP INC", "formType": "SCHEDULE 13G",
         "dateFiled": "20261211", "fileName": "edgar/data/102909/0001104659-26-999999.txt", "url": "x"},
    ]
    other = (FIX / "index_13g.htm").read_text().replace("CIK=0000320193", "CIK=0000999999") \
        .replace("320193", "999999")
    client = FakeClient({
        json_url(day): json.dumps(rows),
        download.index_page_url(102909, ACC): (FIX / "index_13g.htm").read_text(),
        download.index_page_url(102909, "0001104659-26-999999"): other,  # about an untracked company
    })
    assert discover.discover_daily(engine, client, days=1, today=day)["new_filings"] == 1
    with engine.connect() as conn:
        row = conn.execute(select(db.filings)).one()
    assert (row.accession_no, row.cik) == (ACC, 320193)
    # a second scan of the same day does not look the known filing up again
    client.urls.clear()
    discover.discover_daily(engine, client, days=1, today=day)
    assert download.index_page_url(102909, ACC) not in client.urls


def test_parallel_downloads_write_from_one_thread(engine, monkeypatch):
    """Worker threads fetch; every database write happens on the calling thread."""
    import threading

    pages = sec_pages()
    other = "0001104659-26-999999"  # a 13G about an untracked company
    pages[download.index_page_url(102909, other)] = (FIX / "index_13g.htm").read_text() \
        .replace("CIK=0000320193", "CIK=0000999999").replace("320193", "999999")
    with engine.begin() as conn:
        db.add_filing_if_new(conn, ACC, 320193, "SCHEDULE 13G/A", date(2025, 2, 13))
        db.add_filing_if_new(conn, other, 102909, "SCHEDULE 13G", date(2025, 2, 14))
    writers = set()
    real = db.set_filing_status
    monkeypatch.setattr(db, "set_filing_status",
                        lambda *a, **k: writers.add(threading.get_ident()) or real(*a, **k))
    totals = download.download_pending(engine, FakeClient(pages), workers=4)
    assert totals == {"downloaded": 1, "skipped": 1, "failed": 0}
    assert writers == {threading.get_ident()}
    assert statuses(engine) == {ACC: "downloaded", other: "skipped"}


def test_a_broken_lookup_does_not_fail_the_day(engine):
    """The SEC keeps answering 502 for one filer's pages: queue it, don't block the day."""
    day = date(2026, 12, 11)
    rows = [{"cik": "2012383", "companyName": "SOME FUND LP", "formType": "SCHEDULE 13G",
             "dateFiled": "20261211", "fileName": f"edgar/data/2012383/{ACC}.txt", "url": "x"}]
    broken = {download.index_page_url(2012383, ACC)}
    client = FakeClient({json_url(day): json.dumps(rows)}, broken=broken)
    totals = discover.discover_daily(engine, client, days=1, today=day)
    assert totals["days_failed"] == 0 and totals["new_filings"] == 1
    with engine.connect() as conn:
        f = conn.execute(select(db.filings)).one()
        company = conn.execute(select(db.companies).where(db.companies.c.cik == 2012383)).one()
    assert (f.cik, f.status) == (2012383, "new") and company.tracked == 0
    # download then fails with a temporary error, is retried, and the subject is found later
    assert download.download_pending(engine, client, workers=1)["failed"] == 1
    assert nightly.requeue_failed_downloads(engine) == 1


def test_cli_missing_user_agent_is_a_plain_message(monkeypatch, capsys):
    from secagent import cli, config
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    config.get_settings.cache_clear()  # settings are cached; start clean so the check really runs
    monkeypatch.setattr("secagent.sec_client.SecClient.get", lambda *a, **k: pytest.fail("network used"))
    monkeypatch.setattr("secagent.config.load_dotenv", lambda *a, **k: None, raising=False)
    assert cli.main(["daily", "--days", "1"]) == 2
    err = capsys.readouterr().err
    assert "Settings problem" in err and "SEC_USER_AGENT" in err and "Traceback" not in err
    config.get_settings.cache_clear()

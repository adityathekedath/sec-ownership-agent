"""Milestone 1: config, SEC client, DB layer. No network."""

from __future__ import annotations

import json
import threading
from datetime import date

import pytest
import requests
from sqlalchemy import inspect, select

from secagent import db
from secagent.config import ConfigError, Settings, WANTED_FORMS, load_settings
from secagent.sec_client import RateLimiter, SecClient, SecError


def make_settings(**kw) -> Settings:
    base = dict(
        sec_user_agent="Test User test@example.com",
        sec_requests_per_second=8,
        database_url="sqlite://",
        raw_dir="data/raw",
        llm_provider="anthropic",
        llm_model="m",
        llm_fallback_model="f",
    )
    base.update(kw)
    return Settings(**base)


# ------------------------------------------------------------------ config


def test_form_sets():
    assert {"DEF 14A", "10-K405", "SC 13G/A", "SCHEDULE 13D"} <= WANTED_FORMS
    assert "PRE 14A" not in WANTED_FORMS and "DEFA14A" not in WANTED_FORMS


def test_user_agent_required():
    with pytest.raises(ConfigError):
        make_settings(sec_user_agent=None).require_user_agent()
    with pytest.raises(ConfigError):
        make_settings(sec_user_agent="no email").require_user_agent()
    with pytest.raises(ConfigError):
        SecClient(make_settings(sec_user_agent=""))


def test_load_settings_from_env(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", '"A B a@b.com"')
    monkeypatch.setenv("SEC_REQUESTS_PER_SECOND", "5")
    s = load_settings()
    assert s.sec_user_agent == "A B a@b.com"
    assert s.sec_requests_per_second == 5
    monkeypatch.setenv("SEC_REQUESTS_PER_SECOND", "20")
    with pytest.raises(ConfigError):
        load_settings()


# ------------------------------------------------------------------ SEC client


class FakeResp:
    def __init__(self, status: int, body: str = "{}"):
        self.status_code = status
        self.text = body
        self.content = body.encode()

    def json(self):
        return json.loads(self.text)


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, headers))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_client_headers_and_json():
    sess = FakeSession([FakeResp(200, '{"a": 1}')])
    client = SecClient(make_settings(), session=sess, sleep=lambda s: None)
    assert client.get_json("https://x") == {"a": 1}
    headers = sess.calls[0][1]
    assert headers["User-Agent"] == "Test User test@example.com"
    assert headers["Accept-Encoding"] == "gzip, deflate"


def test_client_backoff_then_success():
    sleeps: list[float] = []
    sess = FakeSession(
        [FakeResp(429), FakeResp(503), requests.ConnectionError("boom"), FakeResp(200, "ok")]
    )
    client = SecClient(make_settings(), session=sess, sleep=sleeps.append)
    assert client.get_text("https://x") == "ok"
    backoffs = [s for s in sleeps if s >= 1]
    assert backoffs == [5, 10, 20]


def test_client_gives_up():
    sess = FakeSession([FakeResp(403)] * 3)
    client = SecClient(make_settings(), session=sess, max_retries=2, sleep=lambda s: None)
    with pytest.raises(SecError):
        client.get("https://x")


def test_client_404():
    client = SecClient(make_settings(), session=FakeSession([FakeResp(404)]), sleep=lambda s: None)
    assert client.get("https://x", allow_404=True) is None
    client = SecClient(make_settings(), session=FakeSession([FakeResp(404)]), sleep=lambda s: None)
    with pytest.raises(SecError):
        client.get("https://x")


def test_rate_limiter_spacing_threaded():
    t = [0.0]
    lock = threading.Lock()
    slept: list[float] = []

    def clock():
        with lock:
            return t[0]

    def sleep(d):
        with lock:
            slept.append(d)

    lim = RateLimiter(8, clock=clock, sleep=sleep)
    threads = [threading.Thread(target=lim.wait) for _ in range(16)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    # 16 calls at t=0: the first runs at once, the rest are spaced 1/8 s apart.
    assert sorted(round(s, 6) for s in slept) == [round(i / 8, 6) for i in range(1, 16)]


# ------------------------------------------------------------------ DB


@pytest.fixture
def engine():
    e = db.make_engine("sqlite://")
    db.init_db(e)
    return e


def seed(conn):
    conn.execute(db.companies.insert().values(cik=320193, ticker="AAPL", name="Apple Inc."))
    assert db.add_filing_if_new(conn, "0000320193-25-000079", 320193, "DEF 14A", date(2025, 1, 10))


def test_tables_created(engine):
    names = set(inspect(engine).get_table_names())
    assert names == {"companies", "filings", "owners", "ownership_positions", "subsidiaries"}


def test_init_db_creates_sqlite_file(tmp_path):
    path = tmp_path / "sub" / "x.db"
    e = db.make_engine(f"sqlite:///{path}")
    db.init_db(e)
    assert path.exists()


def test_add_filing_and_status(engine):
    with engine.begin() as conn:
        seed(conn)
        assert not db.add_filing_if_new(conn, "0000320193-25-000079", 320193, "DEF 14A")
        db.set_filing_status(conn, "0000320193-25-000079", "downloaded", raw_dir="d", notes={"a": 1})
        db.set_filing_status(conn, "0000320193-25-000079", "review", error="x", notes={"b": 2})
        row = conn.execute(select(db.filings)).one()
        assert row.status == "review" and row.error == "x" and row.raw_dir == "d"
        assert json.loads(row.notes) == {"a": 1, "b": 2}
        with pytest.raises(ValueError):
            db.set_filing_status(conn, "0000320193-25-000079", "bogus")
        with pytest.raises(KeyError):
            db.set_filing_status(conn, "nope", "new")


def test_get_or_create_owner(engine):
    with engine.begin() as conn:
        a = db.get_or_create_owner(conn, "The Vanguard Group", "vanguard group")
        b = db.get_or_create_owner(conn, "Vanguard Group, Inc.", "vanguard group", "institution", 102909)
        assert a == b
        row = conn.execute(select(db.owners)).one()
        assert row.owner_type == "institution" and row.owner_cik == 102909
        assert row.display_name == "The Vanguard Group"


def test_replace_positions_idempotent(engine):
    with engine.begin() as conn:
        seed(conn)
        oid = db.get_or_create_owner(conn, "Vanguard", "vanguard group", "institution")
        rows = [
            dict(issuer_cik=320193, owner_id=oid, role="holder_5pct", shares=1_300_000_000,
                 percent=8.5, method="llm", source_form="DEF 14A"),
            dict(issuer_cik=320193, owner_id=oid, role="director", shares=100,
                 percent=None, under_1pct=True, method="llm"),
        ]
        for _ in range(2):
            assert db.replace_positions(conn, "0000320193-25-000079", rows) == 2
        got = conn.execute(select(db.ownership_positions).order_by(db.ownership_positions.c.id)).all()
        assert len(got) == 2
        assert got[0].shares == 1_300_000_000 and got[1].under_1pct == 1 and got[1].percent is None
        with pytest.raises(ValueError):
            db.replace_positions(conn, "0000320193-25-000079", [dict(rows[0], role="ceo")])


def test_replace_subsidiaries_idempotent(engine):
    with engine.begin() as conn:
        seed(conn)
        rows = [
            dict(parent_cik=320193, name="Apple Operations International Limited",
                 norm_name="apple operations international", jurisdiction="Ireland", fiscal_year=2024),
            dict(parent_cik=320193, name="Apple Operations International Ltd.",
                 norm_name="apple operations international", jurisdiction="Ireland", fiscal_year=2024),
            dict(parent_cik=320193, name="Braeburn Capital, Inc.", norm_name="braeburn capital",
                 jurisdiction=None, fiscal_year=2024),
        ]
        assert db.replace_subsidiaries(conn, "0000320193-25-000079", rows) == 2
        assert db.replace_subsidiaries(conn, "0000320193-25-000079", rows) == 2
        assert db.table_counts(conn)["subsidiaries"] == 2

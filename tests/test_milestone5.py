"""Milestone 5: proxy section finder, LLM extraction (mocked), checks, cross-check."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from secagent import db, pipeline
from secagent.extract.html_text import html_to_text
from secagent import llm as llm_registry
from secagent.config import ConfigError
from secagent.extract.proxy import OUTPUT_SCHEMA, check_result, find_ownership_section
from secagent.llm import LLMError, LLMUnavailable, validate_output
from secagent.llm.anthropic_provider import AnthropicProvider

FIX = Path(__file__).parent / "fixtures"


def proxy_text() -> str:
    return html_to_text((FIX / "proxy_sample.htm").read_text())


# ------------------------------------------------------------------ section finder


def test_finder_skips_toc_and_guidelines_and_page_header():
    section = find_ownership_section(proxy_text())
    assert section is not None
    assert section.text.startswith("Security Ownership of Certain Beneficial Owners and Management\n")
    assert "Jane Q. Chair (1) | 1,200,000 | *" in section.text
    assert "The Vanguard Group (2) | 91,000,000 | 9.1%" in section.text  # after the page header
    assert "Delinquent Section 16" not in section.text  # cut at the next major heading
    assert "Salary" not in section.text


def test_finder_rejects_weak_matches():
    assert find_ownership_section("Principal Shareholders\n\nWe have none to report.") is None


def test_finder_bare_heading_must_stand_alone():
    text = (
        "Stock ownership guidelines apply to all directors.\n\n"
        + "Stock Ownership\n\n"
        + "\n".join(f"Holder {i} | {i},000 | {i}.0%" for i in range(1, 8))
    )
    section = find_ownership_section(text)
    assert section is not None and section.text.startswith("Stock Ownership\n")


# ------------------------------------------------------------------ fake Claude client


GOOD = {
    "as_of_date": "2025-02-28",
    "shares_outstanding": 1_000_000_000,
    "rows": [
        {"owner_name": "The Vanguard Group", "owner_type": "institution", "role": "holder_5pct",
         "share_class": "Common Stock", "shares": 91_000_000, "percent": 9.1, "under_1pct": False,
         "footnote": "Based on a Schedule 13G/A filed February 13, 2025."},
        {"owner_name": "BlackRock, Inc.", "owner_type": "institution", "role": "holder_5pct",
         "share_class": "Common Stock", "shares": 72_000_000, "percent": 7.2, "under_1pct": False,
         "footnote": None},
        {"owner_name": "Jane Q. Chair", "owner_type": "person", "role": "director",
         "share_class": "Common Stock", "shares": 1_200_000, "percent": None, "under_1pct": True,
         "footnote": "Includes 200,000 shares held by a family trust."},
        {"owner_name": "All directors and executive officers as a group (12 persons)",
         "owner_type": "group", "role": "all_directors_officers_group", "share_class": "Common Stock",
         "shares": 1_700_000, "percent": None, "under_1pct": True, "footnote": None},
    ],
}
BAD = {"as_of_date": None, "shares_outstanding": 1_000_000_000, "rows": [
    {"owner_name": "The Vanguard Group", "owner_type": "institution", "role": "holder_5pct",
     "share_class": None, "shares": 91_000_000, "percent": 191.0, "under_1pct": False, "footnote": None},
]}


class FakeMessages:
    def __init__(self, replies: list, calls: list):
        self.replies, self.calls = replies, calls

    def create(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)])


class FakeClient:
    """Mimics anthropic.Anthropic: messages.create and beta.messages.create."""

    def __init__(self, *replies):
        self.calls: list[dict] = []
        self.messages = FakeMessages(list(replies), self.calls)
        self.beta = SimpleNamespace(messages=self.messages)


class FakeProvider:
    """A non-Claude provider: returns canned dicts (or raises), records the calls."""

    name = "fake"

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def extract(self, section_text, model, company, *, is_fallback):
        self.calls.append({"model": model, "company": company, "is_fallback": is_fallback})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


# ------------------------------------------------------------------ Claude adapter


def test_anthropic_request_shape():
    client = FakeClient(GOOD)
    out = AnthropicProvider(client).extract("section", "claude-haiku-5-5", "Acme", is_fallback=False)
    assert out == GOOD
    call = client.calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": OUTPUT_SCHEMA}
    assert "temperature" not in call and "tool_choice" not in call and "fallbacks" not in call
    assert "<section>\nsection\n</section>" in call["messages"][0]["content"]


def test_anthropic_fallback_call_uses_server_fallbacks():
    client = FakeClient(GOOD)
    AnthropicProvider(client).extract("s", "claude-sonnet-5-5", None, is_fallback=True)
    assert client.calls[0]["fallbacks"] == "default"
    assert client.calls[0]["betas"] == ["server-side-fallback-2026-07-01"]


def test_anthropic_refusal_and_bad_json_are_llm_errors():
    client = FakeClient("not json")
    with pytest.raises(LLMError):
        AnthropicProvider(client).extract("s", "m", None, is_fallback=False)
    client.messages.create = lambda **kw: SimpleNamespace(stop_reason="refusal", content=[])
    with pytest.raises(LLMError):
        AnthropicProvider(client).extract("s", "m", None, is_fallback=False)


def _anthropic_error(cls, status, message):
    import anthropic
    import httpx2

    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return getattr(anthropic, cls)(message, response=httpx2.Response(status, request=req), body=None)


@pytest.mark.parametrize("cls,status,message", [
    ("AuthenticationError", 401, "invalid x-api-key"),
    ("BadRequestError", 400, "Your credit balance is too low to access the Anthropic API."),
])
def test_anthropic_credential_problems_are_unavailable(cls, status, message):
    client = FakeClient(_anthropic_error(cls, status, message))
    with pytest.raises(LLMUnavailable):
        AnthropicProvider(client).extract("s", "m", None, is_fallback=False)


# ------------------------------------------------------------------ provider registry


def test_registry_unknown_provider(monkeypatch):
    from tests.test_milestone1 import make_settings

    with pytest.raises(ConfigError):
        llm_registry.make_provider(make_settings(llm_provider="nope"))


def test_registry_plugs_in_a_new_provider(monkeypatch):
    """What a migration does: register a module:function, set LLM_PROVIDER and LLM_MODEL."""
    from tests.test_milestone1 import make_settings

    fake = FakeProvider(GOOD)
    module = SimpleNamespace(from_settings=lambda settings: fake)
    monkeypatch.setitem(llm_registry.PROVIDERS, "other", "fake_other_module:from_settings")
    monkeypatch.setattr(llm_registry.importlib, "import_module", lambda name: module)
    settings = make_settings(llm_provider="other", llm_model="other-small", llm_fallback_model=None)
    assert llm_registry.make_provider(settings) is fake
    assert llm_registry.models_for(settings) == ("other-small", None)
    with pytest.raises(ConfigError):
        llm_registry.models_for(make_settings(llm_provider="other", llm_model=None))


# ------------------------------------------------------------------ output validation


def test_validate_output_accepts_schema_output():
    clean, problems = validate_output(GOOD)
    assert problems == [] and clean == GOOD


def test_validate_output_normalizes_loose_json():
    loose = {"rows": [{**GOOD["rows"][0], "shares": "91,000,000", "percent": "9.1%", "under_1pct": 0}],
             "shares_outstanding": "1,000,000,000"}
    clean, problems = validate_output(loose)
    assert problems == []
    assert clean["rows"][0]["shares"] == 91_000_000 and clean["rows"][0]["percent"] == 9.1
    assert clean["shares_outstanding"] == 1_000_000_000 and clean["as_of_date"] is None


def test_validate_output_drops_bad_rows():
    bad_role = {**GOOD["rows"][0], "role": "owner"}
    no_name = {k: v for k, v in GOOD["rows"][1].items() if k != "owner_name"}
    clean, problems = validate_output({"rows": [bad_role, no_name, GOOD["rows"][2]]})
    assert len(clean["rows"]) == 1 and len(problems) == 2
    assert validate_output(["not", "an", "object"])[0] is None
    assert validate_output({"table": []})[0] is None


# ------------------------------------------------------------------ checks


def test_check_result():
    assert check_result(GOOD).confidence == 1.0
    assert check_result({"rows": []}).confidence == 0.0
    bad = check_result(BAD)
    assert bad.confidence == pytest.approx(0.1)  # -0.5 range, -0.1 no group row, -0.3 vs outstanding
    assert len(bad.problems) == 3


def test_extractor_retries_with_fallback_and_keeps_better():
    provider = FakeProvider(BAD, GOOD)
    run = pipeline.OwnershipExtractor(provider, "small", "big").run("s", "Acme")
    assert run.model == "big" and run.check.confidence == 1.0
    assert [(c["model"], c["is_fallback"]) for c in provider.calls] == [("small", False), ("big", True)]


def test_extractor_no_retry_when_good():
    provider = FakeProvider(GOOD)
    run = pipeline.OwnershipExtractor(provider, "small", "big").run("s", None)
    assert len(provider.calls) == 1 and run.model == "small"


def test_extractor_survives_bad_json():
    provider = FakeProvider(LLMError("not json"), GOOD)
    run = pipeline.OwnershipExtractor(provider, "h", "s").run("x", None)
    assert run.model == "s" and run.attempts[0]["error"]


def test_extractor_penalizes_dropped_rows():
    partly_bad = {**GOOD, "rows": GOOD["rows"] + [{**GOOD["rows"][0], "role": "owner"}]}
    run = pipeline.OwnershipExtractor(FakeProvider(partly_bad), "h", None).run("x", None)
    assert run.check.confidence == 0.6 and len(run.result["rows"]) == 4  # any problem -> review


# ------------------------------------------------------------------ pipeline


@pytest.fixture
def engine():
    e = db.make_engine("sqlite://")
    db.init_db(e)
    return e


def _add_proxy(engine, tmp_path, acc="0000000001-25-000100"):
    folder = tmp_path / acc
    folder.mkdir()
    (folder / "proxy.htm").write_text((FIX / "proxy_sample.htm").read_text())
    (folder / "manifest.json").write_text(json.dumps({"documents": [{"file": "proxy.htm", "type": "DEF 14A"}]}))
    with engine.begin() as conn:
        if not conn.execute(select(db.companies).where(db.companies.c.cik == 1)).first():
            conn.execute(db.companies.insert().values(cik=1, name="Acme Holdings, Inc."))
        db.add_filing_if_new(conn, acc, 1, "DEF 14A", date(2025, 3, 20))
        db.set_filing_status(conn, acc, "downloaded", raw_dir=str(folder))


def _rows(engine):
    with engine.connect() as conn:
        return conn.execute(
            select(db.ownership_positions, db.owners.c.norm_name)
            .join(db.owners)
            .where(db.ownership_positions.c.method == "llm")
            .order_by(db.ownership_positions.c.id)
        ).all()


def test_proxy_extraction_end_to_end_idempotent(engine, tmp_path):
    _add_proxy(engine, tmp_path)
    llm = pipeline.OwnershipExtractor(FakeProvider(GOOD, GOOD), "h", "s")
    assert pipeline.extract_pending(engine, llm=llm) == {"extracted": 1}
    with engine.begin() as conn:
        filing = conn.execute(select(db.filings)).one()
        pipeline.extract_filing(conn, filing, llm)  # re-run replaces, never duplicates
    rows = _rows(engine)
    assert [r.norm_name for r in rows] == [
        "vanguard group", "blackrock", "jane q chair", "all directors and executive officers as a group",
    ]
    chair = rows[2]
    assert chair.percent is None and chair.under_1pct == 1 and chair.role == "director"
    assert rows[0].as_of_date == date(2025, 2, 28) and rows[0].confidence == 1.0
    assert rows[0].footnote.startswith("Based on a Schedule 13G/A")


def test_proxy_low_confidence_goes_to_review(engine, tmp_path):
    _add_proxy(engine, tmp_path)
    llm = pipeline.OwnershipExtractor(FakeProvider(BAD, BAD), "h", "s")
    assert pipeline.extract_pending(engine, llm=llm) == {"review": 1}


def test_proxy_no_rows_fails(engine, tmp_path):
    _add_proxy(engine, tmp_path)
    empty = {"as_of_date": None, "shares_outstanding": None, "rows": []}
    llm = pipeline.OwnershipExtractor(FakeProvider(empty, empty), "h", "s")
    assert pipeline.extract_pending(engine, llm=llm) == {"failed": 1}


def test_crosscheck_lowers_confidence(engine, tmp_path):
    """Vanguard's own 13G says 5.5%; the proxy table says 9.1% -> confidence 0.6 + a note."""
    _add_proxy(engine, tmp_path)
    with engine.begin() as conn:
        db.add_filing_if_new(conn, "0000000002-25-000001", 1, "SCHEDULE 13G/A", date(2025, 2, 13))
        oid = db.get_or_create_owner(conn, "The Vanguard Group", "vanguard group", "institution")
        db.replace_positions(conn, "0000000002-25-000001", [dict(
            issuer_cik=1, owner_id=oid, role="reporting_person", percent=5.5, shares=55_000_000,
            as_of_date=date(2024, 12, 31), method="xml", source_form="SCHEDULE 13G/A", confidence=1.0)])
    llm = pipeline.OwnershipExtractor(FakeProvider(GOOD), "h", "s")
    pipeline.extract_pending(engine, llm=llm)
    rows = {r.norm_name: r for r in _rows(engine)}
    assert rows["vanguard group"].confidence == 0.6
    assert rows["blackrock"].confidence == 1.0
    with engine.connect() as conn:
        notes = json.loads(conn.execute(
            select(db.filings.c.notes).where(db.filings.c.form_type == "DEF 14A")).scalar_one())
    assert "own 13D/13G" in notes["crosscheck"][0]


def test_unavailable_provider_leaves_filing_waiting(engine, tmp_path):
    _add_proxy(engine, tmp_path)
    llm = pipeline.OwnershipExtractor(FakeProvider(LLMUnavailable("credit balance is too low")), "h", "s")
    assert pipeline.extract_pending(engine, llm=llm) == {"downloaded": 1}
    with engine.connect() as conn:
        assert "credit balance" in conn.execute(select(db.filings.c.error)).scalar_one()

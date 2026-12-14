"""Muse (Meta Model API) adapter: request shape, response parsing, error mapping. No network."""

from __future__ import annotations

import json

import pytest

from secagent.extract.proxy import OUTPUT_SCHEMA, SYSTEM_PROMPT
from secagent.llm import LLMError, LLMUnavailable, validate_output
from secagent.llm.muse_provider import MuseProvider, from_settings

ROW = {"owner_name": "The Vanguard Group", "owner_type": "institution", "role": "holder_5pct",
       "share_class": "Common Stock", "shares": 91_000_000, "percent": 9.1, "under_1pct": False,
       "footnote": None}
GOOD = {"as_of_date": "2025-02-28", "shares_outstanding": None, "rows": [ROW]}


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.text = json.dumps(body)

    def json(self):
        return self._body


def ok(content, finish="stop", refusal=None):
    return FakeResponse(200, {"choices": [{"finish_reason": finish, "message": {
        "role": "assistant", "content": content, "refusal": refusal}}]})


def error(status, code, headers=None):
    return FakeResponse(status, {"error": {"message": "nope", "type": "x", "param": None, "code": code}}, headers)


class FakeSession:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        return self.responses.pop(0)


def provider(*responses):
    session = FakeSession(*responses)
    return MuseProvider("test-key", session=session, sleep=lambda s: None), session


def test_request_shape():
    p, session = provider(ok(json.dumps(GOOD)))
    assert p.extract("SECTION", "muse-spark-1.3", "Acme", is_fallback=False) == GOOD
    call = session.calls[0]
    assert call["url"] == "https://api.meta.ai/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer test-key"
    body = call["json"]
    assert body["model"] == "muse-spark-1.3"
    assert body["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert "<section>\nSECTION\n</section>" in body["messages"][1]["content"]
    assert body["response_format"]["json_schema"]["schema"] == OUTPUT_SCHEMA
    assert "temperature" not in body


@pytest.mark.parametrize("response", [
    ok("not json"), ok("", ), ok(json.dumps(GOOD), finish="length"), ok(None, refusal="I can't help"),
    error(400, "invalid_request"), error(404, "model_not_found"),
])
def test_bad_calls_are_llm_errors(response):
    p, _ = provider(response)
    with pytest.raises(LLMError):
        p.extract("s", "m", None, is_fallback=False)


@pytest.mark.parametrize("status,code", [(401, "invalid_api_key"), (402, "billing_not_configured"), (403, "forbidden")])
def test_credential_and_billing_problems_are_unavailable(status, code):
    p, _ = provider(error(status, code))
    with pytest.raises(LLMUnavailable):
        p.extract("s", "m", None, is_fallback=False)


def test_retries_rate_limits_and_server_errors():
    p, session = provider(error(429, "rate_limit_exceeded", {"Retry-After": "1"}),
                          error(503, "service_overloaded"), ok(json.dumps(GOOD)))
    assert p.extract("s", "m", None, is_fallback=False) == GOOD
    assert len(session.calls) == 3


def test_gives_up_after_max_tries():
    p, session = provider(*[error(500, "server_error")] * 4)
    with pytest.raises(LLMError):
        p.extract("s", "m", None, is_fallback=False)
    assert len(session.calls) == 4


def test_output_passes_shared_validation():
    p, _ = provider(ok(json.dumps(GOOD)))
    clean, problems = validate_output(p.extract("s", "m", None, is_fallback=False))
    assert problems == [] and clean["rows"][0]["owner_name"] == "The Vanguard Group"


def test_from_settings_needs_key(monkeypatch):
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    assert from_settings(None) is None
    monkeypatch.setenv("MODEL_API_KEY", "k")
    assert isinstance(from_settings(None), MuseProvider)

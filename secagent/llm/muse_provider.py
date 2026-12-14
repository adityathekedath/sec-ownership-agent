"""Meta Muse adapter (Meta Model API, https://dev.meta.ai/docs).

Uses the OpenAI-compatible Chat Completions endpoint with plain `requests` (already a
dependency), so no extra SDK is needed. Facts used, from Meta's docs (checked 2026-12-14):
  - base URL https://api.meta.ai/v1, header `Authorization: Bearer $MODEL_API_KEY`
  - POST /chat/completions with response_format {"type": "json_schema", ...}: decoding is
    constrained to the schema
  - Muse Spark is tuned for the default temperature (1.0), so temperature is not sent
  - errors: 401 invalid key, 402 no credit/billing, 403 no access to the model,
    404 unknown model, 429 rate limit, 5xx retryable (honor Retry-After)
NOT YET TESTED against the live API: run the live check in docs/HANDOFF_FOR_MUSE.md first.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Callable

import requests

from secagent.config import Settings
from secagent.llm.base import OUTPUT_SCHEMA, SYSTEM_PROMPT, LLMError, LLMUnavailable, user_message

BASE_URL = "https://api.meta.ai/v1"
DEFAULT_MODEL = "muse-spark-1.3"
DEFAULT_FALLBACK_MODEL = "muse-wonder-1.0"
MAX_TRIES = 4
TIMEOUT_SECONDS = 300


class MuseProvider:
    name = "muse"
    method = "llm"

    def __init__(
        self,
        api_key: str,
        base_url: str = BASE_URL,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        self.sleep = sleep

    def _body(self, section_text: str, model: str, company: str | None) -> dict[str, Any]:
        return {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_message(section_text, company)},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "ownership_table", "schema": OUTPUT_SCHEMA},
            },
        }

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        for attempt in range(MAX_TRIES):
            try:
                resp = self.session.post(url, json=body, headers=headers, timeout=TIMEOUT_SECONDS)
            except requests.RequestException as exc:
                if attempt == MAX_TRIES - 1:
                    raise LLMError(f"network error: {exc}") from exc
                self.sleep(5 * 2**attempt)
                continue
            if resp.status_code == 200:
                return resp.json()
            message = _error_message(resp)
            if resp.status_code in (401, 402, 403):
                raise LLMUnavailable(f"Meta Model API {resp.status_code}: {message}")
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == MAX_TRIES - 1:
                    raise LLMError(f"Meta Model API {resp.status_code} after {MAX_TRIES} tries: {message}")
                self.sleep(_retry_after(resp) or 5 * 2**attempt)
                continue
            raise LLMError(f"Meta Model API {resp.status_code}: {message}")
        raise LLMError("unreachable")

    def extract(self, section_text: str, model: str, company: str | None, *, is_fallback: bool) -> dict[str, Any]:
        data = self._post(self._body(section_text, model, company))
        try:
            choice = data["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected response shape: {str(data)[:200]}") from exc
        if message.get("refusal"):
            raise LLMError(f"model declined: {message['refusal']}")
        if choice.get("finish_reason") == "length":
            raise LLMError("response hit the output limit before the JSON was complete")
        content = message.get("content")
        if not content:
            raise LLMError("empty response")
        try:
            return json.loads(content)
        except json.JSONDecodeError as exc:
            raise LLMError(f"response is not JSON: {exc}") from exc


def _error_message(resp: requests.Response) -> str:
    try:
        err = resp.json().get("error", {})
        return f"{err.get('code') or err.get('type')}: {err.get('message')}"[:300]
    except ValueError:
        return resp.text[:300]


def _retry_after(resp: requests.Response) -> float | None:
    try:
        return float(resp.headers.get("Retry-After", ""))
    except ValueError:
        return None


def from_settings(settings: Settings) -> MuseProvider | None:
    """MODEL_API_KEY from .env / environment; None when it is missing."""
    key = os.environ.get("MODEL_API_KEY", "").strip()
    if not key:
        return None
    return MuseProvider(key, base_url=os.environ.get("MODEL_API_BASE_URL", BASE_URL))

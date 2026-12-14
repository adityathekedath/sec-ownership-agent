"""Claude adapter (the default provider). The only file that imports the `anthropic` SDK."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from secagent.config import Settings
from secagent.llm.base import OUTPUT_SCHEMA, SYSTEM_PROMPT, LLMError, LLMUnavailable, user_message

DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_FALLBACK_MODEL = "claude-sonnet-5-5"
SERVER_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _response_json(response: Any) -> dict[str, Any]:
    if getattr(response, "stop_reason", None) == "refusal":
        raise LLMError("model declined the request")
    if getattr(response, "stop_reason", None) == "max_tokens":
        raise LLMError("response hit max_tokens before the JSON was complete")
    text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), None)
    if text is None:
        raise LLMError("no text block in response")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"response is not JSON: {exc}") from exc


class AnthropicProvider:
    """Structured outputs (output_config.format) guarantee schema-valid JSON.

    Forced tool_choice and temperature are not used: current Claude models reject them.
    On the fallback (Sonnet) call, server-side fallbacks re-run a safety decline on another model.
    """

    name = "anthropic"
    method = "llm"

    def __init__(self, client: Any) -> None:
        self.client = client

    def extract(self, section_text: str, model: str, company: str | None, *, is_fallback: bool) -> dict[str, Any]:
        import anthropic

        params: dict[str, Any] = {
            "model": model,
            "max_tokens": 16000,
            "system": SYSTEM_PROMPT,
            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
            "messages": [{"role": "user", "content": user_message(section_text, company)}],
        }
        try:
            if is_fallback and not model.startswith("claude-haiku"):
                response = self.client.beta.messages.create(
                    betas=[SERVER_FALLBACK_BETA], fallbacks="default", **params
                )
            else:
                response = self.client.messages.create(**params)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise LLMUnavailable(f"Anthropic API refused the credentials: {exc}") from exc
        except anthropic.BadRequestError as exc:
            if "credit balance" in str(exc).lower():
                raise LLMUnavailable("Anthropic API credit balance is too low") from exc
            raise LLMError(str(exc)) from exc
        except anthropic.APIError as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc
        return _response_json(response)


def _has_cli_profile() -> bool:
    if os.environ.get("ANTHROPIC_PROFILE") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "anthropic"
    return config.is_dir() and any(config.iterdir())


def from_settings(settings: Settings) -> AnthropicProvider | None:
    """ANTHROPIC_API_KEY, else an `ant auth login` profile; None when neither exists."""
    import anthropic

    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        return AnthropicProvider(anthropic.Anthropic(api_key=key))
    if _has_cli_profile():
        return AnthropicProvider(anthropic.Anthropic())
    return None

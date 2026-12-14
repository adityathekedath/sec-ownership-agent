"""Settings (from env vars / .env) and the SEC form type sets."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

from dotenv import load_dotenv

FORMS_10K: frozenset[str] = frozenset({"10-K", "10-K/A", "10-K405"})
FORMS_PROXY: frozenset[str] = frozenset({"DEF 14A"})
FORMS_13D: frozenset[str] = frozenset({"SC 13D", "SC 13D/A", "SCHEDULE 13D", "SCHEDULE 13D/A"})
FORMS_13G: frozenset[str] = frozenset({"SC 13G", "SC 13G/A", "SCHEDULE 13G", "SCHEDULE 13G/A"})
FORMS_SCHEDULE13: frozenset[str] = FORMS_13D | FORMS_13G
WANTED_FORMS: frozenset[str] = FORMS_10K | FORMS_PROXY | FORMS_SCHEDULE13


class ConfigError(RuntimeError):
    """A required setting is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    sec_user_agent: str | None
    sec_requests_per_second: float
    database_url: str
    raw_dir: str
    llm_provider: str
    llm_model: str | None
    llm_fallback_model: str | None
    download_workers: int = 4

    def require_user_agent(self) -> str:
        """Return the SEC User-Agent, or refuse to run without a name and email."""
        ua = (self.sec_user_agent or "").strip()
        if not ua or "@" not in ua:
            raise ConfigError(
                'SEC_USER_AGENT must be set to a name and email, e.g. "Jane Doe jane@example.com"'
            )
        return ua


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().strip('"').strip("'")


def load_settings() -> Settings:
    """Read settings from the environment (after loading .env, without overriding real env vars)."""
    load_dotenv(override=False)
    rps = float(_env("SEC_REQUESTS_PER_SECOND", "8") or 8)
    if not 0 < rps <= 10:
        raise ConfigError("SEC_REQUESTS_PER_SECOND must be > 0 and <= 10 (SEC limit)")
    provider = (_env("LLM_PROVIDER", "rules") or "rules").lower()
    return Settings(
        sec_user_agent=_env("SEC_USER_AGENT"),
        sec_requests_per_second=rps,
        database_url=_env("DATABASE_URL", "sqlite:///data/secagent.db") or "",
        raw_dir=_env("RAW_DIR", "data/raw") or "",
        llm_provider=provider,
        # ANTHROPIC_MODEL / ANTHROPIC_FALLBACK_MODEL (the brief's names) still work for Claude.
        llm_model=_env("LLM_MODEL") or (_env("ANTHROPIC_MODEL") if provider == "anthropic" else None),
        llm_fallback_model=_env("LLM_FALLBACK_MODEL")
        or (_env("ANTHROPIC_FALLBACK_MODEL") if provider == "anthropic" else None),
        download_workers=max(1, min(8, int(_env("SEC_DOWNLOAD_WORKERS", "4") or 4))),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()

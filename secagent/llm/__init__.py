"""Providers for the proxy ownership table: the free code reader ("rules", the default) or an
AI model ("muse", "anthropic"). See docs/LLM_PROVIDERS.md to add one.

Each entry maps an LLM_PROVIDER value to "module:function". The function takes Settings and
returns a provider (secagent.llm.base.OwnershipLLM) or None when its credentials are missing.
Modules are imported only when chosen, so unused vendor SDKs need not be installed.
"""

from __future__ import annotations

import importlib

from secagent.config import ConfigError, Settings
from secagent.llm.base import LLMError, LLMUnavailable, OwnershipLLM, user_message, validate_output

PROVIDERS: dict[str, str] = {
    "rules": "secagent.llm.rules_provider:from_settings",
    "anthropic": "secagent.llm.anthropic_provider:from_settings",
    "muse": "secagent.llm.muse_provider:from_settings",
}

# Model defaults per provider, used when LLM_MODEL / LLM_FALLBACK_MODEL are unset.
DEFAULT_MODELS: dict[str, tuple[str, str]] = {
    "rules": ("rules", None),
    "anthropic": ("claude-haiku-5-5", "claude-sonnet-5-5"),
    "muse": ("muse-spark-1.3", "muse-wonder-1.0"),
}


def make_provider(settings: Settings) -> OwnershipLLM | None:
    if settings.llm_provider not in PROVIDERS:
        raise ConfigError(f"LLM_PROVIDER {settings.llm_provider!r} is not one of {sorted(PROVIDERS)}")
    module, func = PROVIDERS[settings.llm_provider].split(":")
    return getattr(importlib.import_module(module), func)(settings)


def models_for(settings: Settings) -> tuple[str, str | None]:
    """(main model, fallback model or None)."""
    defaults = DEFAULT_MODELS.get(settings.llm_provider, (None, None))
    model = settings.llm_model or defaults[0]
    if not model:
        raise ConfigError(f"set LLM_MODEL for provider {settings.llm_provider!r}")
    return model, settings.llm_fallback_model or defaults[1]


__all__ = [
    "PROVIDERS", "DEFAULT_MODELS", "make_provider", "models_for",
    "LLMError", "LLMUnavailable", "OwnershipLLM", "user_message", "validate_output",
]

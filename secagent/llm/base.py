"""The contract every LLM provider meets. Nothing here depends on a vendor SDK."""

from __future__ import annotations

from typing import Any, Protocol

from secagent.extract.html_text import parse_number
from secagent.extract.proxy import OUTPUT_SCHEMA, ROLES, SYSTEM_PROMPT  # noqa: F401  (re-exported for adapters)

# Roles a provider may return: the brief's five, plus director_or_officer for tables that do
# not say who is a director and who is an officer (used by the free rules reader).
ROW_ROLES = frozenset(ROLES) | {"director_or_officer"}


class LLMUnavailable(RuntimeError):
    """Credentials missing or refused, or no credit: stop calling and leave filings `downloaded`."""


class LLMError(RuntimeError):
    """One call failed (bad JSON, refusal, timeout, server error): try the fallback model."""


class OwnershipLLM(Protocol):
    """A provider turns one ownership section into a dict shaped like OUTPUT_SCHEMA."""

    name: str
    method: str  # saved in ownership_positions.method: 'llm' for AI providers, 'text' for code

    def extract(self, section_text: str, model: str, company: str | None, *, is_fallback: bool) -> dict[str, Any]:
        """Call the model with SYSTEM_PROMPT + user_message(); return the parsed JSON object.

        Raise LLMUnavailable for credential/billing problems, LLMError for anything else that
        went wrong with this one call. is_fallback is True on the retry with the stronger model.
        """
        ...


def user_message(section_text: str, company: str | None) -> str:
    """The user turn every provider sends (keep prompts identical across providers)."""
    intro = f"Company: {company}\n\n" if company else ""
    return (
        f"{intro}<section>\n{section_text}\n</section>\n\n"
        "Extract every row of the beneficial ownership table above."
    )


_OWNER_TYPES = {"person", "institution", "group"}
_ROW_KEYS = ("owner_name", "owner_type", "role", "share_class", "shares", "percent", "under_1pct", "footnote")


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return parse_number(value)  # '1,200,000' or '8.1%' from providers without strict schemas
    return None


def validate_output(result: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """Check (and lightly normalize) a provider's output against OUTPUT_SCHEMA.

    Claude's structured outputs already guarantee the shape; providers that only promise
    'JSON mode' may not, so every result goes through here. Returns (clean result, problems).
    """
    if not isinstance(result, dict):
        return None, ["output is not a JSON object"]
    rows = result.get("rows")
    if not isinstance(rows, list):
        return None, ["output has no 'rows' list"]
    problems: list[str] = []
    clean_rows: list[dict[str, Any]] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            problems.append(f"row {i} is not an object")
            continue
        missing = [k for k in _ROW_KEYS if k not in row]
        name = row.get("owner_name")
        if missing or not isinstance(name, str) or not name.strip():
            problems.append(f"row {i} missing {missing or ['owner_name']}")
            continue
        if row["role"] not in ROW_ROLES or row["owner_type"] not in _OWNER_TYPES:
            problems.append(f"row {i} ({name}) has role {row['role']!r} / owner_type {row['owner_type']!r}")
            continue
        clean = {k: row[k] for k in _ROW_KEYS}
        for key in ("shares", "percent"):
            if clean[key] is not None:
                clean[key] = _number(clean[key])
                if clean[key] is None:
                    problems.append(f"row {i} ({name}) {key} {row[key]!r} is not a number")
        clean["under_1pct"] = bool(clean["under_1pct"])
        clean_rows.append(clean)
    as_of = result.get("as_of_date")
    warnings = result.get("warnings") or []
    problems += [str(w) for w in warnings if isinstance(w, str)]
    return {
        "as_of_date": as_of if isinstance(as_of, str) else None,
        "shares_outstanding": _number(result.get("shares_outstanding")),
        "rows": clean_rows,
    }, problems

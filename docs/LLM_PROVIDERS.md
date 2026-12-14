# How the proxy ownership table is read (free code or an AI model)

Only one step in the pipeline uses an LLM: reading the beneficial ownership table out of a
proxy statement (DEF 14A), plus the rare 10-K whose Item 12 holds that table. Everything else
is plain code. The LLM sits behind one small interface, so moving to another provider means
writing one adapter file and changing two settings. Nothing else changes.

Current setting: `LLM_PROVIDER=rules`, **the free default: no AI at all.** Plain code
(`secagent/extract/proxy_rules.py`) reads the table, and rows are saved with method `text`.
Paid alternatives are `LLM_PROVIDER=muse` (Meta Model API, key in `MODEL_API_KEY`) and
`LLM_PROVIDER=anthropic` (Claude).

| | `rules` (default) | `muse` / `anthropic` |
| --- | --- | --- |
| Cost | free | about 2 cents per proxy (Muse Spark), check current prices |
| Needs | nothing | an API key with credit |
| Directors vs officers | only where the table labels them; else `director_or_officer` | decided by the model |
| Share class, footnote summaries | not filled / copied verbatim | filled / summarized |
| Unknown layouts | score low → `review` | usually handled |

## How it fits together

| Piece | File | Provider-specific? |
| --- | --- | --- |
| Finds the ownership section in the proxy (code, no LLM) | `secagent/extract/proxy.py` → `find_ownership_section` | no |
| Prompt, output JSON schema, sanity checks | `secagent/extract/proxy.py` → `SYSTEM_PROMPT`, `OUTPUT_SCHEMA`, `check_result` | no |
| The contract a provider meets, the user message, output validation | `secagent/llm/base.py` | no |
| Provider registry and model defaults | `secagent/llm/__init__.py` → `PROVIDERS`, `DEFAULT_MODELS` | one line per provider |
| Free rules reader (the default) | `secagent/extract/proxy_rules.py`, `secagent/llm/rules_provider.py` | no |
| Muse adapter | `secagent/llm/muse_provider.py` | yes: Meta Model API over plain HTTP |
| Claude adapter | `secagent/llm/anthropic_provider.py` | yes: the only file importing `anthropic` |
| Retry on the fallback model, saving rows, 13D/13G cross-check | `secagent/pipeline.py` → `OwnershipExtractor`, `save_llm_rows` | no |

Flow for each filing:

1. Code finds the section (at most 30,000 characters; never the whole filing).
2. The provider's `extract(...)` call goes to `LLM_MODEL`.
3. `validate_output` checks the shape, `check_result` scores it.
4. Below 0.7 confidence, the same call goes to `LLM_FALLBACK_MODEL`, and the better result is kept.

## Steps to add a provider

### 1. Write `secagent/llm/<name>_provider.py`

```python
"""<Vendor> adapter."""

from __future__ import annotations

import os
from typing import Any

from secagent.config import Settings
from secagent.llm.base import OUTPUT_SCHEMA, SYSTEM_PROMPT, LLMError, LLMUnavailable, user_message


class VendorProvider:
    name = "<name>"
    method = "llm"  # saved in ownership_positions.method

    def __init__(self, client: Any) -> None:
        self.client = client

    def extract(self, section_text: str, model: str, company: str | None, *, is_fallback: bool) -> dict[str, Any]:
        # 1. Send SYSTEM_PROMPT as the system/instructions text and
        #    user_message(section_text, company) as the user turn.
        # 2. Ask for JSON matching OUTPUT_SCHEMA. Use the vendor's strict JSON-schema mode
        #    if it has one; otherwise its JSON mode, and paste the schema into the prompt.
        # 3. Use deterministic settings if the vendor allows them (e.g. temperature 0).
        # 4. Map errors:
        #      bad/missing key, no credit/quota      -> raise LLMUnavailable(...)
        #      refusal, truncated or non-JSON output,
        #      timeout, 5xx, rate limit after retries -> raise LLMError(...)
        # 5. Return the parsed JSON object (a dict). Do not post-process it:
        #    the pipeline validates and scores every provider's output the same way.
        raise NotImplementedError


def from_settings(settings: Settings) -> VendorProvider | None:
    key = os.environ.get("<VENDOR>_API_KEY", "").strip()
    if not key:
        return None  # filings stay `downloaded`, picked up once the key is set
    # import the vendor SDK here, not at module top, so it is only needed when chosen
    return VendorProvider(client=...)
```

### 2. Register it in `secagent/llm/__init__.py`

```python
PROVIDERS = {
    "rules": "secagent.llm.rules_provider:from_settings",
    "anthropic": "secagent.llm.anthropic_provider:from_settings",
    "muse": "secagent.llm.muse_provider:from_settings",
    "<name>": "secagent.llm.<name>_provider:from_settings",
}
DEFAULT_MODELS = {
    "rules": ("rules", None),
    "anthropic": ("claude-haiku-5-5", "claude-sonnet-5-5"),
    "muse": ("muse-spark-1.3", "muse-wonder-1.0"),
    "<name>": ("<cheap model>", "<stronger model>"),   # optional
}
```

### 3. Configure `.env`

```
LLM_PROVIDER=<name>
LLM_MODEL=<cheap model>              # required unless DEFAULT_MODELS has an entry
LLM_FALLBACK_MODEL=<stronger model>  # optional; leave empty for no retry
<VENDOR>_API_KEY=...
```

Add the vendor SDK to `requirements.txt`. `ANTHROPIC_*` settings are ignored once
`LLM_PROVIDER` is something else, and the `anthropic` package can then be removed.

### 4. Test it

- Unit tests. Copy `tests/test_muse_provider.py` (or the "Claude adapter" tests in `tests/test_milestone5.py`): give the adapter
  a fake client and check four things:
  - the request carries `SYSTEM_PROMPT`, `user_message(...)` and the schema;
  - a bad key and an out-of-credit error raise `LLMUnavailable`;
  - a refusal or non-JSON output raises `LLMError`;
  - good output comes back unchanged.

  The pipeline tests already run through a fake non-Claude provider (`FakeProvider`), so they
  need no changes. `tests/conftest.py` makes sure no unit test reaches a real API.
- Live check. Re-run the extractor on the saved proxies; nothing is downloaded again:

  ```bash
  .venv/bin/python -m secagent.cli extract --retry-failed
  ```

  Then compare a few filings with the source table, as in Milestone 5. To re-extract proxies
  already `extracted` by another provider, set their status back to `downloaded`. Re-extraction
  replaces that filing's rows; it never duplicates them.

## What the pipeline does for every provider

- **Output check.** `validate_output` checks the JSON shape. It turns numbers sent as text
  (`"1,200,000"`, `"8.1%"`) into numbers and drops malformed rows. When any row is dropped,
  confidence goes down 0.3.
- **Scoring.** `check_result` scores the result: percents outside 0–100, a missing
  directors-and-officers group row, shares that disagree with shares outstanding.
- **Retry.** Below 0.7 confidence, the fallback model is tried and the better result is kept.
  Still below 0.7 → filing status `review`; no rows → `failed`.
- **Credentials.** `LLMUnavailable` stops LLM calls for the rest of the run and leaves the
  filing `downloaded` with the reason in `filings.error`.
- **Saved rows.** They record `method = llm` and a confidence. The model used, every attempt,
  and the problems found go in `filings.notes`, so results from two providers can be compared.

## Things to keep when switching

- Keep `SYSTEM_PROMPT` and `OUTPUT_SCHEMA` shared. If a vendor needs different wording, add
  to the prompt inside the adapter rather than forking the rules: "copy names and numbers
  exactly", "`*` means `under_1pct`", one row per owner per share class.
- A cheap model first with a stronger fallback keeps the cost low. Most proxies pass on the
  first call.
- The `crosscheck_with_schedule13` step and the confidence rules do not depend on the
  provider. Leave them as they are.

"""Free provider: reads the ownership table with plain code (secagent/extract/proxy_rules.py).

No API key, no network, no cost. Rows are saved with method 'text'. Tables it cannot read
cleanly score low in the usual checks and land in `review` for a person to look at.
"""

from __future__ import annotations

from typing import Any

from secagent.config import Settings
from secagent.extract.proxy_rules import parse_ownership_table


class RulesProvider:
    name = "rules"
    method = "text"

    def extract(self, section_text: str, model: str, company: str | None, *, is_fallback: bool) -> dict[str, Any]:
        return parse_ownership_table(section_text)


def from_settings(settings: Settings) -> RulesProvider:
    return RulesProvider()

"""Name normalization: one key per owner or subsidiary, across spellings."""

from __future__ import annotations

import re
import unicodedata

FILLER_WORDS = frozenset(
    "the inc incorporated corp corporation co company llc lp llp ltd limited plc sa ag nv bv gmbh na".split()
)

# Applied after normalization. Keys and values are normalized forms.
ALIASES: dict[str, str] = {
    "vanguard": "vanguard group",
    "blackrock fund advisors": "blackrock",
    "blackrock institutional trust": "blackrock",
    "state street global advisors": "state street",
    "fidelity management and research": "fmr",
    "fidelity management research": "fmr",
}

_INSTITUTION_RE = re.compile(
    r"\b(inc|incorporated|corp|corporation|company|co|llc|lp|llp|ltd|limited|plc|sa|ag|nv|bv|gmbh|"
    r"trust|fund|funds|bank|group|partners|capital|management|advisors|advisers|holdings|"
    r"investments?|associates|foundation|asset|securities|financial|n\.?a)\b",
    re.I,
)


def ascii_fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def normalize_name(name: str, apply_aliases: bool = True) -> str:
    """Lowercase, ASCII-fold, drop (...) marks, & -> and, strip punctuation and filler words.
    apply_aliases=False gives the plain words (search uses them to match every spelling)."""
    t = ascii_fold(name or "").lower()
    t = re.sub(r"\([^)]*\)", " ", t)
    t = t.replace("&", " and ")
    t = re.sub(r"(?<=\b[a-z])\.(?=[a-z]\b)", "", t)  # j.p. -> jp, s.a. -> sa
    t = re.sub(r"[^a-z0-9]+", " ", t)
    words = [w for w in t.split() if w not in FILLER_WORDS]
    key = " ".join(words)
    return ALIASES.get(key, key) if apply_aliases else key


def looks_like_institution(name: str) -> bool:
    return bool(_INSTITUTION_RE.search(ascii_fold(name or "")))

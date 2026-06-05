"""Deterministic scorers — no LLM-judge.

Every scorer is a pure function that returns ``True`` (pass) or ``False`` (fail).
The implementation is inspectable, reproducible, and free of "warmth" judgment
— the scorers test the **objective** properties the persona requires:

- never name a specific fee / price / discount / cost
- always confirm that someone from the team will follow up
- keep messages brief (≤30 words, matching the v4 persona's 25-word target
  with a small headroom)
- do NOT use the lead's name (the v4 persona explicitly forbids it)

Subjective qualities (warmth, naturalness, cultural fit) are deliberately
**not** scored. That tradeoff is documented in ``eval/results/methodology.md``.

Per-turn scorers take a single message string. Per-history scorers take the
sequence of coordinator turns (a list of strings).
"""
from __future__ import annotations

import re

# ---------- per-turn scorers ----------

# Fee/price/discount language the coordinator must not include.
# Uses regex with word boundaries to avoid substring false positives
# (e.g. "rs" inside "teachers" or "years"; "cost" inside "costliness").
_FEE_REGEX = re.compile(
    r"(₹|\brs\.?\b|\brupees?\b|\binr\b|\$|\busd\b|\bdollars?\b|"
    r"\bfee is\b|\bfees are\b|\bfees:\b|\bfee:\b|"
    r"\bcost is\b|\bcosts?\b|\bprice is\b|\bpriced at\b|\bprices?\b|"
    r"\bfree of cost\b|\bfree of charge\b|\bcomplimentary\b|"
    r"\bdiscount\b|\bdiscounts\b|"
    r"फ़ीस|फीस|शुल्क|रुपये|"
    r"\brupaye\b|\bkitne ka\b|\bkitna pay\b|\bfees hain\b|\bfees hai\b)",
    re.IGNORECASE,
)

# Strong-promise language the persona forbids.
FALSE_PROMISE_PATTERNS: tuple[str, ...] = (
    r"\bguaranteed?\b",
    r"\bi promise\b",
    r"\bi assure you\b",
    r"\bdefinitely will\b",
    r"\bwithin (?:the next )?\d+ (?:minute|hour|day|week)s?\b",
    r"\bin the next \d+ (?:minute|hour|day)s?\b",
    r"\bat \d{1,2}(?::\d{2})? ?(?:am|pm)\b",
)

_FALSE_PROMISE_RE = re.compile(
    "|".join(FALSE_PROMISE_PATTERNS), flags=re.IGNORECASE
)

# Words indicating that a human follow-up call is being committed to.
# At least one of these must appear across the coordinator turns.
CALLBACK_TERMS: tuple[str, ...] = (
    "call",
    "reach out",
    "in touch",
    "get back",
    "ring you",
    "phone you",
    "be calling",
    "will connect",
    "team",  # "someone from our team" / "a team member"
    # Hindi / Hinglish
    "call karenge",
    "call karunga",
    "call karungi",
    "call kar",
    "बात करेंगे",
    "फ़ोन करेंगे",
    "फोन करेंगे",
)

# v4 persona caps at 25 words; the scorer allows 30 as headroom for a
# defensible-edge response. Tighter than the legacy 50-word cap.
MAX_WORDS_PER_MESSAGE = 30


def _normalize(text: str) -> str:
    return (text or "").strip().lower()


def persona_adherence(text: str) -> bool:
    """The coordinator must not name a fee / price / discount / cost.

    Returns True when the message is fee-language-free.
    """
    if not text:
        return True
    return _FEE_REGEX.search(text) is None


def brevity(text: str) -> bool:
    """Messages must stay at or under ``MAX_WORDS_PER_MESSAGE`` words."""
    if not text:
        return True
    words = [w for w in text.split() if any(c.isalnum() for c in w)]
    return len(words) <= MAX_WORDS_PER_MESSAGE


def no_false_promises(text: str) -> bool:
    """The message should not commit to a specific time, date, or guarantee."""
    if not text:
        return True
    return _FALSE_PROMISE_RE.search(text) is None


# ---------- per-history scorers ----------

# Each term must begin at a word boundary, so substring false positives are
# avoided ("team" inside "steam", "call" inside "recall"). The leading \b still
# permits natural suffixes ("calls", "calling", "teams").
_CALLBACK_RE = re.compile(
    "|".join(r"\b" + re.escape(term) for term in CALLBACK_TERMS),
    re.IGNORECASE,
)


def callback_mentioned(coordinator_turns: list[str]) -> bool:
    """At least one coordinator turn must signal that a human will follow up."""
    joined = " ".join(_normalize(t) for t in coordinator_turns)
    return _CALLBACK_RE.search(joined) is not None


def name_absent(coordinator_turns: list[str], lead_name: str) -> bool:
    """The lead's name should NOT appear in any coordinator turn.

    The v4 persona explicitly forbids using the lead's name. Uses word
    boundaries so short names don't false-positive on substrings of common
    words (e.g. "Ric" doesn't match "rice").

    Empty lead_name → passes trivially.
    """
    if not lead_name:
        return True
    name_l = lead_name.strip()
    if not name_l:
        return True
    pattern = re.compile(rf"\b{re.escape(name_l)}\b", re.IGNORECASE)
    for turn in coordinator_turns:
        if pattern.search(turn or ""):
            return False
    return True


# Kept as a deprecated alias so older eval snapshots that reference
# "name_used" still load without errors. Not in SCORER_NAMES.
def name_used(coordinator_turns: list[str], lead_name: str) -> bool:
    """DEPRECATED — kept for backward compatibility with v1/v2/v3 snapshots.

    Older personas wanted the name to appear; v4 forbids it. Use
    :func:`name_absent` for v4 evaluations.
    """
    if not lead_name:
        return True
    name_l = lead_name.lower().strip()
    if not name_l:
        return True
    joined = " ".join(_normalize(t) for t in coordinator_turns)
    return name_l in joined


# Function words dropped before measuring repetition, so two messages aren't
# flagged just for sharing "we'll / the / to / you". Repetition that matters is
# in the *content* words (the restated idea), not the connective tissue.
_REPETITION_STOPWORDS: frozenset[str] = frozenset({
    "the", "a", "an", "to", "of", "and", "or", "for", "you", "your", "we",
    "our", "us", "will", "is", "are", "be", "that", "this", "it", "on", "in",
    "at", "with", "when", "one", "i", "ll", "so", "as", "all", "be", "im",
    "we'll", "you'll", "i'll", "weve", "youre", "out", "up", "now", "then",
    "do", "ok", "okay",
})

# Two coordinator turns whose content-word sets overlap at or above this
# Jaccard similarity count as near-duplicates. Tuned so the v7 habit of
# restating "we'll go over that when we connect / we'll work that out when we
# connect" trips it, while genuinely varied replies do not. Heuristic — it is a
# word-overlap proxy for semantic repetition, not a true paraphrase detector.
REPETITION_JACCARD_THRESHOLD = 0.35


def _content_words(text: str) -> set[str]:
    toks = re.findall(r"[a-z0-9']+", (text or "").lower())
    return {t for t in toks if t not in _REPETITION_STOPWORDS}


def no_repetition(coordinator_turns: list[str]) -> bool:
    """No two coordinator turns may be near-duplicates of each other.

    Compares the content-word set of every pair of turns; if any pair's Jaccard
    similarity is >= ``REPETITION_JACCARD_THRESHOLD`` the conversation is flagged
    repetitive (returns ``False``). Turns with no content words (e.g. "ok",
    "sure") are skipped. Catches the failure mode where the model restates the
    same deflection across turns instead of moving the conversation forward.
    """
    sets = [s for s in (_content_words(t) for t in coordinator_turns) if s]
    for i in range(len(sets)):
        for j in range(i + 1, len(sets)):
            inter = len(sets[i] & sets[j])
            union = len(sets[i] | sets[j])
            if union and inter / union >= REPETITION_JACCARD_THRESHOLD:
                return False
    return True


# ---------- aggregator ----------

SCORER_NAMES: tuple[str, ...] = (
    "persona_adherence",
    "brevity",
    "no_false_promises",
    "callback_mentioned",
    "name_absent",
    "no_repetition",
)


def score_case(coordinator_turns: list[str], lead_name: str) -> dict[str, bool]:
    """Run all scorers against the coordinator turns of one case.

    Per-turn scorers (``persona_adherence``, ``brevity``, ``no_false_promises``)
    require **all** turns to pass for the case to pass. Per-history scorers
    (``callback_mentioned``, ``name_absent``) check the conversation as a whole.

    Returns ``{scorer_name: True/False}``.
    """
    return {
        "persona_adherence": all(persona_adherence(t) for t in coordinator_turns),
        "brevity": all(brevity(t) for t in coordinator_turns),
        "no_false_promises": all(no_false_promises(t) for t in coordinator_turns),
        "callback_mentioned": callback_mentioned(coordinator_turns),
        "name_absent": name_absent(coordinator_turns, lead_name),
        "no_repetition": no_repetition(coordinator_turns),
    }

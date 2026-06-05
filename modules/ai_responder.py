"""LLM-driven response generation with deliberate context engineering.

``build_context()`` assembles a 5-section ordered context block:

1. **Persona** — static for the conversation (from prompts/responder_v{N}.md)
2. **Lead context** — static per lead (resolved name + program; not raw Meta metadata)
3. **Conversation history** — grows each turn
4. **Constraint** — dynamic (turns remaining, etc.)
5. **Task** — what the model should do right now

Section ordering is deliberate. Transformers attend more strongly to content
near the end of the context window, so the dynamic ``CONSTRAINT`` and ``TASK``
sections come last. ``PERSONA`` is first so it frames everything that follows.
Lead context and history sit in between.

``generate_response()`` calls the active LLM provider via :mod:`modules.llm_client`
— this module never imports a vendor SDK directly. ``detect_language()`` uses
the offline ``langdetect`` library, with results cached in
``ConversationState.detected_language`` so subsequent turns skip detection.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from modules.exceptions import GenerationError

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path("prompts")
LANGUAGE_LABELS: tuple[str, ...] = ("english", "hindi", "hinglish")


def _load_prompt(version: str) -> str:
    """Load ``prompts/responder_v{version}.md`` as a template string."""
    path = PROMPTS_DIR / f"responder_{version}.md"
    if not path.exists():
        raise GenerationError(
            f"Prompt template not found: {path}. "
            f"Expected one of: v1, v2, v3, v4, v5, v6, v7, v8."
        )
    return path.read_text(encoding="utf-8")


def _format_history(history: list[dict]) -> str:
    """Render history as alternating ``Coordinator:`` / ``Lead:`` lines."""
    if not history:
        return "(No conversation yet — this will be the opening message.)"
    lines = []
    for turn in history:
        role = turn.get("role", "")
        text = (turn.get("text") or "").strip()
        speaker = "Coordinator" if role == "coordinator" else "Lead"
        lines.append(f"{speaker}: {text}")
    return "\n".join(lines)


def _read_field(obj: Any, *names: str) -> str:
    """Read the first non-empty field from ``obj`` (dataclass or dict)."""
    for name in names:
        if isinstance(obj, dict):
            val = obj.get(name)
        else:
            val = getattr(obj, name, None)
        if val:
            return str(val)
    return ""


def _known_facts_section(config: Any, program: str) -> str:
    """Render the operator-supplied known facts relevant to this lead.

    Pulls the global ``calling_window`` plus the per-program ``format`` /
    ``description`` / ``eligibility`` for ``program`` (falling back to
    ``default``). Empty fields are skipped. Returns "" when nothing is set, so
    the caller can omit the section entirely. See ``config.yaml: known_facts``.
    """
    facts = getattr(config, "known_facts", None) or {}
    lines: list[str] = []

    calling_window = str(facts.get("calling_window") or "").strip()
    if calling_window:
        lines.append(f"- Our team calls during: {calling_window}")

    programs = facts.get("programs") or {}
    pf = programs.get(program) or facts.get("default") or {}
    description = str(pf.get("description") or "").strip()
    fmt = str(pf.get("format") or "").strip()
    eligibility = str(pf.get("eligibility") or "").strip()
    if description:
        lines.append(f"- What this program is: {description}")
    if fmt:
        lines.append(f"- Format: {fmt}")
    if eligibility:
        lines.append(f"- Who can join: {eligibility}")

    return "\n".join(lines)


def build_context(
    lead: Any,
    history: list[dict],
    turns_remaining: int,
    config: Any,
    prompt_version: str | None = None,
) -> str:
    """Assemble the 5-section context block injected into the LLM.

    ``lead`` is a ``ConversationState``, a ``Lead`` dataclass, or a dict — any
    object that exposes name and program fields. ``config`` is an ``AppConfig``
    from :func:`config.get_config`. ``prompt_version`` overrides
    ``config.active_prompt_version`` when provided (used by the eval harness to
    A/B test prompts).
    """
    version = prompt_version or config.active_prompt_version
    persona_template = _load_prompt(version)

    # Lead context — use resolved fields, not raw Meta metadata.
    name = _read_field(lead, "lead_name", "first_name", "name")
    program = _read_field(lead, "program_interest", "program")

    # Fill persona template. v1 has no placeholders; v2 has {turns_remaining};
    # v3 adds {name} and {program}. Unused kwargs are ignored by str.format.
    try:
        persona = persona_template.format(
            turns_remaining=turns_remaining,
            name=name or "the lead",
            program=program or "an Art of Living program",
        )
    except KeyError as e:
        raise GenerationError(
            f"Persona template {version} references unknown placeholder: {e}"
        ) from e

    # 2. Lead context — concise, model-relevant fields only
    lead_context = (
        f"Lead name: {name or '(unknown)'}\n"
        f"Interested in: {program or '(unspecified program)'}"
    )

    # 3. Conversation history
    history_str = _format_history(history)

    # 4. Constraint (dynamic — changes each turn)
    if turns_remaining <= 0:
        constraint = (
            "This is the FINAL message before a team member calls. "
            "Close gracefully — reassure briefly that the call is coming. "
            "Do not be abrupt."
        )
    elif turns_remaining == 1:
        constraint = (
            "You have 1 message remaining before a team member calls. "
            "Start naturally winding down — a calm close-out, not a follow-up question."
        )
    else:
        constraint = (
            f"You have {turns_remaining} messages remaining before a team member calls. "
            "If the lead seems satisfied, you may close gracefully now without waiting for max turns."
        )

    # 5. Task — last section, closest to where the model generates
    task = (
        "Write your next reply to the lead. "
        "Usually one short line; two at most — never a paragraph. "
        "Do not use markdown, bullet points, or formal language. "
        f"Tone: {config.tone}. "
        "Write like a real WhatsApp text from a busy human: short, specific to "
        "their last message, and not repeating anything you've already said."
    )

    # Operator-supplied facts the model may state confidently (or "" if none).
    facts_str = _known_facts_section(config, program)

    # Ordered assembly. The ordering itself is the context-engineering decision.
    sections = [
        f"[PERSONA]\n{persona}",
        f"[LEAD CONTEXT]\n{lead_context}",
    ]
    if facts_str:
        sections.append(
            "[KNOWN FACTS — these are true; state them confidently when "
            f"relevant, and defer anything not listed here]\n{facts_str}"
        )
    sections += [
        f"[CONVERSATION SO FAR]\n{history_str}",
        f"[CONSTRAINT]\n{constraint}",
        f"[TASK]\n{task}",
    ]
    return "\n\n".join(sections)


def generate_response(
    lead: Any,
    history: list[dict],
    turns_remaining: int,
    config: Any,
    prompt_version: str | None = None,
) -> str:
    """Generate the next coordinator message via the active LLM provider.

    All vendor-specific code is hidden behind :func:`modules.llm_client.get_client`.
    Temperature 0.7 gives natural conversational variation; ``max_tokens=80`` is
    a safety ceiling (~60 words) that caps rambling without truncating a good
    short reply — the prompt instructs one short line, two at most.
    """
    from modules.llm_client import get_client

    context = build_context(lead, history, turns_remaining, config, prompt_version)
    client = get_client()
    response = client.generate(context, temperature=0.7, max_tokens=80).strip()
    # Models sometimes wrap a whole reply in quotes (mimicking quoted examples);
    # unwrap so a stray quote never reaches the lead. Only strip a fully-wrapped
    # pair, never a legitimate internal/trailing quote.
    if len(response) >= 2 and response[0] in "\"'" and response[-1] == response[0]:
        response = response[1:-1].strip()
    return response


# ---------- language detection ----------

# Naive Hinglish detector: detect() classifies Latin-script Hinglish as 'en';
# we look for common Hindi function words written in Latin to distinguish.
_HINGLISH_MARKERS: tuple[str, ...] = (
    " hai ", " hain ", " kya ", " kab ", " kahan ", " kaun ", " main ",
    " mein ", " aap ", " mujhe ", " kaise ", " bhi ", " nahi ", " ho ",
    " ka ", " ki ", " ke ", " ko ", " se ", " mera ", " meri ", " mere ",
    " tum ", " tumhara ", " kitna ", " kitne ", " thoda ", " bahut ",
)


def detect_language(text: str) -> str:
    """Classify ``text`` as ``english`` | ``hindi`` | ``hinglish``.

    Uses the offline ``langdetect`` library — no API call. Caller should cache
    the result in :class:`ConversationState.detected_language` so subsequent
    turns skip re-detection (per the Performance & footprint contract).
    """
    if not text or not text.strip():
        return "english"

    try:
        from langdetect import LangDetectException, detect
    except ImportError as e:
        # Graceful fallback if langdetect missing — naive ASCII check.
        logger.warning("langdetect not installed; using ASCII fallback: %s", e)
        return "english" if text.isascii() else "hindi"

    try:
        code = detect(text)
    except LangDetectException:
        return "english"

    if code == "hi":
        return "hindi"
    if code == "en":
        # Heuristic Hinglish detector — Latin script with Hindi function words.
        text_padded = f" {text.lower()} "
        if any(marker in text_padded for marker in _HINGLISH_MARKERS):
            return "hinglish"
        return "english"

    # Other detected languages — default to english (no harm; LLM still responds).
    return "english"


# ---------- conversation done-check ----------

RESOLVED, NEEDS_HUMAN, CONTINUE = "resolved", "needs_human", "continue"

_CLASSIFY_INSTRUCTION = (
    "You are triaging a WhatsApp lead conversation. Reply with EXACTLY one "
    "word:\n"
    "  resolved   -- the lead's question is answered and they need nothing more\n"
    "  needs_human -- the lead asked something requiring a human (refund, "
    "complaint, complex/financial/medical, or explicit ask to talk to a person)\n"
    "  continue   -- the conversation is still naturally ongoing\n"
)


def classify_conversation(history: list[dict], client=None) -> str:
    """Return 'resolved' | 'needs_human' | 'continue' for the exchange so far.

    History items are dicts with ``role`` (``'coordinator'`` or ``'lead'``) and
    ``text`` keys — the same shape used throughout ConversationState and
    ``_format_history``.  Pass a fake client with a ``generate`` method for
    deterministic offline testing.
    """
    from modules.llm_client import get_client  # same factory generate_response uses
    client = client or get_client()
    transcript = "\n".join(f"{t['role']}: {t['text']}" for t in history)
    prompt = f"{_CLASSIFY_INSTRUCTION}\nConversation so far:\n{transcript}\n\nOne word:"
    raw = client.generate(prompt, temperature=0.0, max_tokens=8).strip().lower()
    first = raw.split()[0] if raw else ""
    if first.startswith("resolved"):
        return RESOLVED
    if first.startswith("needs_human") or "human" in raw:
        return NEEDS_HUMAN
    return CONTINUE

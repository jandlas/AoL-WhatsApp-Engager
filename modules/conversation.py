"""Conversation state machine with atomic writes and mtime-keyed memory cache.

State machine
-------------
::

    new → engaged → (responding) → handed_off | failed

State persists to ``conversation_state.json`` with atomic file replacement so a
crash mid-write cannot corrupt the file. Reads are cached in memory and
invalidated when the file mtime changes — so CLI tools, the dashboard, and the
engine all see consistent state without re-reading on every call.

Closed conversations older than ``older_than_days`` are moved to
``archive/conversations/YYYY-MM.jsonl`` by :func:`archive_closed`, which the
engine calls daily.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from modules.exceptions import ConfigError

STATE_PATH = Path("conversation_state.json")
ARCHIVE_DIR = Path("archive/conversations")

# Process-wide lock for read/write atomicity within a single process.
_lock = threading.Lock()
# In-memory cache. Invalidated when file mtime changes.
_cache: dict[str, Any] = {"mtime": None, "data": None}


# State constants
STATUS_NEW = "new"
STATUS_ENGAGED = "engaged"
STATUS_HANDED_OFF = "handed_off"
STATUS_FAILED = "failed"
CLOSED_STATUSES: tuple[str, ...] = (STATUS_HANDED_OFF, STATUS_FAILED)


@dataclass
class ConversationState:
    """Per-lead conversation state. Persists to ``conversation_state.json``."""

    lead_phone: str
    lead_name: str
    program_interest: str
    status: str = STATUS_NEW
    turn_count: int = 0  # coordinator turns; initial message = turn 1
    max_turns: int = 5
    history: list[dict] = field(default_factory=list)
    last_updated: str = ""
    sheet_row_id: int = 0
    lead_id: str | None = None  # Meta `id` field, for de-duplication
    detected_language: str | None = None
    failure_reason: str | None = None
    retry_count: int = 0
    closed_at: str | None = None
    initial_sent_at: str | None = None   # ISO8601 UTC -- anchor for await_first
    last_response_at: str | None = None  # ISO8601 UTC -- anchor for engaged
    next_check_at: str | None = None     # ISO8601 UTC -- when to next poll this chat
    phase: str = "await_first"           # await_first | engaged
    reply_turns: int = 0                 # lead replies handled (cap 3)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> ConversationState:
        # Tolerate missing/extra keys so older state files keep loading.
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


def _now() -> str:
    """ISO-8601 UTC timestamp."""
    return datetime.now(timezone.utc).isoformat()


def load_state() -> dict[str, ConversationState]:
    """Read ``conversation_state.json``. Cached in memory keyed by file mtime."""
    with _lock:
        if not STATE_PATH.exists():
            return {}
        mtime = STATE_PATH.stat().st_mtime
        if _cache["mtime"] == mtime and _cache["data"] is not None:
            return _cache["data"]
        with STATE_PATH.open() as f:
            raw = json.load(f)
        data = {
            phone: ConversationState.from_dict(d) for phone, d in raw.items()
        }
        _cache["mtime"] = mtime
        _cache["data"] = data
        return data


def save_state(state: dict[str, ConversationState]) -> None:
    """Atomic write: tempfile in the same directory, then ``os.replace()``.

    ``os.replace`` is atomic on POSIX and Windows when source and destination
    are on the same filesystem. The temp file is flushed and fsynced before the
    replace, so the original file survives both a process crash and a power loss
    mid-write.
    """
    with _lock:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        serializable = {phone: cs.to_dict() for phone, cs in state.items()}
        fd, tmp_path = tempfile.mkstemp(
            dir=STATE_PATH.parent or Path("."),
            prefix=".conversation_state_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(serializable, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, STATE_PATH)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise
        _cache["mtime"] = STATE_PATH.stat().st_mtime
        _cache["data"] = state


def add_lead(lead: dict, max_turns: int) -> ConversationState:
    """Create a fresh :class:`ConversationState` for a newly-arrived lead.

    ``lead`` is the dict produced by ``sheet_watcher.get_new_leads()`` — already
    contains the Meta columns plus a resolved ``program`` field. If the phone
    is already tracked, returns the existing state unchanged (idempotent).
    """
    state = load_state()
    phone = lead["phone"]
    if phone in state:
        return state[phone]
    full_name = (lead.get("full_name") or "").strip()
    first_name = full_name.split()[0] if full_name else ""
    cs = ConversationState(
        lead_phone=phone,
        lead_name=first_name,
        program_interest=lead.get("program", ""),
        max_turns=max_turns,
        sheet_row_id=lead.get("row_id", 0),
        lead_id=lead.get("id"),
        last_updated=_now(),
    )
    state[phone] = cs
    save_state(state)
    return cs


def add_turn(phone: str, role: str, text: str) -> ConversationState:
    """Append a message to history. Increments ``turn_count`` for coordinator turns.

    ``role`` must be ``'coordinator'`` or ``'lead'``.
    """
    if role not in ("coordinator", "lead"):
        raise ValueError(f"role must be 'coordinator' or 'lead', got {role!r}")
    state = load_state()
    if phone not in state:
        raise ConfigError(f"No conversation in state for phone {phone}")
    cs = state[phone]
    cs.history.append({"role": role, "text": text, "timestamp": _now()})
    if role == "coordinator":
        cs.turn_count += 1
    # First coordinator send promotes new → engaged
    if cs.status == STATUS_NEW and role == "coordinator":
        cs.status = STATUS_ENGAGED
    cs.last_updated = _now()
    state[phone] = cs
    save_state(state)
    return cs


def get_active_phones() -> list[str]:
    """Phones with status='engaged' — eligible for reply checking."""
    state = load_state()
    return [phone for phone, cs in state.items() if cs.status == STATUS_ENGAGED]


def is_maxed_out(phone: str) -> bool:
    """True when ``turn_count`` has reached ``max_turns`` — time to hand off."""
    state = load_state()
    if phone not in state:
        return False
    cs = state[phone]
    return cs.turn_count >= cs.max_turns


def mark_failed(phone: str, reason: str) -> ConversationState:
    """Transition to status='failed' with a reason code from the resilience taxonomy."""
    state = load_state()
    if phone not in state:
        raise ConfigError(f"No conversation in state for phone {phone}")
    cs = state[phone]
    cs.status = STATUS_FAILED
    cs.failure_reason = reason
    cs.closed_at = _now()
    cs.last_updated = _now()
    state[phone] = cs
    save_state(state)
    return cs


def close_conversation(
    phone: str, status: str = STATUS_HANDED_OFF
) -> ConversationState:
    """Transition to a closed status (``handed_off`` by default)."""
    if status not in CLOSED_STATUSES:
        raise ValueError(
            f"close status must be one of {CLOSED_STATUSES}, got {status!r}"
        )
    state = load_state()
    if phone not in state:
        raise ConfigError(f"No conversation in state for phone {phone}")
    cs = state[phone]
    cs.status = status
    cs.closed_at = _now()
    cs.last_updated = _now()
    state[phone] = cs
    save_state(state)
    return cs


def set_detected_language(phone: str, language: str) -> None:
    """Cache the detected language so future turns skip detection."""
    state = load_state()
    if phone not in state:
        return
    cs = state[phone]
    cs.detected_language = language
    cs.last_updated = _now()
    state[phone] = cs
    save_state(state)


def increment_retry(phone: str) -> int:
    """Bump ``retry_count`` and return the new value."""
    state = load_state()
    if phone not in state:
        return 0
    cs = state[phone]
    cs.retry_count += 1
    cs.last_updated = _now()
    state[phone] = cs
    save_state(state)
    return cs.retry_count


def set_schedule(phone: str, *, phase: str | None = None,
                 next_check_at: str | None = None,
                 initial_sent_at: str | None = None,
                 last_response_at: str | None = None) -> ConversationState:
    """Patch scheduling fields for a conversation and persist."""
    state = load_state()
    cs = state[phone]
    if phase is not None:
        cs.phase = phase
    if next_check_at is not None:
        cs.next_check_at = next_check_at
    if initial_sent_at is not None:
        cs.initial_sent_at = initial_sent_at
    if last_response_at is not None:
        cs.last_response_at = last_response_at
    state[phone] = cs
    save_state(state)
    return cs


def bump_reply_turns(phone: str) -> ConversationState:
    """Increment the count of lead replies handled and persist."""
    state = load_state()
    cs = state[phone]
    cs.reply_turns += 1
    state[phone] = cs
    save_state(state)
    return cs


def summarize(cs: ConversationState) -> str:
    """One-line summary written to the Sheet's ``conversation_log`` column at close."""
    lang = cs.detected_language or "unknown"
    if cs.status == STATUS_FAILED:
        return (
            f"{cs.turn_count} turns, {lang}, failed: "
            f"{cs.failure_reason or 'unknown'}"
        )
    return f"{cs.turn_count} turns, {lang}, {cs.status}"


def archive_closed(older_than_days: int = 7) -> int:
    """Move closed conversations older than N days into the monthly archive.

    Archive file format: ``archive/conversations/YYYY-MM.jsonl`` (line-delimited
    JSON). Month is derived from each conversation's ``closed_at`` date.

    Returns the number of conversations moved.
    """
    state = load_state()
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    to_archive: list[str] = []
    for phone, cs in state.items():
        if cs.status not in CLOSED_STATUSES:
            continue
        if not cs.closed_at:
            continue
        try:
            closed_dt = datetime.fromisoformat(cs.closed_at)
        except ValueError:
            continue
        if closed_dt < cutoff:
            to_archive.append(phone)

    if not to_archive:
        return 0

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    by_month: dict[str, list[dict]] = {}
    for phone in to_archive:
        cs = state[phone]
        # closed_at is ISO-8601 → first 7 chars are YYYY-MM
        month_key = (cs.closed_at or "")[:7]
        by_month.setdefault(month_key, []).append(cs.to_dict())

    for month, entries in by_month.items():
        archive_path = ARCHIVE_DIR / f"{month}.jsonl"
        with archive_path.open("a") as f:
            for entry in entries:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    for phone in to_archive:
        del state[phone]
    save_state(state)
    return len(to_archive)

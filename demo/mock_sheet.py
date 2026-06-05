"""Demo-mode mock for the Google Sheets I/O layer.

Reads ``demo/synthetic_leads.json`` once on the first :func:`get_new_leads`
call. Subsequent calls return an empty list (simulating "no new leads since
last poll"). Status updates and conversation-log writes are kept in an
in-memory dict that :func:`get_writes` exposes for inspection.

API surface matches :mod:`modules.sheet_watcher` so :mod:`providers` can swap
between them based on ``DEMO_MODE``.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from modules.sheet_watcher import Lead, phone_normalize

SYNTHETIC_PATH = Path("demo/synthetic_leads.json")

_lock = threading.Lock()
_state: dict[str, Any] = {
    "served": False,
    "writes": {},  # row_id -> {field: value}
}


def validate_schema() -> None:
    """No-op in demo mode — synthetic data is always well-formed."""
    return


def get_new_leads() -> list[Lead]:
    """Return all synthetic leads on first call; empty list thereafter.

    Mirrors the real watcher: a row is eligible iff its ``engager_status`` is
    blank. Synthetic leads carry no ``engager_status``, so all are served once.
    """
    from modules import program_resolver

    with _lock:
        if _state["served"]:
            return []
        _state["served"] = True

    if not SYNTHETIC_PATH.exists():
        return []

    with SYNTHETIC_PATH.open() as f:
        raw = json.load(f)

    leads: list[Lead] = []
    for i, row in enumerate(raw, start=2):
        if str(row.get("engager_status", "")).strip():
            continue
        lead = Lead(
            row_id=i,
            id=str(row.get("id", "")),
            created_time=str(row.get("created_time", "")),
            ad_id=str(row.get("ad_id", "")),
            ad_name=str(row.get("ad_name", "")),
            adset_id=str(row.get("adset_id", "")),
            adset_name=str(row.get("adset_name", "")),
            campaign_id=str(row.get("campaign_id", "")),
            campaign_name=str(row.get("campaign_name", "")),
            form_id=str(row.get("form_id", "")),
            form_name=str(row.get("form_name", "")),
            is_organic=bool(row.get("is_organic", False)),
            platform=str(row.get("platform", "")),
            full_name=str(row.get("full_name", "")),
            email=str(row.get("email", "")),
            phone=phone_normalize(str(row.get("phone", ""))),
            lead_status=str(row.get("lead_status", "")),  # inert Meta passthrough
        )
        lead.program = program_resolver.resolve(lead)
        leads.append(lead)
    return leads


def mark_engager_status(
    row_id: int,
    status: str,
    failure_reason: str | None = None,
) -> None:
    """Record engager_status update in-memory."""
    with _lock:
        entry = _state["writes"].setdefault(row_id, {})
        entry["engager_status"] = status
        if failure_reason is not None:
            entry["failure_reason"] = failure_reason


def write_conversation_log(row_id: int, summary: str) -> None:
    """Record conversation_log write in-memory."""
    with _lock:
        entry = _state["writes"].setdefault(row_id, {})
        entry["conversation_log"] = summary


def flag_needs_human(row_id: int, value: str = "yes") -> None:
    """Record needs_human flag in-memory."""
    with _lock:
        _state["writes"].setdefault(row_id, {})["needs_human"] = value


def get_writes() -> dict:
    """Inspection helper — returns recorded writes (row_id → field map)."""
    with _lock:
        return {k: dict(v) for k, v in _state["writes"].items()}


def reset() -> None:
    """Reset state — useful for tests and demo re-runs."""
    with _lock:
        _state["served"] = False
        _state["writes"].clear()

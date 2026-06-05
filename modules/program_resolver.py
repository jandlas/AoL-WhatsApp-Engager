"""Resolve Meta ad/campaign metadata to a canonical program name.

:func:`resolve` does case-insensitive regex matching in order
``ad_name → form_name → campaign_name``, using patterns from ``programs.yaml``.
Patterns hot-reload on file mtime change so the coordinator can add new
campaigns without restarting the engine.
"""
from __future__ import annotations

import re
from typing import Any

from config import get_programs


def _field(lead: Any, name: str) -> str:
    """Read ``name`` from a Lead dataclass or a dict, returning empty string on miss."""
    if isinstance(lead, dict):
        val = lead.get(name)
    else:
        val = getattr(lead, name, None)
    return str(val) if val else ""


def resolve(lead: Any) -> str:
    """Resolve a Lead's program from its ad / form / campaign names.

    Match order: ``ad_name`` → ``form_name`` → ``campaign_name``.
    First matching pattern wins. Falls back to ``default_program`` if nothing
    matches.
    """
    programs = get_programs()
    rules = programs.get("ad_to_program") or []
    default = programs.get("default_program", "Art of Living Program")

    candidates = [
        _field(lead, "ad_name"),
        _field(lead, "form_name"),
        _field(lead, "campaign_name"),
    ]

    for text in candidates:
        if not text:
            continue
        for rule in rules:
            pattern = rule.get("pattern")
            program = rule.get("program")
            if pattern and program and re.search(pattern, text, re.IGNORECASE):
                return program

    return default

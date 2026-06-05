"""Typed exceptions for clean engine error handling.

Engine-level exceptions pause the engine and surface to the operator.
Lead-level exceptions log the failure, mark the lead `failed`, and continue.
"""
from __future__ import annotations


class ConfigError(Exception):
    """Configuration file missing, malformed, or contains invalid values."""


class WhatsAppSessionError(Exception):
    """Engine-level: WhatsApp Web session lost/invalid or Playwright not installed.

    Engine self-pauses on this; operator action required to recover.
    """


class WhatsAppSendError(Exception):
    """Lead-level: a single send attempt failed.

    Carries a ``reason`` code from the resilience taxonomy (e.g. ``invalid_phone``,
    ``not_on_whatsapp``, ``network_timeout``, ``dom_changed``). Engine logs,
    marks the lead failed with this reason, and moves to the next lead.
    """

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or f"WhatsApp send failed: {reason}")


class GenerationError(Exception):
    """LLM generation failed (rate limit, network, malformed response, etc.)."""


class SheetUnavailableError(Exception):
    """Google Sheet cannot be accessed.

    Carries an actionable ``remediation`` string for the operator (e.g. the
    exact email to share the Sheet with, or the env var that's missing).
    """

    def __init__(self, message: str, remediation: str = "") -> None:
        self.remediation = remediation
        super().__init__(message)


class SheetAuthRequiredError(SheetUnavailableError):
    """The OAuth token is missing, malformed, or its refresh failed.

    Typed marker so the engine's poll loop can dispatch auto-recovery
    (calling sheet_watcher.reset_client()) by exception type rather than
    by string-matching remediation messages. Inherits from
    SheetUnavailableError so existing catch-everything error handling
    still works unchanged.
    """


class SheetSchemaError(Exception):
    """Sheet header row is missing a required column (a name and/or phone column).

    ``missing_columns`` holds the canonical field names that could not be
    resolved from any header (a subset of ``full_name`` / ``phone``). The
    message lists a few accepted header aliases so the operator can fix the
    Sheet without consulting the code.
    """

    # Mirror of modules.sheet_watcher._COLUMN_ALIASES, trimmed to the most
    # common headers — kept here so the exception message is self-contained.
    _HINTS: dict[str, str] = {
        "full_name": "full_name, name, Full Name, Customer Name",
        "phone": "phone, mobile, Phone Number, WhatsApp",
    }

    def __init__(self, missing_columns: list[str]) -> None:
        self.missing_columns = missing_columns
        parts = [
            f"no {col!r} column found (accepted headers include: "
            f"{self._HINTS.get(col, col)})"
            for col in missing_columns
        ]
        super().__init__(
            "Sheet is missing a required column — "
            + "; ".join(parts)
            + ". The engine needs only a name column and a phone column; "
            "all other columns are optional."
        )

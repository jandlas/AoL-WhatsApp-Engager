"""Google Sheets I/O — tolerant column matching, engine-owned status flagging.

Authentication: OAuth 2.0 via :mod:`modules.google_auth`. A saved token is loaded
on first use; if none exists or the refresh fails, ``SheetAuthRequiredError`` is
raised and the operator is prompted to run ``python -m tools.connect_sheets``.

Schema policy — the engine requires only a *name* column and a *phone* column,
matched tolerantly against the alias sets below (case-, space-, and
punctuation-insensitive). Every other column is optional: a full Meta Lead Ads
export works unchanged, and so does a bare two-column "Name / Mobile" sheet.

Status flagging — the engine flags rows via its own ``engager_status`` column,
NEVER Meta's ``lead_status`` (which carries Meta's own ad-platform semantics and
is left untouched as an inert passthrough). A row is *eligible* iff its
``engager_status`` cell is blank; any non-empty value — engine-written
(``engaged`` / ``handed_off`` / ``failed``) or a coordinator-typed value like
``skip`` — means "leave this row alone." The engine's three columns
(``engager_status``, ``failure_reason``, ``conversation_log``) are appended to
the header row on first write if missing (idempotent).

Failure handling — every access failure raises ``SheetUnavailableError`` with a
``remediation`` field carrying the exact fix step so the operator never sees a
raw gspread traceback.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import asdict, dataclass
from typing import Any

from modules.exceptions import (
    SheetAuthRequiredError,
    SheetSchemaError,
    SheetUnavailableError,
)

# Canonical fields the engine needs, and the actual Sheet headers each is
# matched against. Comparison is done on the normalized form (see
# _normalize_header): lowercased with spaces/underscores/punctuation stripped.
# The canonical key itself is always tried first, so an exact ``full_name``
# header wins over an aliased ``name``.
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "full_name": (
        "full_name",
        "name",
        "full name",
        "lead name",
        "customer name",
        "contact name",
        "first name",
    ),
    "phone": (
        "phone",
        "phone number",
        "mobile",
        "mobile number",
        "mobile no",
        "contact",
        "contact number",
        "whatsapp",
        "whatsapp number",
        "number",
    ),
}

# The only columns the engine requires to exist (after tolerant matching).
REQUIRED_FIELDS: tuple[str, ...] = ("full_name", "phone")

# The engine's own status column — distinct from Meta's ``lead_status`` so it
# never collides with Meta's ad-platform semantics or a downstream CRM.
ENGINE_STATUS_COLUMN = "engager_status"

# Status values the engine writes into ENGINE_STATUS_COLUMN.
ENGINE_STATES: tuple[str, ...] = ("engaged", "handed_off", "failed")

# Columns the engine appends to the header row on first write if missing.
ENGINE_COLUMNS: tuple[str, ...] = (
    ENGINE_STATUS_COLUMN,
    "needs_human",
    "failure_reason",
    "conversation_log",
)


@dataclass
class Lead:
    """One row of the Meta Lead Ads Sheet, normalized.

    ``row_id`` is the 1-based Sheet row (row 1 is the header). Meta columns are
    captured verbatim from the Sheet; ``program`` is filled by
    :mod:`modules.program_resolver` during :func:`get_new_leads`.
    """

    row_id: int

    # Meta-provided
    id: str = ""
    created_time: str = ""
    ad_id: str = ""
    ad_name: str = ""
    adset_id: str = ""
    adset_name: str = ""
    campaign_id: str = ""
    campaign_name: str = ""
    form_id: str = ""
    form_name: str = ""
    is_organic: bool = False
    platform: str = ""
    full_name: str = ""
    email: str = ""
    phone: str = ""
    # Inert Meta passthrough — captured if present but never used for engine
    # logic. Meta owns this column's semantics; the engine flags via
    # ``engager_status`` instead.
    lead_status: str = ""

    # Engine-owned (read-back)
    engager_status: str = ""
    failure_reason: str = ""
    conversation_log: str = ""

    # Derived
    program: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ---------- phone normalization ----------

def phone_normalize(raw: str) -> str:
    """Strip whitespace, dashes, parens; normalize to ``+<digits>`` E.164.

    If the input has no ``+`` prefix and no leading ``00``, returns digits only
    (no country code prefix added — defer that decision to the operator's
    Sheet configuration).
    """
    if not raw:
        return ""
    s = re.sub(r"[\s\-()]", "", str(raw).strip())
    if s.startswith("+"):
        return "+" + re.sub(r"\D", "", s[1:])
    if s.startswith("00"):
        return "+" + re.sub(r"\D", "", s[2:])
    return re.sub(r"\D", "", s)


# ---------- worksheet client (cached) ----------

_ws_lock = threading.Lock()
_ws_cache: dict[str, Any] = {"ws": None}


def _open_worksheet() -> Any:
    """Authenticate and return the first worksheet of the configured Sheet."""
    try:
        import gspread
    except ImportError as e:
        raise SheetUnavailableError(
            f"gspread not installed: {e}",
            remediation="pip install -r requirements.txt",
        ) from e

    from modules import google_auth

    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    if not sheet_id:
        raise SheetUnavailableError(
            "GOOGLE_SHEET_ID is not configured.",
            remediation=(
                "Set GOOGLE_SHEET_ID in .env to the long ID from your Sheet's "
                "URL (docs.google.com/spreadsheets/d/<THIS_PART>/edit)."
            ),
        )

    try:
        creds = google_auth.get_authenticated_credentials()
    except google_auth.AuthRequiredError as e:
        raise SheetAuthRequiredError(
            f"Google sign-in required: {e}",
            remediation=(
                "Run `python -m tools.connect_sheets` to sign in to your "
                "Google account."
            ),
        ) from e

    client = gspread.authorize(creds)
    try:
        spreadsheet = client.open_by_key(sheet_id)
    except Exception as e:  # noqa: BLE001 — gspread raises generic API errors
        msg = str(e).lower()
        if "404" in msg or "not found" in msg:
            raise SheetUnavailableError(
                f"Sheet with ID {sheet_id!r} not found.",
                remediation=(
                    "Verify GOOGLE_SHEET_ID matches the long ID in your Sheet's URL."
                ),
            ) from e
        if "403" in msg or "permission" in msg:
            # Typed as auth-required so engine.py's poll loop dispatches its
            # reset_client() recovery path: if the operator either shares the
            # Sheet with the signed-in account or re-runs connect_sheets with
            # a different account, the next poll picks it up without restart.
            raise SheetAuthRequiredError(
                "The signed-in Google account does not have access to the Sheet.",
                remediation=(
                    "Open the Sheet in your browser and confirm the account "
                    "you signed in with via tools.connect_sheets has at least "
                    "Editor access. To switch accounts, delete "
                    "credentials/user_token.json and re-run "
                    "`python -m tools.connect_sheets`."
                ),
            ) from e
        raise SheetUnavailableError(
            f"Failed to open Sheet: {e}",
            remediation=(
                "Verify GOOGLE_SHEET_ID is correct and that the signed-in "
                "Google account has Editor access to the Sheet."
            ),
        ) from e

    return spreadsheet.sheet1


def _get_worksheet() -> Any:
    """Memoized worksheet handle — auth + open happen once per process."""
    with _ws_lock:
        if _ws_cache["ws"] is None:
            _ws_cache["ws"] = _open_worksheet()
        return _ws_cache["ws"]


# ---------- schema ----------

def _normalize_header(header: str) -> str:
    """Lowercase and strip whitespace/underscores/punctuation for matching.

    ``"Phone Number"`` → ``"phonenumber"``; ``"full_name"`` → ``"fullname"``.
    """
    return re.sub(r"[^a-z0-9]", "", str(header).strip().lower())


def resolve_columns(headers: list[str]) -> dict[str, str | None]:
    """Map canonical fields to the actual Sheet header that supplies them.

    Returns ``{"full_name": <actual header or None>, "phone": ...,
    "engager_status": ...}``. Name/phone are matched tolerantly via
    :data:`_COLUMN_ALIASES` (the canonical key is tried first, so an exact
    header always wins over an alias). ``engager_status`` is engine-owned and
    matched exactly only — never aliased.
    """
    normalized = {_normalize_header(h): h for h in headers}

    resolved: dict[str, str | None] = {}
    for field_name, aliases in _COLUMN_ALIASES.items():
        match: str | None = None
        for alias in aliases:
            actual = normalized.get(_normalize_header(alias))
            if actual is not None:
                match = actual
                break
        resolved[field_name] = match

    resolved[ENGINE_STATUS_COLUMN] = normalized.get(
        _normalize_header(ENGINE_STATUS_COLUMN)
    )
    return resolved


def _missing_required(resolved: dict[str, str | None]) -> list[str]:
    """Canonical required fields that did not resolve to any header."""
    return [f for f in REQUIRED_FIELDS if not resolved.get(f)]


def validate_schema() -> None:
    """Ensure a name column and a phone column are present; else SheetSchemaError.

    Runs once at engine startup. All other columns are optional — a bare
    ``Name`` / ``Mobile`` sheet validates just as a full Meta export does.
    """
    ws = _get_worksheet()
    headers = ws.row_values(1)
    missing = _missing_required(resolve_columns(headers))
    if missing:
        raise SheetSchemaError(missing)


def _ensure_engine_columns(ws: Any, headers: list[str]) -> list[str]:
    """Append the engine's own columns (engager_status, failure_reason,
    conversation_log) to the header row if any are missing."""
    updated = False
    for col in ENGINE_COLUMNS:
        if col not in headers:
            headers.append(col)
            updated = True
    if updated:
        ws.update("1:1", [headers])
    return headers


def _col_index(headers: list[str], col: str) -> int:
    """1-based column index for a header name."""
    try:
        return headers.index(col) + 1
    except ValueError as e:
        raise KeyError(f"Column not found in Sheet: {col}") from e


# ---------- public read/write API ----------

def get_new_leads() -> list[Lead]:
    """Fetch rows that have a blank ``engager_status`` (i.e. not yet engaged).

    A row whose ``engager_status`` cell holds any non-empty value — engine-
    written or coordinator-typed — is skipped. Name and phone are read through
    whatever headers :func:`resolve_columns` matched; every other Meta column
    is read by its exact key and defaults to empty when absent. Resolves each
    lead's program via :mod:`modules.program_resolver`; phones normalized to E.164.
    """
    from modules import program_resolver

    ws = _get_worksheet()
    headers = ws.row_values(1)

    resolved = resolve_columns(headers)
    missing = _missing_required(resolved)
    if missing:
        raise SheetSchemaError(missing)

    headers = _ensure_engine_columns(ws, headers)
    name_col = resolved["full_name"]
    phone_col = resolved["phone"]

    all_rows = ws.get_all_records()  # list[dict] keyed by header
    leads: list[Lead] = []

    for i, row in enumerate(all_rows, start=2):  # row 1 is header; data starts row 2
        if str(row.get(ENGINE_STATUS_COLUMN, "")).strip():
            continue  # already flagged by the engine, or manually skipped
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
            is_organic=_to_bool(row.get("is_organic")),
            platform=str(row.get("platform", "")),
            full_name=str(row.get(name_col, "")) if name_col else "",
            email=str(row.get("email", "")),
            phone=phone_normalize(str(row.get(phone_col, ""))) if phone_col else "",
            lead_status=str(row.get("lead_status", "")),  # inert Meta passthrough
            engager_status=str(row.get(ENGINE_STATUS_COLUMN, "")),
            failure_reason=str(row.get("failure_reason", "")),
            conversation_log=str(row.get("conversation_log", "")),
        )
        lead.program = program_resolver.resolve(lead)
        leads.append(lead)
    return leads


def _to_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    return str(val).strip().lower() in ("true", "1", "yes", "y", "t")


def mark_engager_status(
    row_id: int,
    status: str,
    failure_reason: str | None = None,
) -> None:
    """Write the engine's own ``engager_status`` (and optional failure_reason).

    The engine owns ``engager_status`` outright, so there is no allowlist guard:
    rows the coordinator has manually flagged are never picked up by
    :func:`get_new_leads` (non-blank → ineligible), so there is nothing of the
    operator's to clobber here. Pass ``status=""`` to clear the cell and
    re-queue the row for a future poll. Meta's ``lead_status`` is never touched.
    """
    ws = _get_worksheet()
    headers = ws.row_values(1)
    headers = _ensure_engine_columns(ws, headers)

    status_col = _col_index(headers, ENGINE_STATUS_COLUMN)
    ws.update_cell(row_id, status_col, status)

    if failure_reason is not None:
        failure_col = _col_index(headers, "failure_reason")
        ws.update_cell(row_id, failure_col, failure_reason)


def write_conversation_log(row_id: int, summary: str) -> None:
    """Write a one-line summary to the ``conversation_log`` column."""
    ws = _get_worksheet()
    headers = ws.row_values(1)
    headers = _ensure_engine_columns(ws, headers)
    col = _col_index(headers, "conversation_log")
    ws.update_cell(row_id, col, summary)


def flag_needs_human(row_id: int, value: str = "yes") -> None:
    """Write the needs_human flag (auto-creating the column if missing)."""
    ws = _get_worksheet()
    headers = _ensure_engine_columns(ws, ws.row_values(1))
    ws.update_cell(row_id, _col_index(headers, "needs_human"), value)


def reset_client() -> None:
    """Drop the cached worksheet handle — next call will re-authenticate."""
    with _ws_lock:
        _ws_cache["ws"] = None

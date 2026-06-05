"""Single import surface for I/O providers — keeps the demo-mode switch in one place.

The rest of the codebase imports ``providers.sheet`` and ``providers.whatsapp``
by name; it never reaches into :mod:`modules` or :mod:`demo` directly. The
``if DEMO_MODE`` check lives **only** here.

Both sheet and whatsapp providers expose identical APIs across demo and real
implementations so calling code is provider-agnostic:

- ``sheet.validate_schema() -> None``
- ``sheet.get_new_leads() -> list[Lead]``
- ``sheet.mark_engager_status(row_id, status, failure_reason=None) -> None``
- ``sheet.write_conversation_log(row_id, summary) -> None``
- ``sheet.flag_needs_human(row_id, value="yes") -> None``
- ``whatsapp.send_message(phone, text) -> bool``
- ``whatsapp.scrape_new_replies(active_phones) -> dict[str, str | None]``
- ``whatsapp.maybe_close_idle(idle_minutes) -> bool``
- ``whatsapp.close_browser() -> None``
"""
from __future__ import annotations

from config import get_demo_mode

if get_demo_mode():
    from demo import mock_sheet as sheet  # type: ignore[assignment]
    from demo import mock_whatsapp as whatsapp  # type: ignore[assignment]
else:
    from modules import sheet_watcher as sheet  # type: ignore[assignment]
    from modules import whatsapp as whatsapp  # type: ignore[assignment]

__all__ = ["sheet", "whatsapp"]

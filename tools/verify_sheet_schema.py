"""Offline checks for modules/sheet_watcher tolerant-column + eligibility logic.

No live Sheet, no network. Each check prints PASS/FAIL with a label.
Run as: python -m tools.verify_sheet_schema
"""
from __future__ import annotations

import sys

from modules import sheet_watcher as sw
from modules.exceptions import SheetSchemaError


# A minimal stand-in for a gspread worksheet, enough to drive get_new_leads
# and the write helpers offline.
class FakeWorksheet:
    def __init__(self, headers: list[str], rows: list[list]) -> None:
        self.headers = list(headers)
        self.rows = [list(r) for r in rows]  # data rows, parallel to headers
        self.cell_writes: list[tuple[int, int, str]] = []

    def row_values(self, n: int) -> list[str]:
        return list(self.headers) if n == 1 else []

    def get_all_records(self) -> list[dict]:
        out = []
        for r in self.rows:
            padded = list(r) + [""] * (len(self.headers) - len(r))
            out.append(dict(zip(self.headers, padded)))
        return out

    def update(self, rng: str, values: list[list[str]]) -> None:
        if rng == "1:1":
            self.headers = list(values[0])

    def update_cell(self, row: int, col: int, value) -> None:
        self.cell_writes.append((row, col, value))


def _install(ws: FakeWorksheet) -> None:
    sw._ws_cache["ws"] = ws  # bypass auth/open


def _teardown() -> None:
    sw._ws_cache["ws"] = None


def check_resolves_name_and_phone_aliases() -> bool:
    r = sw.resolve_columns(["Name", "Mobile"])
    assert r["full_name"] == "Name", r
    assert r["phone"] == "Mobile", r
    assert r[sw.ENGINE_STATUS_COLUMN] is None, r
    return True


def check_exact_canonical_beats_alias() -> bool:
    # Both "full_name" and "name" present → exact canonical wins.
    r = sw.resolve_columns(["name", "full_name", "phone"])
    assert r["full_name"] == "full_name", r
    return True


def check_phone_unresolved_returns_none() -> bool:
    r = sw.resolve_columns(["Name", "Email"])
    assert r["phone"] is None, r
    assert sw._missing_required(r) == ["phone"], sw._missing_required(r)
    return True


def check_full_meta_headers_resolve() -> bool:
    meta = [
        "id", "created_time", "ad_name", "form_name", "campaign_name",
        "full_name", "phone", "lead_status",
    ]
    r = sw.resolve_columns(meta)
    assert r["full_name"] == "full_name" and r["phone"] == "phone", r
    assert sw._missing_required(r) == [], r
    return True


def check_schema_error_message_lists_missing() -> bool:
    err = SheetSchemaError(["phone"])
    msg = str(err)
    assert "phone" in msg and "name column and a phone column" in msg, msg
    return True


def check_get_new_leads_reads_aliases_and_skips_flagged() -> bool:
    ws = FakeWorksheet(
        headers=["Name", "Mobile", "engager_status"],
        rows=[
            ["Asha", "98765 43210", ""],        # blank → eligible
            ["Ravi", "+91 99999 11111", "engaged"],  # flagged → skipped
            ["Meena", "8888888888", "skip"],    # manual skip → skipped
        ],
    )
    _install(ws)
    try:
        leads = sw.get_new_leads()
    finally:
        _teardown()
    assert len(leads) == 1, [l.full_name for l in leads]
    lead = leads[0]
    assert lead.full_name == "Asha", lead.full_name
    assert lead.phone == "+919876543210" or lead.phone == "9876543210", lead.phone
    assert lead.row_id == 2, lead.row_id
    assert lead.program, "program should resolve to a default"
    return True


def check_get_new_leads_raises_without_phone() -> bool:
    ws = FakeWorksheet(headers=["Name", "Email"], rows=[["Asha", "a@b.com"]])
    _install(ws)
    try:
        sw.get_new_leads()
    except SheetSchemaError as e:
        assert "phone" in str(e), str(e)
        return True
    finally:
        _teardown()
    raise AssertionError("expected SheetSchemaError")


def check_mark_engager_status_writes_engine_column() -> bool:
    ws = FakeWorksheet(headers=["Name", "Mobile"], rows=[["Asha", "9876543210"]])
    _install(ws)
    try:
        sw.mark_engager_status(2, "engaged")
    finally:
        _teardown()
    # engager_status column auto-appended → index 3 (1-based).
    assert "engager_status" in ws.headers, ws.headers
    status_col = ws.headers.index("engager_status") + 1
    assert (2, status_col, "engaged") in ws.cell_writes, ws.cell_writes
    return True


def check_flag_needs_human_writes_column() -> bool:
    ws = FakeWorksheet(headers=["Name", "Mobile"], rows=[["Asha", "9876543210"]])
    _install(ws)
    try:
        sw.flag_needs_human(2)
    finally:
        _teardown()
    assert "needs_human" in ws.headers, ws.headers
    col = ws.headers.index("needs_human") + 1
    assert (2, col, "yes") in ws.cell_writes, ws.cell_writes
    return True


CHECKS = [
    ("resolve name/phone aliases (Name/Mobile)", check_resolves_name_and_phone_aliases),
    ("exact full_name beats alias name", check_exact_canonical_beats_alias),
    ("phone unresolved → None + missing", check_phone_unresolved_returns_none),
    ("full Meta headers resolve cleanly", check_full_meta_headers_resolve),
    ("SheetSchemaError message lists missing", check_schema_error_message_lists_missing),
    ("get_new_leads reads aliases + skips flagged", check_get_new_leads_reads_aliases_and_skips_flagged),
    ("get_new_leads raises without phone", check_get_new_leads_raises_without_phone),
    ("mark_engager_status writes engine column", check_mark_engager_status_writes_engine_column),
    ("flag_needs_human writes column", check_flag_needs_human_writes_column),
]


def main() -> int:
    failures = 0
    for label, fn in CHECKS:
        try:
            fn()
            print(f"PASS | {label}")
        except Exception as e:  # noqa: BLE001
            print(f"FAIL | {label} | {type(e).__name__}: {e}")
            failures += 1
    print()
    print(f"{len(CHECKS) - failures}/{len(CHECKS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

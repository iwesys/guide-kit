"""
Tests for recommendation_context.py: the read-only context of a person's last selection for the
gateway tool `recommendation_context` (WP-521, peer session 2026-12-09-36).
"""

import hashlib
import json
import os
import sqlite3

import pytest

from person_week import FLAG_TIMEZONE_UNKNOWN
from recommendation_context import (
    HISTORY_LAST_ISSUED,
    HISTORY_LAST_REFUSAL,
    HISTORY_NONE,
    TOOL_VERSION,
    StoredDataError,
    main,
    open_read_only,
    recommendation_context,
)
from recommendation_flow import REASON_ALL_RECENT, RecommendationFlow, load_catalog_snapshot
from recommendation_registry import OUTCOME_RECOMMENDATION, OUTCOME_REFUSED, ISSUED, RecommendationRegistry
from selection_rules import FLAG_MASTERY_UNKNOWN, SELECTION_FIRST_ELIGIBLE, SELECTION_SKIPPED_RECENT
from test_recommendation_flow import MONDAY_FIRST_SECOND, MOSCOW, PARAMS, SNAPSHOT_ENTRIES, SUNDAY_LAST_SECOND
from test_recommendation_registry import FakeClock

NOW = "2026-12-09T12:00:00Z"
# Only one method in this catalog, so a second request inside the window is refused.
ONE_METHOD = [entry for entry in SNAPSHOT_ENTRIES if entry["code"] == "M.052"]


class Registry:
    """A file registry with its clock; requests are stamped with the clock's time unless given."""

    def __init__(self, tmp_path, db, entries=SNAPSHOT_ENTRIES):
        path = tmp_path / "catalog.json"
        path.write_text(json.dumps({"source_revision": "rev-1", "methods": entries}), encoding="utf-8")
        self.clock = FakeClock(NOW)  # deliveries are stamped by this clock
        self.registry = RecommendationRegistry(db, clock=self.clock)
        self.flow = RecommendationFlow(self.registry, load_catalog_snapshot(str(path)))

    def request(self, request_id, person="p-1", now=None, timezone_name=MOSCOW):
        return self.flow.request(person, request_id, PARAMS, timezone_name=timezone_name, now=now or self.clock())

    def deliver(self, outcome):
        self.flow.confirm_delivery(outcome.result.recommendation_ref, surface="morning-message")

    def issue(self, request_id, person="p-1", now=None):
        outcome = self.request(request_id, person, now)
        self.deliver(outcome)
        return outcome

    def close(self):
        self.registry.close()


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "registry.db")


def _context(db, person="p-1", now=NOW, timezone_name=MOSCOW):
    conn = open_read_only(db)
    try:
        return recommendation_context(conn, person, now, timezone_name)
    finally:
        conn.close()


def _digest(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def _old_database(db, selection_json_column, selection_value=None):
    """A registry as written before or around the selection columns, with one delivered recommendation."""
    column = ", selection_json TEXT" if selection_json_column else ""
    value = ", ?" if selection_json_column else ""
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE recommendation (recommendation_ref TEXT PRIMARY KEY, raw_ref TEXT, state TEXT);"
        "CREATE TABLE request (person_id TEXT, request_id TEXT, request_json TEXT, outcome TEXT, "
        f"recommendation_ref TEXT, method_code TEXT, reason_code TEXT, created_at TEXT{column});"
        "CREATE TABLE issue_history (recommendation_ref TEXT, person_id TEXT, method_code TEXT, issued_at TEXT);"
        "INSERT INTO recommendation VALUES ('ref-1', 'raw', 'issued');"
        "INSERT INTO issue_history VALUES ('ref-1', 'p-1', 'M.052', '2026-11-25T08:01:00Z');"
    )
    conn.execute(
        f"INSERT INTO request VALUES ('p-1', 'req-1', '{{}}', 'recommendation', 'ref-1', 'M.052', NULL, "
        f"'2026-11-25T08:00:00Z'{value})",
        (selection_value,) if selection_json_column else (),
    )
    conn.commit()
    conn.close()


class TestHistoryState:
    def test_no_records_gives_none_and_the_week_now(self, tmp_path, db):
        Registry(tmp_path, db).close()
        context = _context(db, now=SUNDAY_LAST_SECOND)
        assert context["tool_version"] == TOOL_VERSION
        assert context["history_state"] == HISTORY_NONE and context["last_selection"] is None
        assert context["now"]["week"]["iso_week"] == 50 and context["flags"] == []

    def test_an_undelivered_recommendation_is_not_discussed(self, tmp_path, db):
        reg = Registry(tmp_path, db)
        reg.request("req-1")
        reg.close()
        context = _context(db)
        assert context["history_state"] == HISTORY_NONE and context["last_selection"] is None

    def test_a_delivered_recommendation_carries_its_selection_as_computed(self, tmp_path, db):
        reg = Registry(tmp_path, db)
        outcome = reg.issue("req-1", now=SUNDAY_LAST_SECOND)
        reg.close()
        context = _context(db, now=MONDAY_FIRST_SECOND)
        last = context["last_selection"]
        assert context["history_state"] == HISTORY_LAST_ISSUED
        assert (last["outcome"], last["method_code"], last["state"]) == (OUTCOME_RECOMMENDATION, "M.052", ISSUED)
        assert last["recommendation_ref"] == outcome.result.recommendation_ref
        assert last["selection_reason"] == SELECTION_FIRST_ELIGIBLE and last["selection_path"] == "catalog"
        assert last["selection_basis"] is None and last["issued_at"] == NOW
        assert FLAG_MASTERY_UNKNOWN in last["flags"]
        # the week of the selection is kept; the week now is computed at the moment of the call
        assert (last["week"]["iso_week"], context["now"]["week"]["iso_week"]) == (50, 51)

    def test_the_later_delivery_in_time_wins(self, tmp_path, db):
        reg = Registry(tmp_path, db)
        reg.issue("req-1")
        reg.clock.advance(hours=1)
        second = reg.issue("req-2")
        reg.close()
        last = _context(db)["last_selection"]
        assert last["recommendation_ref"] == second.result.recommendation_ref
        assert (last["method_code"], last["selection_reason"]) == ("M.026", SELECTION_SKIPPED_RECENT)

    def test_a_refusal_later_in_time_than_the_delivery_is_the_last_selection(self, tmp_path, db):
        reg = Registry(tmp_path, db, ONE_METHOD)
        reg.issue("req-1")
        reg.clock.advance(hours=1)
        assert reg.request("req-2").result.outcome == OUTCOME_REFUSED
        reg.close()
        context = _context(db)
        last = context["last_selection"]
        assert context["history_state"] == HISTORY_LAST_REFUSAL
        assert (last["outcome"], last["reason_code"], last["method_code"]) == (OUTCOME_REFUSED, REASON_ALL_RECENT, None)

    def test_a_delivery_then_a_later_refusal_answers_both(self, tmp_path, db):
        reg = Registry(tmp_path, db, ONE_METHOD)
        delivered = reg.issue("req-1", now=SUNDAY_LAST_SECOND)
        reg.clock.advance(hours=1)
        assert reg.request("req-2").result.outcome == OUTCOME_REFUSED
        reg.close()
        context = _context(db)
        assert context["tool_version"] == TOOL_VERSION == 1  # the gateway checks version 1
        assert set(context) == {"tool_version", "now", "flags", "history_state", "last_selection"}
        issued = context["last_selection"]["last_issued"]
        assert (issued["recommendation_ref"], issued["method_code"], issued["state"]) == (
            delivered.result.recommendation_ref, "M.052", ISSUED,
        )
        assert issued["issued_at"] == NOW and issued["selection_reason"] == SELECTION_FIRST_ELIGIBLE
        assert issued["week"]["iso_week"] == 50
        assert "outcome" not in issued and "reason_code" not in issued

    def test_a_refusal_without_any_delivery_has_no_last_issued(self, tmp_path, db):
        Registry(tmp_path, db).close()  # the real schema, no records
        conn = sqlite3.connect(db)  # a refusal with nothing delivered cannot come from the flow today
        conn.execute(
            "INSERT INTO request (person_id, request_id, request_json, outcome, reason_code, created_at) "
            "VALUES ('p-1', 'req-1', '{}', ?, ?, ?)",
            (OUTCOME_REFUSED, REASON_ALL_RECENT, NOW),
        )
        conn.commit()
        conn.close()
        context = _context(db)
        assert context["history_state"] == HISTORY_LAST_REFUSAL
        assert context["last_selection"]["last_issued"] is None

    def test_a_delivered_last_selection_has_no_nested_last_issued(self, tmp_path, db):
        reg = Registry(tmp_path, db)
        reg.issue("req-1")
        reg.close()
        assert "last_issued" not in _context(db)["last_selection"]

    def test_a_delivery_later_in_time_than_the_refusal_is_the_last_selection(self, tmp_path, db):
        reg = Registry(tmp_path, db, ONE_METHOD)
        reg.issue("req-1")
        reg.clock.advance(hours=1)
        reg.request("req-2")  # refused: the only method is inside the window
        reg.clock.advance(days=8)
        third = reg.issue("req-3")
        reg.close()
        last = _context(db)["last_selection"]
        assert last["recommendation_ref"] == third.result.recommendation_ref

    def test_a_refusal_tied_with_an_earlier_delivery_wins(self, tmp_path, db):
        reg = Registry(tmp_path, db, ONE_METHOD)
        reg.issue("req-1")
        assert reg.request("req-2").result.outcome == OUTCOME_REFUSED  # same second, later request
        reg.close()
        assert _context(db)["history_state"] == HISTORY_LAST_REFUSAL

    def test_a_delivery_tied_with_an_earlier_refusal_wins(self, tmp_path, db):
        reg = Registry(tmp_path, db, ONE_METHOD)
        reg.issue("req-1")
        refused = reg.request("req-2")  # refused: inside the window
        assert refused.result.outcome == OUTCOME_REFUSED
        reg.clock.advance(days=8)
        # the refusal's request moment is set to the coming delivery second, the delivery request is later
        conn = sqlite3.connect(db)
        conn.execute("UPDATE request SET created_at = ? WHERE request_id = 'req-2'", (reg.clock(),))
        conn.commit()
        conn.close()
        third = reg.issue("req-3")
        reg.close()
        last = _context(db)["last_selection"]
        assert last["recommendation_ref"] == third.result.recommendation_ref

    def test_only_the_asked_persons_records_are_seen(self, tmp_path, db):
        reg = Registry(tmp_path, db, ONE_METHOD)
        own = reg.issue("req-1", person="p-1")
        reg.clock.advance(hours=1)
        reg.issue("req-1", person="p-2")
        reg.request("req-2", person="p-2")  # p-2 is refused later still
        reg.close()
        context = _context(db, person="p-1")
        assert context["history_state"] == HISTORY_LAST_ISSUED
        assert context["last_selection"]["recommendation_ref"] == own.result.recommendation_ref


class TestReadOnly:
    def test_neither_the_file_nor_the_folder_changes(self, tmp_path):
        folder = tmp_path / "a b?c#d"
        folder.mkdir()
        db = str(folder / "reg istry?#.db")
        reg = Registry(tmp_path, db)
        reg.issue("req-1")
        reg.close()
        before = (_digest(db), sorted(os.listdir(folder)))
        assert _context(db)["history_state"] == HISTORY_LAST_ISSUED
        assert (_digest(db), sorted(os.listdir(folder))) == before

    def test_the_connection_cannot_write(self, tmp_path, db):
        Registry(tmp_path, db).close()
        conn = open_read_only(db)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM request")
        conn.close()

    def test_a_missing_file_is_not_created(self, tmp_path):
        missing = tmp_path / "absent.db"
        with pytest.raises(FileNotFoundError):
            open_read_only(str(missing))
        assert not missing.exists()

    def test_a_wal_database_is_refused_without_side_files(self, tmp_path, db):
        Registry(tmp_path, db).close()
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        before = sorted(os.listdir(tmp_path))
        with pytest.raises(StoredDataError):
            open_read_only(db)
        assert sorted(os.listdir(tmp_path)) == before

    def test_a_database_without_the_selection_column_answers_null(self, db):
        _old_database(db, selection_json_column=False)
        last = _context(db)["last_selection"]
        assert last["method_code"] == "M.052" and last["selection_reason"] is None and last["week"] is None

    @pytest.mark.parametrize("stored", ["not json", "null", "[1]"])
    def test_a_stored_selection_that_is_not_an_object_is_a_database_error(self, db, stored, capsys):
        _old_database(db, selection_json_column=True, selection_value=stored)
        assert main(["--db", db, "--person", "p-1", "--now", NOW]) == 2
        assert json.loads(capsys.readouterr().out)["error"] == "database_error"

    def test_null_lists_in_a_stored_selection_come_back_as_empty_lists(self, db):
        _old_database(db, True, json.dumps({"selection_reason": "first_eligible", "flags": None,
                                            "mentor_handoff_methods": None}))
        last = _context(db)["last_selection"]
        assert (last["flags"], last["mentor_handoff_methods"]) == ([], [])

    def test_an_issued_recommendation_without_its_request_row_still_answers(self, db):
        _old_database(db, selection_json_column=True)
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM request")
        conn.commit()
        conn.close()
        last = _context(db)["last_selection"]
        assert last["recommendation_ref"] == "ref-1" and last["selection_reason"] is None


class TestZoneAndCommandLine:
    def test_without_a_zone_there_is_no_week_now_and_a_flag(self, tmp_path, db):
        Registry(tmp_path, db).close()
        context = _context(db, timezone_name=None)
        assert context["now"]["week"] is None and context["flags"] == [FLAG_TIMEZONE_UNKNOWN]

    def test_a_malformed_zone_is_invalid_input(self, tmp_path, db, capsys):
        Registry(tmp_path, db).close()
        assert main(["--db", db, "--person", "p-1", "--timezone", "Not/AZone", "--now", NOW]) == 2
        assert json.loads(capsys.readouterr().out)["error"] == "invalid_input"

    def test_a_missing_argument_is_invalid_input_as_json(self, db, capsys):
        assert main(["--db", db]) == 2
        assert json.loads(capsys.readouterr().out)["error"] == "invalid_input"

    @pytest.mark.parametrize("name", ["absent.db", "."])
    def test_a_missing_database_or_a_folder_is_not_found(self, tmp_path, name, capsys):
        assert main(["--db", str(tmp_path / name), "--person", "p-1"]) == 2
        assert json.loads(capsys.readouterr().out)["error"] == "database_not_found"

    def test_the_command_prints_the_context(self, tmp_path, db, capsys):
        reg = Registry(tmp_path, db)
        reg.issue("req-1")
        reg.close()
        assert main(["--db", db, "--person", "p-1", "--timezone", MOSCOW, "--now", NOW]) == 0
        printed = json.loads(capsys.readouterr().out)
        assert printed["history_state"] == HISTORY_LAST_ISSUED and printed["last_selection"]["method_code"] == "M.052"

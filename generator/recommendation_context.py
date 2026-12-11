"""
Read-only context of a person's last selection, for the gateway tool `recommendation_context`
(WP-521, peer session 2026-12-09-36 with Kimi and Codex; request of WP-498, letter 50 in the WP-521 mailbox).

The mentor bot needs, for the person it talks to: the person's week now, and why the method they
last received was chosen. This module answers that and nothing else:
- It only reads. The registry database is opened read-only (SQLite `mode=ro`), without the schema
  set-up that RecommendationRegistry runs on open, and without any transaction that takes a lock.
  Nothing is issued, shown or recorded, and no file is created: a missing path is an error, and a
  database in WAL mode is refused, because opening it would create the -wal and -shm side files.
- `last_selection` is the most recent of two facts: the last refusal, or the last recommendation
  delivered to the person (issue_history). Recommendations created but not delivered are skipped:
  the mentor discusses only what the person actually received. The refusal's request time is
  compared with the delivery time; on a tie the later request (request order) wins.
- `history_state`: `none` (no delivered recommendation and no refusal; the person may still have
  undelivered records), `last_issued`, `last_refusal`.
- A refusal hides nothing (WP-498 letter 55, pilot decision 10.12): when `last_selection` is a
  refusal, it also carries `last_issued`, the last recommendation delivered to the person (the same
  fields as a delivered `last_selection`, without `outcome` and `reason_code`), or null if none was
  delivered. The mentor then still sees the method the person received before the refusal. The
  field lives inside `last_selection`, so the gateway's check of the top-level shape and
  `tool_version` 1 stay as they are.
- The selection fields (reason, path, week, flags) are returned as computed when the selection was
  made; records written before they existed return null for them. A stored selection that is not
  a JSON object is a database error, never a guess.
- `now.week` is the ISO week of the person's local date at `now` (person_week.py). No zone gives
  `week: null` and the flag `timezone_unknown`; a malformed zone is invalid input.

Command line: `--db` (must exist), `--person`, optional `--timezone` and `--now`. Prints one JSON
object; on failure, bad arguments included, one JSON object with an `error` code
(database_not_found, invalid_input, database_error) and exit status 2.
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

from person_week import FLAG_TIMEZONE_UNKNOWN, format_utc, parse_utc, person_week, zone
from recommendation_registry import OUTCOME_RECOMMENDATION, OUTCOME_REFUSED

TOOL_VERSION = 1
HISTORY_NONE = "none"
HISTORY_LAST_ISSUED = "last_issued"
HISTORY_LAST_REFUSAL = "last_refusal"

_WAL_HEADER_OFFSET = 18  # SQLite file header: write version 2 means WAL mode
_WAL_VERSION = 2


class StoredDataError(Exception):
    """The registry holds something this reader cannot interpret; reported as database_error."""


def open_read_only(db_path: str) -> sqlite3.Connection:
    """A connection that cannot write and creates no file."""
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"{db_path}: registry database not found")
    with open(db_path, "rb") as handle:
        header = handle.read(_WAL_HEADER_OFFSET + 1)
    if len(header) > _WAL_HEADER_OFFSET and header[_WAL_HEADER_OFFSET] == _WAL_VERSION:
        raise StoredDataError(f"{db_path}: WAL mode database; a read-only open would create side files")
    return sqlite3.connect(f"file:{quote(os.path.abspath(db_path))}?mode=ro", uri=True)


def _selection_expr(conn: sqlite3.Connection) -> str:
    """selection_json was added after the first registry release; an older database answers null."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(request)")}
    return "r.selection_json" if "selection_json" in present else "NULL"


def _last_issued(conn: sqlite3.Connection, person_id: str, selection: str) -> Optional[tuple]:
    return conn.execute(
        f"SELECT ih.issued_at, r.rowid, ih.recommendation_ref, ih.method_code, rec.state, {selection} "
        "FROM issue_history ih "
        "LEFT JOIN request r ON r.recommendation_ref = ih.recommendation_ref "
        "LEFT JOIN recommendation rec ON rec.recommendation_ref = ih.recommendation_ref "
        "WHERE ih.person_id = ? ORDER BY ih.issued_at DESC, ih.rowid DESC LIMIT 1",
        (person_id,),
    ).fetchone()


def _last_refusal(conn: sqlite3.Connection, person_id: str, selection: str) -> Optional[tuple]:
    return conn.execute(
        f"SELECT r.created_at, r.rowid, r.reason_code, {selection} FROM request r "
        "WHERE r.person_id = ? AND r.outcome = ? ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
        (person_id, OUTCOME_REFUSED),
    ).fetchone()


def _refusal_is_later(refusal: tuple, issued: Optional[tuple]) -> bool:
    """Time first; on a tie the later request. An issued row without its request loses the tie."""
    if issued is None:
        return True
    if refusal[0] != issued[0]:
        return refusal[0] > issued[0]
    return issued[1] is None or refusal[1] > issued[1]


def _selection_fields(selection_json: Optional[str]) -> dict:
    if selection_json is None:
        selection = {}
    else:
        try:
            selection = json.loads(selection_json)
        except json.JSONDecodeError as exc:
            raise StoredDataError(f"stored selection is not valid JSON: {exc}") from exc
        if not isinstance(selection, dict):
            raise StoredDataError(f"stored selection is not a JSON object: {type(selection).__name__}")
    return {
        "selection_reason": selection.get("selection_reason"),
        "selection_path": selection.get("selection_path"),
        "selection_basis": None,  # raw-v0 basis: no method-to-slot mapping yet
        "week": selection.get("week"),
        "computed_at": selection.get("computed_at"),
        "mentor_handoff_methods": selection.get("mentor_handoff_methods") or [],
        "flags": selection.get("flags") or [],
    }


def _issued_fields(issued: tuple) -> dict:
    """The delivered recommendation's own fields, as `_last_issued` reads them."""
    issued_at, _rowid, recommendation_ref, method_code, state, selection_json = issued
    return {
        "recommendation_ref": recommendation_ref, "method_code": method_code,
        "issued_at": issued_at, "state": state, **_selection_fields(selection_json),
    }


def recommendation_context(
    conn: sqlite3.Connection, person_id: str, now: str, timezone_name: Optional[str] = None
) -> dict:
    """The tool's answer for one person at the moment `now` (YYYY-MM-DDTHH:MM:SSZ)."""
    if not person_id:
        raise ValueError("person_id must be a non-empty string")
    zone(timezone_name)
    moment = parse_utc(now)
    selection = _selection_expr(conn)
    issued = _last_issued(conn, person_id, selection)
    refusal = _last_refusal(conn, person_id, selection)

    if refusal is not None and _refusal_is_later(refusal, issued):
        created_at, _rowid, reason_code, selection_json = refusal
        history_state = HISTORY_LAST_REFUSAL
        last = {
            "outcome": OUTCOME_REFUSED, "recommendation_ref": None, "method_code": None,
            "reason_code": reason_code, "issued_at": None, "state": None,
            **_selection_fields(selection_json),
        }
        last["computed_at"] = last["computed_at"] or created_at
        last["last_issued"] = _issued_fields(issued) if issued is not None else None
    elif issued is not None:
        history_state = HISTORY_LAST_ISSUED
        last = {"outcome": OUTCOME_RECOMMENDATION, "reason_code": None, **_issued_fields(issued)}
    else:
        history_state = HISTORY_NONE
        last = None

    return {
        "tool_version": TOOL_VERSION,
        "now": {"computed_at": now, "week": person_week(moment, timezone_name)},
        "flags": [FLAG_TIMEZONE_UNKNOWN] if timezone_name is None else [],
        "history_state": history_state,
        "last_selection": last,
    }


class _JsonArgumentParser(argparse.ArgumentParser):
    """Bad arguments answer with the same JSON error object as every other failure."""

    def error(self, message: str):
        raise ValueError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(prog="recommendation_context")
    parser.add_argument("--db", required=True, help="registry database file; opened read-only")
    parser.add_argument("--person", required=True)
    parser.add_argument("--timezone", help="IANA zone of the person, for example Europe/Moscow")
    parser.add_argument("--now", help="moment, YYYY-MM-DDTHH:MM:SSZ (default: server clock)")
    return parser


def main(argv: Optional[list] = None) -> int:
    conn = None
    try:
        args = _build_parser().parse_args(argv)
        now = args.now or format_utc(datetime.now(timezone.utc))
        conn = open_read_only(args.db)
        print(json.dumps(recommendation_context(conn, args.person, now, args.timezone), ensure_ascii=False))
        return 0
    except FileNotFoundError as exc:
        error = ("database_not_found", exc)
    except ValueError as exc:
        error = ("invalid_input", exc)
    except (sqlite3.DatabaseError, StoredDataError) as exc:
        error = ("database_error", exc)
    finally:
        if conn is not None:
            conn.close()
    print(json.dumps({"error": error[0], "message": str(error[1])}, ensure_ascii=False))
    return 2


if __name__ == "__main__":
    sys.exit(main())

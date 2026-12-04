"""Assemble an on-demand guide from the pilot's published daily material or an accepted trial.

Paths and the account binding belong to the host. The caller supplies neither a path
nor a claim that a recommendation was accepted. Preparing content never records delivery.
"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml
from recommendation_flow import _raw_ref, load_catalog_snapshot
from recommendation_registry import ISSUED, compute_content_hash


class GuideUnavailable(Exception):
    """A machine-readable reason the requested guide cannot be prepared."""


@dataclass(frozen=True)
class GuideSources:
    owner_account: str
    registry_person: str
    scope_config: Path
    daily_dir: Path | None
    trial_journal: Path
    catalog: Path
    registry: Path
    managed_reader: Path | None = None
    paused_days: tuple = ()

    def check_account(self, account):
        if not account or account != self.owner_account or not self.registry_person:
            raise GuideUnavailable("outside_pilot_scope")
        with self.scope_config.open(encoding="utf-8") as stream:
            config = yaml.safe_load(stream)
        allowed = (
            config.get("render_allowed_account_ids")
            if isinstance(config, dict)
            else None
        )
        if not isinstance(allowed, list) or account not in allowed:
            raise GuideUnavailable("outside_pilot_scope")

    def daily_material(self, reference):
        if self.managed_reader is not None:
            try:
                result = subprocess.run(
                    [
                        sys.executable,
                        str(self.managed_reader),
                        "--pilot-uuid",
                        self.owner_account,
                        "--file",
                        reference,
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=True,
                )
            except (subprocess.SubprocessError, OSError) as exc:
                raise GuideUnavailable("daily_material_unavailable") from exc
            return json.loads(result.stdout)["content"]
        if self.daily_dir is None:
            raise GuideUnavailable("daily_material_unavailable")
        try:
            return (self.daily_dir / Path(reference).name).read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise GuideUnavailable("daily_material_unavailable") from exc


def _accepted_proposal(journal, day, requested):
    proposed = {}
    accepted = set()
    issues = {}
    with journal.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("schema") != 1:
                raise GuideUnavailable("unknown_trial_journal_schema")
            trial = event["trial_id"]
            if event["event"] == "proposed" and event.get("recommendation_id"):
                proposed[trial] = event
            elif event["event"] == "accepted":
                accepted.add(trial)
            elif (
                event["event"] == "focus_prepared"
                and event.get("date") == day.isoformat()
            ):
                number = int(trial.rsplit("-", 1)[1])
                if number in issues:
                    raise GuideUnavailable("ambiguous_visionary_issue")
                issues[number] = event["items"]
    matches = []
    for trial, entry in proposed.items():
        if trial not in accepted or entry.get("date") != day.isoformat():
            continue
        if requested and entry["recommendation_id"] == requested or not requested:
            matches.append(entry)
    if len(matches) > 1:
        if requested:
            raise GuideUnavailable("ambiguous_accepted_recommendation")
        by_trial = {entry["trial_id"]: entry for entry in matches}
        latest = issues[max(issues)] if issues else []
        for item in latest:
            entry = by_trial.get(item["trial_id"])
            if entry and entry["recommendation_id"] == item.get("recommendation_id"):
                return entry
        raise GuideUnavailable("proposal_order_unavailable")
    if requested and not matches:
        raise GuideUnavailable("recommendation_not_accepted")
    return matches[0] if matches else None


def _source(kind, reference, content):
    return {
        "type": kind,
        "ref": reference,
        "content_hash": compute_content_hash(content),
    }


def _accepted_guide(sources, proposal):
    trial = proposal["trial_id"]
    reference = proposal["recommendation_id"]
    # Never create an empty registry or let another person's request select material.
    uri = sources.registry.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
        record = connection.execute(
            """SELECT q.method_code, r.raw_ref, r.state FROM request q
               JOIN recommendation r USING (recommendation_ref)
               WHERE q.person_id=? AND q.request_id=? AND q.recommendation_ref=?""",
            (sources.registry_person, trial, reference),
        ).fetchone()
    if not record or record[2] != ISSUED:
        raise GuideUnavailable("recommendation_unavailable")
    snapshot = load_catalog_snapshot(str(sources.catalog))
    method = snapshot.methods.get(record[0])
    if not method or not method.has_material or _raw_ref(method) != record[1]:
        raise GuideUnavailable("material_changed")
    work, action, outcome = (
        proposal[key].strip() for key in ("work", "trial", "success_sign")
    )
    why = (proposal.get("why") or "").strip()
    if not all((work, action, outcome, why)):
        raise GuideUnavailable("trial_material_incomplete")
    material = f"# {work}\n\n{why}\n\n## {action}\n\n{method.next_action}\n\n{method.criterion}\n\n{outcome}"
    provenance = [
        _source("trial", trial, f"{work}\n{why}\n{action}\n{outcome}"),
        {
            "type": "method",
            "ref": method.code,
            "version": snapshot.source_revision,
            "locator": method.material_source,
            "content_hash": record[1],
        },
    ]
    return material, provenance, reference


def prepare_guide(sources, account, for_date, recommendation_ref=None):
    """Return surface-neutral content with provenance. A missing requested source never falls back."""
    sources.check_account(account)
    day = date.fromisoformat(for_date)
    if day.isoformat() != for_date:
        raise ValueError("date must be YYYY-MM-DD")
    if for_date in sources.paused_days:
        raise GuideUnavailable("guide_paused")
    try:
        proposal = _accepted_proposal(sources.trial_journal, day, recommendation_ref)
    except FileNotFoundError as exc:
        raise GuideUnavailable("trial_journal_unavailable") from exc
    if proposal:
        content, provenance, reference = _accepted_guide(sources, proposal)
    else:
        path = f"guide/{day.isoformat()}.md"
        raw = sources.daily_material(path)
        content = raw
        if raw.startswith("---\n"):
            _, separator, body = raw[4:].partition("\n---\n")
            if separator:
                content = body.lstrip("\n")
        if not content.strip():
            raise GuideUnavailable("daily_material_unavailable")
        provenance = [_source("daily_guide", path, raw)]
        reference = None
    return {
        "date": for_date,
        "markdown": content,
        "content_hash": compute_content_hash(content),
        "sources": provenance,
        "recommendation_ref": reference,
        "basis": "accepted_recommendation" if reference else "general_daily_material",
    }


class GuideDelivery:
    """Keep one answer per client request and record its receipt once in the origin surface."""

    def __init__(self, path, sources):
        self.path = path
        self.sources = sources
        # The replay cache contains private content, including already-delivered answers.
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS guide_delivery (
                       account TEXT NOT NULL, request_id TEXT NOT NULL, surface TEXT NOT NULL,
                       parameters TEXT NOT NULL, receipt_id TEXT UNIQUE NOT NULL,
                       response TEXT NOT NULL, issued_at TEXT,
                       PRIMARY KEY (account, surface, request_id))"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS guide_issued (
                       pilot TEXT NOT NULL, doc_type TEXT NOT NULL, surface TEXT NOT NULL,
                       surface_version TEXT NOT NULL, presence_session_id TEXT NOT NULL,
                       for_date TEXT NOT NULL, lesson_ref TEXT, assembled_by_run TEXT NOT NULL,
                       content_hash TEXT NOT NULL, ts TEXT NOT NULL,
                       PRIMARY KEY(pilot, surface, presence_session_id, for_date, content_hash))"""
            )
            db.commit()

    def prepare(
        self,
        account,
        surface,
        request_id,
        for_date,
        recommendation_ref=None,
        *,
        presence_session_id=None,
    ):
        self.sources.check_account(account)
        if (
            not isinstance(request_id, str)
            or not request_id.strip()
            or len(request_id) > 128
        ):
            raise ValueError("invalid request_id")
        if not isinstance(surface, str) or not surface.strip() or len(surface) > 64:
            raise ValueError("invalid surface")
        parameters = [for_date, recommendation_ref]
        if presence_session_id is not None:
            if (
                not isinstance(presence_session_id, str)
                or not 1 <= len(presence_session_id.strip()) <= 128
            ):
                raise ValueError("invalid presence session")
            parameters.append(presence_session_id)
        params = json.dumps(parameters)
        if for_date in self.sources.paused_days:
            raise GuideUnavailable("guide_paused")
        key = (account, surface, request_id)
        lookup = """SELECT parameters, receipt_id, response FROM guide_delivery
                    WHERE account=? AND surface=? AND request_id=?"""
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            row = db.execute(lookup, key).fetchone()
            if row is None:
                answer = prepare_guide(
                    self.sources, account, for_date, recommendation_ref
                )
                with db:
                    db.execute(
                        """INSERT INTO guide_delivery
                           (account,surface,request_id,parameters,receipt_id,response) VALUES (?,?,?,?,?,?)
                           ON CONFLICT(account,surface,request_id) DO NOTHING""",
                        (
                            *key,
                            params,
                            str(uuid.uuid4()),
                            json.dumps(answer, ensure_ascii=False),
                        ),
                    )
                    row = db.execute(lookup, key).fetchone()
            if row[0] != params:
                raise GuideUnavailable("request_conflict")
            return {"status": "ready", "receipt_id": row[1], **json.loads(row[2])}

    def confirm(
        self,
        account,
        surface,
        receipt_id,
        presence_session_id,
        surface_version,
        *,
        expected_date=None,
    ):
        self.sources.check_account(account)
        if surface not in {"browser", "cabinet", "bot"}:
            raise ValueError("unknown delivery surface")
        for value in (presence_session_id, surface_version):
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ValueError("invalid surface version or presence session")
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            key = (account, surface, receipt_id)
            row = db.execute(
                "SELECT response, parameters FROM guide_delivery WHERE account=? AND surface=? AND receipt_id=?",
                key,
            ).fetchone()
            if row is None:
                raise GuideUnavailable("unknown_receipt")
            parameters = json.loads(row[1])
            if (expected_date is not None or len(parameters) > 2) and parameters[
                2:
            ] != [presence_session_id]:
                raise GuideUnavailable("unknown_receipt")
            guide = json.loads(row[0])
            if expected_date is not None and guide["date"] != expected_date:
                raise GuideUnavailable("current_day_only")
            if guide["date"] in self.sources.paused_days:
                raise GuideUnavailable("guide_paused")
            event_key = (
                account,
                surface,
                presence_session_id,
                guide["date"],
                guide["content_hash"],
            )
            changed = db.execute(
                """INSERT INTO guide_issued
                   (pilot,surface,presence_session_id,for_date,content_hash,doc_type,
                    surface_version,assembled_by_run,ts)
                   VALUES (?,?,?,?,?,'guide',?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                   ON CONFLICT(pilot,surface,presence_session_id,for_date,content_hash) DO NOTHING""",
                (*event_key, surface_version, receipt_id),
            ).rowcount
            (issued_at,) = db.execute(
                """SELECT ts FROM guide_issued WHERE pilot=? AND surface=? AND presence_session_id=?
                   AND for_date=? AND content_hash=?""",
                event_key,
            ).fetchone()
            db.execute(
                """UPDATE guide_delivery SET issued_at=COALESCE(issued_at,?)
                   WHERE account=? AND surface=? AND receipt_id=?""",
                (issued_at, *key),
            )
            return {
                "status": "issued",
                "receipt_id": receipt_id,
                "issued_at": issued_at,
                "new": bool(changed),
            }


def main(argv=None):
    """Local trusted adapter. An internet-facing caller must derive account and surface itself."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-account", required=True)
    parser.add_argument("--registry-person", required=True)
    parser.add_argument("--scope-config", required=True, type=Path)
    daily = parser.add_mutually_exclusive_group(required=True)
    daily.add_argument("--daily-dir", type=Path)
    daily.add_argument("--managed-reader", type=Path)
    parser.add_argument("--trial-journal", required=True, type=Path)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument(
        "--pause-on",
        action="append",
        type=date.fromisoformat,
        default=[],
        help="Host's pause decision for a day (repeatable)",
    )
    parser.add_argument("--delivery-db", required=True, type=Path)
    parser.add_argument("--account", required=True)
    parser.add_argument("--surface", required=True)
    commands = parser.add_subparsers(dest="operation", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--request-id", required=True)
    prepare.add_argument("--date", required=True)
    prepare.add_argument("--recommendation-ref")
    confirm = commands.add_parser("confirm")
    confirm.add_argument("--receipt-id", required=True)
    confirm.add_argument("--presence-session-id", required=True)
    confirm.add_argument("--surface-version", required=True)
    args = parser.parse_args(argv)
    sources = GuideSources(
        args.owner_account,
        args.registry_person,
        args.scope_config,
        args.daily_dir,
        args.trial_journal,
        args.catalog,
        args.registry,
        args.managed_reader,
        tuple(d.isoformat() for d in args.pause_on),
    )
    try:
        sources.check_account(args.account)
        delivery = GuideDelivery(args.delivery_db, sources)
        if args.operation == "prepare":
            answer = delivery.prepare(
                args.account,
                args.surface,
                args.request_id,
                args.date,
                args.recommendation_ref,
            )
        else:
            answer = delivery.confirm(
                args.account,
                args.surface,
                args.receipt_id,
                args.presence_session_id,
                args.surface_version,
            )
    except GuideUnavailable as exc:
        print(json.dumps({"status": "unavailable", "reason": str(exc)}))
        return 1
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, yaml.YAMLError):
        print(
            json.dumps({"status": "unavailable", "reason": "invalid_input_or_source"})
        )
        return 1
    print(json.dumps(answer, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

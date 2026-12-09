"""
Server recommendation flow (WP-521 F12): choose a method from the catalog snapshot, issue it
through the registry, confirm delivery. A thin layer over RecommendationRegistry; it owns the
selection and the three inputs the registry knows nothing about.

Inputs and what is real today (peer session 2026-11-25):
- Catalog snapshot: a JSON file built outside this repository (it carries method texts in the
  author's language, which this repository does not allow). Only methods with necessity "core",
  with material for the next action and the criterion, with every prerequisite already done by
  the person, and not done themselves are eligible. An umbrella method is eligible only when the
  snapshot gives it material of its own.
- Order among eligible methods: the catalog's own order field, then the code. That order is a
  working hypothesis of the catalog owners, not a rule; every recommendation carries the flag
  `selection_provisional` so a consumer never presents it as one.
- Slot of the person's bottleneck: read by the caller from the diagnostics table and passed in.
  There is no data that maps a method to a slot, so the slot is returned as information only and
  never filters. No slot gives the flag `slot_unknown`.
- Methods the person already passed (checklist): the mapping between checklist facts and catalog
  codes is not connected, so the caller passes an empty set; then a method with prerequisites is
  not eligible (a prerequisite is never assumed done).
- Grounding gate (WP-498): not integrated. Until it is, `request` records the check itself and
  the only real check is that the shown texts still match the stored hash (a recommendation whose
  texts changed stays `created` and cannot be confirmed). The caller makes one call, `confirm`,
  which moves the state through shown to issued. The `show` command stays for the test stage and
  records the check on the caller's word; the real gate replaces the recording inside `request`,
  not the caller's call.

Short action (pilot decision 27.11, WP-622 I-32): the morning message shows the method as one line
of at most SHORT_ACTION_MAX characters, so a snapshot may carry `short_action`, a short version of
the next action written by the catalog owner. It is optional: a method without it is still eligible
and the response carries null, and the caller then shows no method line. A short action over the
limit or spanning lines makes the snapshot invalid. The length is counted the way the caller counts
it, after collapsing runs of whitespace into one space (the caller's limit is the same, kept in sync by
hand); the text itself is returned and hashed as written. It is part of the shown texts, so it is part of the hash; a method without it hashes exactly
as before the field existed, so earlier requests replay unchanged.

Week and selection reason (pilot decision 2026-12-09, peer session 2026-12-09-26 with Kimi and Codex,
cold review by Fable). Both are computed here, never by a model, and returned with the response
(`response_version` 2):
- One moment per request (`now`, default the registry clock) drives the seven-day window and the
  week. The week is the ISO week of the person's local date in their IANA zone (person_week.py); no
  zone gives `week: null` and the flag `timezone_unknown`. The week does not steer selection yet.
- `selection_reason` names why this method, from a closed list: `first_eligible` (first eligible in
  catalog order), `skipped_recent_issuance` (earlier eligible methods were issued within the window),
  `repeat_not_mastered` (the person tried the method and did not master it). `selection_path` is
  `catalog`. `selection_basis` (raw-v0: bottleneck|qualification|connected_source) stays null until a
  method can be mapped to a slot.
- Three facts, three rules: issued -> not again for seven days; outcome `not_mastered` -> allowed
  again before the window ends, at most REPEAT_LIMIT repeats, then the method is listed in
  `mentor_handoff_methods` and, if nothing else is left, the refusal is `handoff_to_mentor`; outcome
  `mastered` -> counts as done (does not return, opens the methods that depend on it). Outcomes come
  from the caller (`outcomes`); without them the response carries `mastery_unknown`.
- Time zone and outcomes are part of the idempotency key (a retry must send the same ones); the
  computed values are stored outside it and a replay returns them as computed, with `computed_at`.

Reason codes of a refusal: `no_verifiable_method`, `all_recently_issued`, `handoff_to_mentor`; a
consumer treats an unknown code as a plain refusal.
Replay: a retry with the same (person_id, request_id) and the same parameters returns the stored
outcome without selecting again, so it never depends on today's history, and two identical
requests racing each other both get the one stored outcome. The set of methods the person
already passed is not part of the key: a retry with another set still returns the stored outcome.
If the catalog snapshot changed since the first request so that the method's material no longer
matches the stored hash, the replay says so (`material_changed`; the catalog revision alone does not count) and returns no texts: a person
is never shown a text that differs from the one registered; a new calculation needs a new
request_id. A recommendation that expired or failed is returned with its state and the flag
`recommendation_not_live`.

Command line: `init` creates the database; every other command refuses a missing file, so a
typo in --db never starts an empty history. Failures print one JSON object with an `error`
code and exit with status 2: request_conflict, transition_rejected, invalid_input,
database_not_found, database_error.
"""

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field, replace
from typing import Optional

from person_week import FLAG_TIMEZONE_UNKNOWN, parse_utc, person_week, zone
from selection_rules import (
    FLAG_MASTERY_UNKNOWN,
    OUTCOME_MASTERED,
    OUTCOME_NOT_MASTERED,
    REASON_HANDOFF,
    REPEAT_LIMIT,
    SELECTION_FIRST_ELIGIBLE,
    SELECTION_REPEAT_NOT_MASTERED,
    SELECTION_SKIPPED_RECENT,
    check_outcomes,
    codes_with,
)
from recommendation_registry import (
    CREATED,
    EXPIRED,
    FAILED,
    GROUNDING_CHECKED,
    ISSUED,
    OUTCOME_RECOMMENDATION,
    SHOWN,
    RecommendationIssued,
    RecommendationRegistry,
    RepeatLimitReached,
    RequestConflict,
    RequestResult,
    TransitionRejected,
    compute_content_hash,
)

CORE = "core"
REASON_NO_METHOD = "no_verifiable_method"
REASON_ALL_RECENT = "all_recently_issued"
FLAG_SLOT_UNKNOWN = "slot_unknown"
FLAG_SELECTION_PROVISIONAL = "selection_provisional"
FLAG_MATERIAL_UNAVAILABLE = "material_unavailable"
FLAG_MATERIAL_CHANGED = "material_changed"
FLAG_NOT_LIVE = "recommendation_not_live"
SELECTION_PATH_CATALOG = "catalog"
RESPONSE_VERSION = 2
WINDOW_DAYS = 7
SHORT_ACTION_MAX = 80  # keep in sync with MAX_METHOD_CHARS of the morning message reader (WP-623)
RESERVED_PARAM_KEYS = ("slot", "slot_cut_date", "timezone", "outcomes")


@dataclass(frozen=True)
class Method:
    code: str
    necessity: str
    order: int
    prerequisites: tuple
    next_action: Optional[str]
    criterion: Optional[str]
    short_action: Optional[str] = None
    material_source: Optional[dict] = None

    @property
    def has_material(self) -> bool:
        return bool(self.next_action) and bool(self.criterion)


@dataclass(frozen=True)
class CatalogSnapshot:
    source_revision: str
    methods: dict


@dataclass
class FlowOutcome:
    result: RequestResult
    method: Optional[Method]
    slot: Optional[str]
    slot_cut_date: Optional[str]
    flags: tuple = field(default_factory=tuple)
    state: Optional[str] = None  # registry state of the recommendation; None for a refusal
    selection: Optional[dict] = None  # week, reason, path as computed for the request; None for older records


@dataclass(frozen=True)
class Choice:
    method: Optional[Method]
    selection_reason: Optional[str]
    refusal: Optional[str]
    mentor_handoff: tuple


def choose_method(candidates: list, recent: set, not_mastered: frozenset, repeats_used: dict) -> Choice:
    """
    The first candidate in catalog order that may be issued now. A method not mastered is allowed
    inside the window until it was repeated REPEAT_LIMIT times; after that it goes to the mentor.
    Every such method is listed for the mentor, wherever it stands relative to the chosen one. A
    refusal is `handoff_to_mentor` only when nothing else is left: methods held back by the window
    come back on their own, so their refusal stays `all_recently_issued`.
    """
    handoff = tuple(
        m.code for m in candidates if m.code in not_mastered and repeats_used.get(m.code, 0) >= REPEAT_LIMIT
    )
    skipped_recent = False
    for method in candidates:
        if method.code in handoff:
            continue
        if method.code in not_mastered:
            return Choice(method, SELECTION_REPEAT_NOT_MASTERED, None, handoff)
        if method.code in recent:
            skipped_recent = True
            continue
        reason = SELECTION_SKIPPED_RECENT if skipped_recent else SELECTION_FIRST_ELIGIBLE
        return Choice(method, reason, None, handoff)
    if skipped_recent:
        refusal = REASON_ALL_RECENT
    elif handoff:
        refusal = REASON_HANDOFF
    else:
        refusal = REASON_NO_METHOD
    return Choice(None, None, refusal, handoff)



@dataclass
class DeliveryConfirmation:
    recommendation_ref: str
    event: Optional[RecommendationIssued]  # None: delivery was already confirmed by an earlier call


def _short_action(material: dict, code: str) -> Optional[str]:
    value = material.get("short_action")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise ValueError(f"{code}: short_action must be one non-empty line")
    shown_length = len(" ".join(value.split()))  # how the morning message reader counts it (WP-623)
    if shown_length > SHORT_ACTION_MAX:
        raise ValueError(f"{code}: short_action has {shown_length} characters, the limit is {SHORT_ACTION_MAX}")
    return value


def load_catalog_snapshot(path: str) -> CatalogSnapshot:
    with open(path, encoding="utf-8") as handle:
        raw = json.load(handle)
    methods = {}
    for entry in raw["methods"]:
        material = entry.get("material") or {}
        if not entry["code"] or not entry["code"].isascii():
            raise ValueError(f"method code must be a non-empty ASCII string, got {entry['code']!r}")
        methods[entry["code"]] = Method(
            code=entry["code"],
            necessity=entry["necessity"],
            order=int(entry["order"]),
            prerequisites=tuple(entry.get("prerequisites", [])),
            next_action=material.get("next_action"),
            criterion=material.get("criterion"),
            short_action=_short_action(material, entry["code"]),
            material_source=entry.get("material_source"),
        )
    return CatalogSnapshot(source_revision=raw["source_revision"], methods=methods)


def eligible_methods(snapshot: CatalogSnapshot, done_codes: frozenset) -> list:
    """Core methods with material, not yet done, whose prerequisites are all done; catalog order."""
    candidates = [
        m
        for m in snapshot.methods.values()
        if m.necessity == CORE
        and m.has_material
        and m.code not in done_codes
        and all(prerequisite in done_codes for prerequisite in m.prerequisites)
    ]
    return sorted(candidates, key=lambda m: (m.order, m.code))


def _raw_ref(method: Method) -> str:
    """Hash of what the person is shown. The catalog revision is deliberately not part of it: the
    catalog is edited often, and a new revision with the same texts must not turn every retry of an
    earlier request into `material_changed`. The short action enters only when present, so a method
    without one keeps the hash it had before the field existed."""
    shown = {
        "method": method.code,
        "next_action": method.next_action,
        "criterion": method.criterion,
    }
    if method.short_action is not None:
        shown["short_action"] = method.short_action
    payload = json.dumps(
        shown,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return compute_content_hash(payload)


class RecommendationFlow:
    def __init__(self, registry: RecommendationRegistry, snapshot: CatalogSnapshot):
        self._registry = registry
        self._snapshot = snapshot

    def request(
        self,
        person_id: str,
        request_id: str,
        params: dict,
        slot: Optional[str] = None,
        slot_cut_date: Optional[str] = None,
        done_codes: frozenset = frozenset(),
        timezone_name: Optional[str] = None,
        outcomes: Optional[dict] = None,
        now: Optional[str] = None,
    ) -> FlowOutcome:
        """
        Idempotent by (person_id, request_id). The slot and its date, the time zone and the outcomes
        are part of the stored parameters: the same key with any of them changed is a
        RequestConflict. A zone or outcomes not given are left out of the key, so requests stored
        before they existed replay unchanged. `now` (YYYY-MM-DDTHH:MM:SSZ) fixes the request's moment.
        """
        reserved = [key for key in RESERVED_PARAM_KEYS if key in params]
        if reserved:
            raise ValueError(f"params must not contain {reserved}: pass them as their own arguments")
        zone(timezone_name)
        check_outcomes(outcomes)
        # `now` comes from the trusted server route (and tests); it is not bounded by the clock here.
        moment = now if now is not None else self._registry.now()
        parse_utc(moment)
        key_params = {**params, "slot": slot, "slot_cut_date": slot_cut_date}
        if timezone_name is not None:
            key_params["timezone"] = timezone_name
        if outcomes is not None:
            key_params["outcomes"] = outcomes
        stored = self._registry.replay_request(person_id, request_id, key_params)
        if stored is None:
            try:
                stored = self._issue_new(
                    person_id, request_id, key_params, done_codes, moment, timezone_name, outcomes
                )
            except RequestConflict:
                # An identical request raced this one and stored a different pick. The stored
                # outcome wins when the parameters match; replay_request raises if they do not.
                stored = self._registry.replay_request(person_id, request_id, key_params)
                if stored is None:
                    raise
        return self._mark_grounded(self._outcome(stored, slot, slot_cut_date))

    def _mark_grounded(self, outcome: FlowOutcome) -> FlowOutcome:
        """
        Record the grounding check for a recommendation whose shown texts still match the stored
        hash (method is None otherwise, and the state stays `created`, so no confirm can follow).
        Safe to repeat and to race: a recommendation already past `created` is left alone.
        """
        if outcome.state != CREATED or outcome.method is None:
            return outcome
        ref = outcome.result.recommendation_ref
        try:
            self._registry.mark_grounding_checked(ref)
        except TransitionRejected:
            pass  # an identical request marked it first; the state read below is the truth
        return replace(outcome, state=self._registry.state_of(ref))

    def _issue_new(
        self,
        person_id: str,
        request_id: str,
        key_params: dict,
        done_codes: frozenset,
        moment: str,
        timezone_name: Optional[str],
        outcomes: Optional[dict],
    ) -> RequestResult:
        mastered = codes_with(outcomes, OUTCOME_MASTERED)
        not_mastered = codes_with(outcomes, OUTCOME_NOT_MASTERED)
        candidates = eligible_methods(self._snapshot, frozenset(done_codes) | mastered)
        recent = self._registry.methods_issued_since(person_id, days=WINDOW_DAYS, at=moment)
        repeats_used = self._registry.repeats_used(person_id) if not_mastered else {}
        computed_flags = []
        if timezone_name is None:
            computed_flags.append(FLAG_TIMEZONE_UNKNOWN)
        if not outcomes:
            computed_flags.append(FLAG_MASTERY_UNKNOWN)
        week = person_week(parse_utc(moment), timezone_name)
        while True:
            choice = choose_method(candidates, recent, not_mastered, repeats_used)
            selection = {
                "computed_at": moment,
                "week": week,
                "selection_reason": choice.selection_reason,
                "selection_path": SELECTION_PATH_CATALOG,
                "mentor_handoff_methods": list(choice.mentor_handoff),
                "flags": computed_flags,
            }
            if choice.method is None:
                return self._registry.refuse_request(
                    person_id, request_id, key_params, choice.refusal, at=moment, selection=selection
                )
            is_repeat = choice.selection_reason == SELECTION_REPEAT_NOT_MASTERED
            try:
                return self._registry.request_recommendation(
                    person_id, request_id, key_params, _raw_ref(choice.method), choice.method.code,
                    at=moment, selection=selection, repeat_limit=REPEAT_LIMIT if is_repeat else None,
                )
            except RepeatLimitReached as exc:
                # A parallel request took the last repeat after the count above; choose again.
                repeats_used = {**repeats_used, exc.method_code: exc.used}

    def _outcome(self, result: RequestResult, slot: Optional[str], slot_cut_date: Optional[str]) -> FlowOutcome:
        flags = []
        method = None
        state = None
        if result.outcome == OUTCOME_RECOMMENDATION:
            state = self._registry.state_of(result.recommendation_ref)
            flags.append(FLAG_SELECTION_PROVISIONAL)
            method = self._snapshot.methods.get(result.method_code)
            if method is None or not method.has_material:
                flags.append(FLAG_MATERIAL_UNAVAILABLE)
                method = None
            elif _raw_ref(method) != result.raw_ref:
                flags.append(FLAG_MATERIAL_CHANGED)
                method = None
            if state in (EXPIRED, FAILED):
                flags.append(FLAG_NOT_LIVE)
        if slot is None:
            flags.append(FLAG_SLOT_UNKNOWN)
        if result.selection is not None:
            flags.extend(result.selection["flags"])
        return FlowOutcome(result, method, slot, slot_cut_date, tuple(flags), state, result.selection)

    def show(self, recommendation_ref: str) -> str:
        """
        Test stage: record the grounding check as passed on the caller's word and the show as done.
        Safe to repeat and to resume after a crash between the two steps; returns the state reached.
        """
        state = self._registry.state_of(recommendation_ref)
        if state == CREATED:
            self._registry.mark_grounding_checked(recommendation_ref)
            state = GROUNDING_CHECKED
        if state == GROUNDING_CHECKED:
            self._registry.mark_shown(recommendation_ref)
            state = SHOWN
        if state not in (SHOWN, ISSUED):
            raise TransitionRejected(f"{recommendation_ref}: cannot show from state {state}")
        return state

    def confirm_delivery(
        self, recommendation_ref: str, surface: str, session_ref: Optional[str] = None
    ) -> DeliveryConfirmation:
        """
        Confirm that the person was shown the recommendation: one step from the caller's side. The
        grounding check was recorded by `request`; this call moves grounding_checked to shown and
        then to issued. Raises TransitionRejected unless the recommendation ends up issued (for
        example a state `created`, whose texts failed the check), so a caller never reads
        "nothing returned" as success.
        """
        if self._registry.state_of(recommendation_ref) == GROUNDING_CHECKED:
            try:
                self._registry.mark_shown(recommendation_ref)
            except TransitionRejected:
                pass  # a parallel confirm moved it first; the issue step below decides the outcome
        event =self._registry.confirm_issued(recommendation_ref, surface=surface, session_ref=session_ref)
        state = self._registry.state_of(recommendation_ref)
        if state != ISSUED:
            raise TransitionRejected(f"{recommendation_ref}: delivery not confirmed, state is {state}")
        return DeliveryConfirmation(recommendation_ref, event)


def _outcome_json(outcome: FlowOutcome) -> dict:
    result = outcome.result
    method = outcome.method
    selection = outcome.selection or {}
    return {
        "response_version": RESPONSE_VERSION,
        "outcome": result.outcome,
        "replayed": result.replayed,
        "recommendation_ref": result.recommendation_ref,
        "state": outcome.state,
        "method_code": result.method_code,
        "reason_code": result.reason_code,
        "next_action": method.next_action if method else None,
        "criterion": method.criterion if method else None,
        "short_action": method.short_action if method else None,
        "slot": outcome.slot,
        "slot_cut_date": outcome.slot_cut_date,
        "selection_basis": None,  # raw-v0 basis: no method-to-slot mapping yet
        "selection_reason": selection.get("selection_reason"),
        "selection_path": selection.get("selection_path"),
        "week": selection.get("week"),
        "computed_at": selection.get("computed_at"),
        "mentor_handoff_methods": selection.get("mentor_handoff_methods", []),
        "flags": list(outcome.flags),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="recommendation_flow")
    parser.add_argument("--db", required=True, help="registry database file (no default on purpose)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create the database file; every other command refuses a missing file")
    request = commands.add_parser("request", help="issue or replay a recommendation")
    request.add_argument("--snapshot", required=True)
    request.add_argument("--person", required=True)
    request.add_argument("--request-id", required=True)
    request.add_argument("--params-json", required=True, help='JSON object, for example {"case": "...", "probe": "..."}')
    request.add_argument("--slot")
    request.add_argument("--slot-cut-date")
    request.add_argument("--timezone", help="IANA zone of the person, for example Europe/Moscow")
    request.add_argument(
        "--outcomes-json", help='outcomes of earlier methods, for example {"M.026": "not_mastered"}'
    )
    request.add_argument("--now", help="moment of the request, YYYY-MM-DDTHH:MM:SSZ (default: server clock)")
    show = commands.add_parser("show", help="test stage: record grounding as passed and the show as done")
    show.add_argument("--ref", required=True)
    confirm = commands.add_parser("confirm", help="confirm the delivery of a shown recommendation")
    confirm.add_argument("--ref", required=True)
    confirm.add_argument("--surface", required=True)
    confirm.add_argument("--session-ref")
    commands.add_parser("events", help="list outbox events not delivered yet")
    delivered = commands.add_parser("delivered", help="mark an outbox event as delivered")
    delivered.add_argument("--event-id", required=True)
    return parser


def _run_command(args: argparse.Namespace, registry: RecommendationRegistry) -> dict:
    if args.command == "init":
        return {"database": args.db, "created": True}
    if args.command == "request":
        flow = RecommendationFlow(registry, load_catalog_snapshot(args.snapshot))
        params = json.loads(args.params_json)
        if not isinstance(params, dict):
            raise ValueError("--params-json must be a JSON object")
        outcomes = json.loads(args.outcomes_json) if args.outcomes_json is not None else None
        return _outcome_json(
            flow.request(
                args.person, args.request_id, params, args.slot, args.slot_cut_date,
                timezone_name=args.timezone, outcomes=outcomes, now=args.now,
            )
        )
    flow = RecommendationFlow(registry, CatalogSnapshot("none", {}))
    if args.command == "show":
        return {"recommendation_ref": args.ref, "state": flow.show(args.ref)}
    if args.command == "confirm":
        confirmation = flow.confirm_delivery(args.ref, args.surface, args.session_ref)
        return {"recommendation_ref": args.ref, "state": ISSUED, "new": confirmation.event is not None}
    if args.command == "events":
        return {"events": registry.pending_events()}
    registry.mark_event_delivered(args.event_id)
    return {"event_id": args.event_id, "delivered": True}


# Exceptions mapped to a stable error code; anything else is a bug and keeps its traceback.
_ERROR_CODES = (
    (RequestConflict, "request_conflict"),
    (TransitionRejected, "transition_rejected"),
    (ValueError, "invalid_input"),  # includes json.JSONDecodeError
    (KeyError, "invalid_input"),
    (FileNotFoundError, "invalid_input"),
    (sqlite3.DatabaseError, "database_error"),
)


def main(argv: Optional[list] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command != "init" and not os.path.exists(args.db):
        print(json.dumps({"error": "database_not_found", "message": f"{args.db}: run init first"}))
        return 2
    registry = None
    try:
        registry = RecommendationRegistry(args.db)
        print(json.dumps(_run_command(args, registry), ensure_ascii=False))
        return 0
    except tuple(kind for kind, _ in _ERROR_CODES) as exc:
        code = next(name for kind, name in _ERROR_CODES if isinstance(exc, kind))
        print(json.dumps({"error": code, "message": str(exc)}, ensure_ascii=False))
        return 2
    finally:
        if registry is not None:
            registry.close()


if __name__ == "__main__":
    sys.exit(main())

"""
Tests for library_selection.py (WP-521 F12/F14, gate A).

Cases S1, S2, S3, S4, S6 are the joint sample of WP-608 (inbox item I-46 of WP-521): live
library server 1.1.0, release fc08ad33, search order as recorded there. Verdicts are the ones the
WP-608 writer derived from the card fields; each quote below is a verbatim card item, checked by
the module itself. S3 runs twice: the person's case has a session record, or it says nothing
about one. Synthetic cases cover what the sample does not (its "not covered" items 1-3) and the
rules agreed in peer session 2026-12-05-12.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from person_week import FLAG_TIMEZONE_UNKNOWN
from selection_rules import (
    FLAG_MASTERY_UNKNOWN,
    SELECTION_FIRST_ELIGIBLE,
    SELECTION_REPEAT_NOT_MASTERED,
    SELECTION_SKIPPED_RECENT,
)
from library_selection import (
    MISS_HANDOFF,
    SKIP_MASTERED,
    SKIP_REPEAT_LIMIT,
    APPLIES,
    FIELD_DO_NOT_USE_WHEN,
    FIELD_INPUTS,
    FIELD_USE_WHEN,
    MISS_LIBRARY_EMPTY,
    MISS_NONE_APPLICABLE,
    NOT_APPLIES,
    SKIP_NOT_APPLICABLE,
    SKIP_REFUSED_IN_SESSION,
    SKIP_SHOWN_RECENTLY,
    UNDETERMINED,
    Card,
    IssuedRecord,
    Miss,
    Question,
    Selected,
    Verdict,
    select,
)

FIXTURE = Path(__file__).parent / "fixtures" / "library_release_fc08ad33.jsonl"
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

A = "iwe:DP.METHOD.264"  # readiness check of an AI agent before work
B = "iwe:DP.METHOD.263"  # review of a finished session with AI
C = "iwe:DP.METHOD.053"  # vague worry -> problem, dissatisfaction, emotion
D = "mim:MIM.M.015"  # evaporating cloud: two concrete actions, each necessary


def _cards() -> dict:
    with FIXTURE.open(encoding="utf-8") as fh:
        return {c.method_id: c for c in (Card.from_read(json.loads(line)) for line in fh if line.strip())}


CARDS = _cards()


def ordered(*method_ids) -> list:
    return [CARDS[m] for m in method_ids]


def shown(method_id, days_ago=1, sha256=None) -> IssuedRecord:
    return IssuedRecord(method_id, sha256 or CARDS[method_id].sha256, NOW - timedelta(days=days_ago))


def quote(method_id, card_field, index) -> str:
    """One item of a card field, verbatim."""
    return CARDS[method_id].items(card_field)[index]


def no(method_id, card_field, index) -> Verdict:
    return Verdict(NOT_APPLIES, card_field, quote(method_id, card_field, index))


def ask(method_id, card_field, index) -> Verdict:
    return Verdict(UNDETERMINED, card_field, quote(method_id, card_field, index))


YES = Verdict(APPLIES)


class RecordedJudge:
    """Returns the recorded verdict for (case, card) and fails on any card it has no verdict for,
    so a test also proves which cards were never judged (excluded by history or after a pick)."""

    def __init__(self, verdicts: dict):
        self.verdicts = verdicts
        self.calls = []

    def __call__(self, card, case):
        self.calls.append(card.method_id)
        if card.method_id not in self.verdicts:
            raise AssertionError(f"judge was not expected to see {card.method_id}")
        return self.verdicts[card.method_id]


def run(order, history, verdicts, **kwargs):
    judge = RecordedJudge(verdicts)
    outcome = select(ordered(*order), history, case={}, judge=judge, now=NOW, **kwargs)
    return outcome, judge.calls


def skipped_view(outcome) -> list:
    return [(s.method_id, s.reason) for s in outcome.skipped]


# --- the joint sample of WP-608 (I-46) ---------------------------------------------------------


def test_s1_shown_first_rest_not_applicable_is_a_miss_with_reasons():
    outcome, calls = run(
        (B, A, C, D),
        [shown(B)],
        {
            A: no(A, FIELD_DO_NOT_USE_WHEN, 1),
            C: no(C, FIELD_USE_WHEN, 0),
            D: no(D, FIELD_USE_WHEN, 0),
        },
    )
    assert isinstance(outcome, Miss)
    assert outcome.reason == MISS_NONE_APPLICABLE
    assert outcome.release_id == CARDS[A].release_id
    assert skipped_view(outcome) == [
        (B, SKIP_SHOWN_RECENTLY),
        (A, SKIP_NOT_APPLICABLE),
        (C, SKIP_NOT_APPLICABLE),
        (D, SKIP_NOT_APPLICABLE),
    ]
    assert outcome.skipped[1].verdict.quote.startswith("The work has already finished and went badly")
    assert calls == [A, C, D]


def test_s2_next_in_order_is_not_taken_without_judging():
    outcome, calls = run(
        (A, B, D, C),
        [shown(A)],
        {B: no(B, FIELD_USE_WHEN, 0), D: no(D, FIELD_USE_WHEN, 0), C: no(C, FIELD_USE_WHEN, 0)},
    )
    assert isinstance(outcome, Miss)
    assert [s.reason for s in outcome.skipped] == [SKIP_SHOWN_RECENTLY] + [SKIP_NOT_APPLICABLE] * 3
    assert calls == [B, D, C]


def test_s3_with_session_record_skips_the_inapplicable_middle_card_and_picks_b():
    outcome, calls = run((A, C, B, D), [shown(A)], {C: no(C, FIELD_USE_WHEN, 0), B: YES})
    assert isinstance(outcome, Selected)
    assert outcome.card.method_id == B
    assert outcome.source.position == 3
    assert outcome.source.sha256 == CARDS[B].sha256
    assert outcome.source.release_id == CARDS[B].release_id
    assert outcome.card_changed_since_shown is None
    assert skipped_view(outcome) == [(A, SKIP_SHOWN_RECENTLY), (C, SKIP_NOT_APPLICABLE)]
    assert calls == [C, B]  # D, after the pick, is never judged


def test_s3_without_session_record_asks_the_program_one_question_about_b():
    outcome, calls = run((A, C, B, D), [shown(A)], {C: no(C, FIELD_USE_WHEN, 0), B: ask(B, FIELD_INPUTS, 0)})
    assert isinstance(outcome, Question)
    assert outcome.card.method_id == B
    assert outcome.card_field == FIELD_INPUTS
    assert outcome.condition == "A record of a finished work session: report, transcript or retrospective."
    assert calls == [C, B]  # one question, the walk stops: D is not offered instead


def test_s4_shown_first_rest_not_applicable_is_a_miss():
    outcome, _ = run(
        (C, A, B, D),
        [shown(C)],
        {A: no(A, FIELD_USE_WHEN, 0), B: no(B, FIELD_USE_WHEN, 0), D: no(D, FIELD_USE_WHEN, 0)},
    )
    assert isinstance(outcome, Miss)
    assert skipped_view(outcome)[0] == (C, SKIP_SHOWN_RECENTLY)


def test_s6_first_card_excluded_by_do_not_use_when_cloud_is_picked():
    outcome, calls = run((C, D, A, B), [], {C: no(C, FIELD_DO_NOT_USE_WHEN, 0), D: YES})
    assert isinstance(outcome, Selected)
    assert outcome.card.method_id == D
    assert outcome.source.position == 2
    assert outcome.skipped[0].verdict.quote.startswith("The person already knows the problem")
    assert calls == [C, D]


# --- what the sample does not cover ------------------------------------------------------------


def test_inapplicable_card_in_history_is_excluded_without_judging():
    # Not covered item 1: C is shown and would not apply anyway; it must not be judged at all.
    outcome, calls = run((C, D, A, B), [shown(C)], {D: YES})
    assert isinstance(outcome, Selected) and outcome.card.method_id == D
    assert calls == [D]


def test_rejection_only_by_inputs_is_a_pass_over_when_the_case_settles_it():
    # Not covered item 2: the case says the session record is missing and cannot be rebuilt.
    outcome, _ = run((B, D), [], {B: no(B, FIELD_INPUTS, 0), D: YES})
    assert isinstance(outcome, Selected) and outcome.card.method_id == D
    assert (outcome.skipped[0].verdict.card_field, outcome.skipped[0].reason) == (FIELD_INPUTS, SKIP_NOT_APPLICABLE)


def test_all_candidates_excluded_by_history_or_refusal_is_a_miss():
    outcome, calls = run((A, B), [shown(A)], {}, session_refused_ids=frozenset({B}))
    assert isinstance(outcome, Miss) and outcome.reason == MISS_NONE_APPLICABLE
    assert skipped_view(outcome) == [(A, SKIP_SHOWN_RECENTLY), (B, SKIP_REFUSED_IN_SESSION)]
    assert calls == []


def test_next_in_order_applicable_is_taken_directly():
    # Not covered item 3: the card right after the shown one applies.
    outcome, calls = run((A, B, C, D), [shown(A)], {B: YES})
    assert isinstance(outcome, Selected)
    assert (outcome.card.method_id, outcome.source.position) == (B, 2)
    assert calls == [B]


def test_question_after_a_pick_is_never_reached():
    outcome, calls = run((D, B), [], {D: YES, B: ask(B, FIELD_INPUTS, 0)})
    assert isinstance(outcome, Selected) and outcome.card.method_id == D
    assert calls == [D]


# --- history window, changed cards, refusals ---------------------------------------------------


def test_method_issued_outside_the_window_is_judged_again():
    outcome, calls = run((A, B), [shown(A, days_ago=8)], {A: YES})
    assert isinstance(outcome, Selected) and outcome.card.method_id == A
    assert calls == [A]


def test_window_is_a_parameter():
    outcome, calls = run((A, B), [shown(A, days_ago=8)], {B: YES}, history_window_days=14)
    assert isinstance(outcome, Selected) and outcome.card.method_id == B
    assert calls == [B]


def test_changed_card_is_judged_and_selected_with_a_flag_for_the_caller():
    old = "0" * 64
    outcome, calls = run((A, B), [shown(A, days_ago=2, sha256=old)], {A: YES})
    assert isinstance(outcome, Selected) and outcome.card.method_id == A
    change = outcome.card_changed_since_shown
    assert (change.shown_sha256, change.current_sha256) == (old, CARDS[A].sha256)
    assert change.shown_at == NOW - timedelta(days=2)
    assert calls == [A]


def test_latest_issue_in_the_window_decides_whether_the_card_changed():
    old = "0" * 64
    history = [shown(A, days_ago=5, sha256=old), shown(A, days_ago=1)]
    outcome, calls = run((A, B), history, {B: YES})
    assert outcome.card.method_id == B
    assert skipped_view(outcome)[0] == (A, SKIP_SHOWN_RECENTLY)
    assert calls == [B]


def test_card_back_to_a_version_seen_in_the_window_stays_excluded():
    # Shown as the current text 6 days ago, then as another text 2 days ago, now back again.
    history = [shown(A, days_ago=6), shown(A, days_ago=2, sha256="0" * 64)]
    outcome, calls = run((A, B), history, {B: YES})
    assert outcome.card.method_id == B
    assert calls == [B]


def test_issue_exactly_on_the_window_boundary_counts_as_recent():
    outcome, calls = run((A, B), [shown(A, days_ago=7)], {B: YES})
    assert outcome.card.method_id == B
    assert calls == [B]


def test_naive_datetimes_are_rejected():
    naive = IssuedRecord(A, CARDS[A].sha256, datetime(2026, 12, 4, 12, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        select(ordered(A), [naive], case={}, judge=RecordedJudge({}), now=NOW)
    with pytest.raises(ValueError, match="timezone-aware"):
        select(ordered(A), [], case={}, judge=RecordedJudge({}), now=datetime(2026, 12, 5, 12, 0))


def test_refused_ids_given_as_one_string_are_rejected():
    with pytest.raises(ValueError, match="not one string"):
        run((A,), [], {}, session_refused_ids=A)


def test_refusal_by_the_caller_moves_on_and_is_not_history():
    old = "0" * 64
    outcome, calls = run(
        (A, B), [shown(A, days_ago=2, sha256=old)], {B: YES}, session_refused_ids=frozenset({A})
    )
    assert isinstance(outcome, Selected) and outcome.card.method_id == B
    assert skipped_view(outcome)[0] == (A, SKIP_REFUSED_IN_SESSION)
    assert calls == [B]


# --- contract of the input and the judge -------------------------------------------------------


def test_empty_library_answer_is_a_miss_of_its_own_kind():
    outcome, calls = run((), [], {})
    assert isinstance(outcome, Miss)
    assert (outcome.reason, outcome.release_id, outcome.skipped) == (MISS_LIBRARY_EMPTY, None, ())
    assert calls == []


def test_judge_may_not_invent_a_condition():
    invented = Verdict(UNDETERMINED, FIELD_INPUTS, "A signed consent form.")
    with pytest.raises(ValueError, match="verbatim"):
        run((B,), [], {B: invented})


def test_judge_must_name_a_card_field():
    with pytest.raises(ValueError, match="card field"):
        run((B,), [], {B: Verdict(NOT_APPLIES, None, quote(B, FIELD_USE_WHEN, 0))})


def test_judge_status_must_be_known():
    with pytest.raises(ValueError, match="unknown status"):
        run((B,), [], {B: Verdict("maybe")})


def test_candidates_from_two_releases_are_rejected():
    other = Card(D, "another-release", CARDS[D].sha256, (), (), ())
    with pytest.raises(ValueError, match="several releases"):
        select([CARDS[A], other], [], case={}, judge=RecordedJudge({}), now=NOW)


def test_duplicate_candidate_is_rejected():
    with pytest.raises(ValueError, match="twice"):
        select([CARDS[A], CARDS[A]], [], case={}, judge=RecordedJudge({}), now=NOW)


def _read_record(**changes):
    record = {
        "method_id": A,
        "release_id": "fc08ad33",
        "sha256": CARDS[A].sha256,
        "use_when": list(CARDS[A].use_when),
        "do_not_use_when": list(CARDS[A].do_not_use_when),
        "inputs": list(CARDS[A].inputs),
    }
    record.update(changes)
    return record


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"sha256": None}, "sha256 must be a non-empty string"),
        ({"sha256": ""}, "sha256 must be a non-empty string"),
        ({"method_id": None}, "method_id must be a non-empty string"),
        ({"inputs": "A record of a finished work session."}, "inputs must be a list"),
        ({"do_not_use_when": ["ok", ""]}, "do_not_use_when must be a list"),
        ({"use_when": []}, "use_when is empty"),
        ({"use_when": None}, "use_when must be a list"),
    ],
)
def test_malformed_read_answer_is_rejected(changes, message):
    with pytest.raises(ValueError, match=message):
        Card.from_read(_read_record(**changes))


def test_well_formed_read_answer_builds_the_card():
    card = Card.from_read(_read_record())
    assert card == Card(A, "fc08ad33", CARDS[A].sha256, CARDS[A].use_when, CARDS[A].do_not_use_when, CARDS[A].inputs)


# --- week, selection reason and outcomes (pilot decisions 2026-12-09, peer session 2026-12-09-26) ---


def test_first_card_is_chosen_as_first_eligible_with_the_week_in_the_persons_zone():
    outcome, _ = run((A, B), [], {A: YES}, timezone_name="Europe/Moscow")
    assert isinstance(outcome, Selected)
    assert outcome.selection_reason == SELECTION_FIRST_ELIGIBLE
    assert outcome.context.selection_path == "library"
    assert (outcome.context.week["iso_year"], outcome.context.week["iso_week"]) == (2026, 49)
    assert outcome.context.flags == (FLAG_MASTERY_UNKNOWN,)


def test_a_card_after_a_recently_shown_one_names_that_reason_and_no_zone_is_flagged():
    outcome, _ = run((A, B), [shown(A)], {B: YES})
    assert (outcome.card.method_id, outcome.selection_reason) == (B, SELECTION_SKIPPED_RECENT)
    assert outcome.context.week is None
    assert FLAG_TIMEZONE_UNKNOWN in outcome.context.flags


def test_a_card_not_mastered_is_judged_again_inside_the_window():
    outcome, calls = run((A, B), [shown(A)], {A: YES}, outcomes={A: "not_mastered"})
    assert (outcome.card.method_id, outcome.selection_reason) == (A, SELECTION_REPEAT_NOT_MASTERED)
    assert outcome.card_changed_since_shown is None
    assert calls == [A]
    assert FLAG_MASTERY_UNKNOWN not in outcome.context.flags


def test_a_card_past_the_repeat_limit_is_passed_over_and_alone_it_is_a_handoff():
    outcome, calls = run((A,), [shown(A)], {}, outcomes={A: "not_mastered"}, repeats_used={A: 2})
    assert isinstance(outcome, Miss)
    assert outcome.reason == MISS_HANDOFF == "handoff_to_mentor"
    assert skipped_view(outcome) == [(A, SKIP_REPEAT_LIMIT)]
    assert calls == []


def test_a_mastered_card_is_passed_over_without_a_judge_call():
    outcome, calls = run((A, B), [], {B: YES}, outcomes={A: "mastered"})
    assert outcome.card.method_id == B
    assert skipped_view(outcome) == [(A, SKIP_MASTERED)]
    assert calls == [B]


def test_malformed_outcomes_are_rejected():
    with pytest.raises(ValueError):
        run((A,), [], {A: YES}, outcomes={A: "half"})


def test_every_card_past_the_repeat_limit_is_listed_for_the_mentor_even_after_a_pick():
    outcome, calls = run((A, B), [], {A: YES}, outcomes={B: "not_mastered"}, repeats_used={B: 2})
    assert outcome.card.method_id == A
    assert outcome.context.mentor_handoff == (B,)
    assert calls == [A]

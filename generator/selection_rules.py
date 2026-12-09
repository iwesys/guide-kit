"""
Rules shared by both selection paths, the catalog (recommendation_flow.py) and the method library
(library_selection.py): pilot decisions of 2026-12-09, peer session 2026-12-09-26 with Kimi and Codex.

Three facts about a method and a person, three rules:
- issued: not issued again within the seven-day window;
- outcome `not_mastered` (the person tried and it did not work or was not understood): allowed again
  before the window ends, at most REPEAT_LIMIT repeats, then the method goes to the mentor;
- outcome `mastered`: counts as done, does not come back.
Outcomes come from the caller; without them a response carries FLAG_MASTERY_UNKNOWN.

`selection_reason` names why a method was chosen, from a closed list.
"""

from typing import Optional

OUTCOME_NOT_MASTERED = "not_mastered"
OUTCOME_MASTERED = "mastered"
PERSON_OUTCOMES = (OUTCOME_NOT_MASTERED, OUTCOME_MASTERED)
REPEAT_LIMIT = 2

SELECTION_FIRST_ELIGIBLE = "first_eligible"
SELECTION_SKIPPED_RECENT = "skipped_recent_issuance"
SELECTION_REPEAT_NOT_MASTERED = "repeat_not_mastered"

REASON_HANDOFF = "handoff_to_mentor"
FLAG_MASTERY_UNKNOWN = "mastery_unknown"


def check_outcomes(outcomes: Optional[dict]) -> None:
    """None means "not given"; otherwise a flat {method code: outcome} object."""
    if outcomes is None:
        return
    if not isinstance(outcomes, dict):
        raise ValueError("outcomes must be an object {method code: outcome}")
    for code, outcome in outcomes.items():
        if not isinstance(code, str) or not code or not code.isascii():
            raise ValueError(f"outcome method code must be a non-empty ASCII string, got {code!r}")
        if outcome not in PERSON_OUTCOMES:
            raise ValueError(f"{code}: outcome must be one of {PERSON_OUTCOMES}, got {outcome!r}")


def codes_with(outcomes: Optional[dict], outcome: str) -> frozenset:
    return frozenset(code for code, value in (outcomes or {}).items() if value == outcome)

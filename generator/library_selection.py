"""
Method selection from the method library (WP-521 F12/F14).

The library search returns every card of a release in its own order, with no relevance
threshold, and does not decide applicability. This module turns that ordered list into one
outcome for a calling program (the Visionary, WP-622):

    Selected  - the first applicable candidate in library order, with its source;
    Miss      - no applicable candidate, with the reason for every candidate passed over;
    Question  - the first candidate whose condition cannot be established from the case,
                with that condition verbatim (rule of WP-608 F11 item 3: a method is never
                issued "with a caveat"; the question goes to the calling program, not to the
                person).

Rules agreed in peer session 2026-12-05-12-wp521-library-selection-run:

- A method confirmed as issued to the person within `history_window_days` is excluded by
  method_id when the current card equals any version issued in the window (same sha256).
  Times must be timezone-aware; the registry stores UTC text, convert it before calling. A changed card is
  judged like an unseen one; when it is selected, the outcome carries `card_changed_since_shown`
  and the calling program decides whether to show it (pilot decision 2026-12-05).
- `session_refused_ids` are refusals by the calling program within the current selection. They
  exclude a candidate for this call only and are never history.
- Applicability is decided by a pluggable judge, never here. Every verdict that passes over a
  card or asks a question must quote one item of that card verbatim, so a judge cannot invent
  a condition the card does not state.
- Library order is kept as returned; ties are the server's business, not re-sorted here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Optional, Sequence

APPLIES = "applies"
NOT_APPLIES = "not_applies"
UNDETERMINED = "undetermined"
VERDICT_STATUSES = (APPLIES, NOT_APPLIES, UNDETERMINED)

FIELD_USE_WHEN = "use_when"
FIELD_DO_NOT_USE_WHEN = "do_not_use_when"
FIELD_INPUTS = "inputs"
CARD_FIELDS = (FIELD_USE_WHEN, FIELD_DO_NOT_USE_WHEN, FIELD_INPUTS)

SKIP_SHOWN_RECENTLY = "shown_recently"
SKIP_REFUSED_IN_SESSION = "refused_in_session"
SKIP_NOT_APPLICABLE = "not_applicable"

MISS_LIBRARY_EMPTY = "library_returned_no_candidates"
MISS_NONE_APPLICABLE = "no_applicable_candidate"

DEFAULT_HISTORY_WINDOW_DAYS = 7


@dataclass(frozen=True)
class Card:
    """One library card as returned by the `read` operation for a fixed release."""

    method_id: str
    release_id: str
    sha256: str
    use_when: tuple
    do_not_use_when: tuple
    inputs: tuple

    @classmethod
    def from_read(cls, record: Mapping[str, Any]) -> "Card":
        """Build a card from a `read` answer; a malformed answer raises instead of being guessed."""
        ids = {key: record.get(key) for key in ("method_id", "release_id", "sha256")}
        for key, value in ids.items():
            if not isinstance(value, str) or not value:
                raise ValueError(f"card field {key} must be a non-empty string, got {value!r}")
        fields = {}
        for key in CARD_FIELDS:
            value = record.get(key, [])
            if not isinstance(value, (list, tuple)) or not all(isinstance(i, str) and i for i in value):
                raise ValueError(f"card {ids['method_id']}: {key} must be a list of non-empty strings")
            fields[key] = tuple(value)
        if not fields[FIELD_USE_WHEN]:
            raise ValueError(f"card {ids['method_id']}: use_when is empty, applicability cannot be judged")
        return cls(**ids, **fields)

    def items(self, card_field: str) -> tuple:
        return getattr(self, card_field)


@dataclass(frozen=True)
class IssuedRecord:
    """A confirmed issue of a library method to the person (created or shown-only do not count)."""

    method_id: str
    sha256: str
    issued_at: datetime


@dataclass(frozen=True)
class Verdict:
    status: str
    card_field: Optional[str] = None
    quote: Optional[str] = None
    note: str = ""
    # (condition, case fragment) pairs the judge gave for "applies"; empty for judges that give none.
    evidence: tuple = ()


Judge = Callable[[Card, Any], Verdict]


@dataclass(frozen=True)
class Skipped:
    method_id: str
    position: int
    reason: str
    verdict: Optional[Verdict] = None


@dataclass(frozen=True)
class CardChange:
    shown_sha256: str
    current_sha256: str
    shown_at: datetime


@dataclass(frozen=True)
class Source:
    method_id: str
    release_id: str
    sha256: str
    position: int


@dataclass(frozen=True)
class Selected:
    card: Card
    source: Source
    verdict: Verdict
    skipped: tuple = field(default_factory=tuple)
    card_changed_since_shown: Optional[CardChange] = None


@dataclass(frozen=True)
class Miss:
    release_id: Optional[str]
    reason: str
    skipped: tuple = field(default_factory=tuple)


@dataclass(frozen=True)
class Question:
    card: Card
    source: Source
    card_field: str
    condition: str
    skipped: tuple = field(default_factory=tuple)


def _check_candidates(candidates: Sequence[Card]) -> Optional[str]:
    releases = {c.release_id for c in candidates}
    if len(releases) > 1:
        raise ValueError(f"candidates come from several releases: {sorted(releases)}")
    ids = [c.method_id for c in candidates]
    if len(ids) != len(set(ids)):
        raise ValueError("a method_id appears twice in the candidate list")
    return next(iter(releases), None)


def _check_verdict(verdict: Verdict, card: Card) -> None:
    if verdict.status not in VERDICT_STATUSES:
        raise ValueError(f"judge returned unknown status {verdict.status!r} for {card.method_id}")
    if verdict.status == APPLIES:
        return
    if verdict.card_field not in CARD_FIELDS:
        raise ValueError(f"{verdict.status} for {card.method_id} must name a card field, got {verdict.card_field!r}")
    if verdict.quote not in card.items(verdict.card_field):
        raise ValueError(
            f"{verdict.status} for {card.method_id} must quote one {verdict.card_field} item verbatim"
        )


def _require_aware(moment: datetime, what: str) -> None:
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        raise ValueError(f"{what} must be a timezone-aware datetime, got {moment!r}")


def _issues_in_window(history: Sequence[IssuedRecord], since: datetime) -> dict:
    """method_id -> issues within the window, latest first."""
    by_method = {}
    for record in history:
        _require_aware(record.issued_at, f"issued_at of {record.method_id}")
        if record.issued_at >= since:
            by_method.setdefault(record.method_id, []).append(record)
    for records in by_method.values():
        records.sort(key=lambda r: r.issued_at, reverse=True)
    return by_method


def select(
    candidates: Sequence[Card],
    history: Sequence[IssuedRecord],
    case: Any,
    judge: Judge,
    now: datetime,
    history_window_days: int = DEFAULT_HISTORY_WINDOW_DAYS,
    session_refused_ids: frozenset = frozenset(),
):
    """Return Selected, Miss or Question for candidates in library order. See the module docstring."""
    if isinstance(session_refused_ids, str):
        raise ValueError("session_refused_ids must be a collection of method ids, not one string")
    session_refused_ids = frozenset(session_refused_ids)
    _require_aware(now, "now")
    release_id = _check_candidates(candidates)
    if not candidates:
        return Miss(release_id=None, reason=MISS_LIBRARY_EMPTY)
    recent = _issues_in_window(history, now - timedelta(days=history_window_days))
    skipped = []
    for position, card in enumerate(candidates, start=1):
        if card.method_id in session_refused_ids:
            skipped.append(Skipped(card.method_id, position, SKIP_REFUSED_IN_SESSION))
            continue
        issues = recent.get(card.method_id, [])
        if any(issue.sha256 == card.sha256 for issue in issues):
            skipped.append(Skipped(card.method_id, position, SKIP_SHOWN_RECENTLY))
            continue
        verdict = judge(card, case)
        _check_verdict(verdict, card)
        source = Source(card.method_id, card.release_id, card.sha256, position)
        if verdict.status == NOT_APPLIES:
            skipped.append(Skipped(card.method_id, position, SKIP_NOT_APPLICABLE, verdict))
            continue
        if verdict.status == UNDETERMINED:
            return Question(card, source, verdict.card_field, verdict.quote, tuple(skipped))
        change = None
        if issues:
            change = CardChange(issues[0].sha256, card.sha256, issues[0].issued_at)
        return Selected(card, source, verdict, tuple(skipped), change)
    return Miss(release_id=release_id, reason=MISS_NONE_APPLICABLE, skipped=tuple(skipped))

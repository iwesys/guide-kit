"""
Model judge of applicability for library_selection.select (WP-521 F12/F14, gate B).

The judge sees one card and the person's case and answers with one JSON verdict. It never sees
the other candidates or the history: order and exclusion stay in library_selection. The reply is
parsed strictly; anything that is not a valid verdict quoting the card verbatim raises
JudgeReplyError, and the caller decides whether to retry or to stop. A model answer is never
turned into "applies" by default.

`complete` is any function prompt -> reply text (an llm_backends call, a CLI wrapper, a stub).
Optional inputs are recognised by the English prefix "Optional": the library publishes cards in
English only (release fc08ad33). A second card language needs a structural mark on the card.

v2 (gate B, case S1 of 05.12): "applies" must quote the use_when item that holds and give
case_evidence, pairs of (part of that item, fragment of the case), both verbatim. The parser checks
that each part is in the quoted item and each fragment is in the request or in one fact, with at
least two words, ignoring only case and whitespace. This makes the reason for an issue visible at review; it is not a guard.
It does not check that the fragments support the parts, nor that every required part of the item
is covered (open point from the peer session 2026-12-06-04). The guard against a false issue is
rule 2 of the prompt, the zero-tolerance threshold of gate B and the pilot's decision.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping

from library_selection import (
    APPLIES,
    CARD_FIELDS,
    FIELD_USE_WHEN,
    NOT_APPLIES,
    UNDETERMINED,
    Card,
    Verdict,
)

PROMPT_VERSION = "library-judge-v2"

_RULES = """You decide whether ONE method card applies to ONE person's case.
Use only the card fields and the case below. Do not assume facts the case does not state.

Check in this order and stop at the first rule that decides:
1. If an item of do_not_use_when clearly holds for the case -> status "not_applies",
   card_field "do_not_use_when", quote that item.
2. If no item of use_when holds for the case -> status "not_applies", card_field "use_when",
   quote the use_when item closest to the case.
   An item holds only if every condition in it is stated in the case or follows directly from
   its words. Do not replace the state the item names with a nearby one. For example, not knowing
   the cause of a problem the person has named is not the same as being unable to name what is
   wrong; an agent about to start work is not the same as a session that has already ended badly.
   Treat an item as holding only when the match is unambiguous; if you are in any doubt, the item
   does not hold.
3. For every input that does not start with "Optional": if the case says it is missing and
   cannot be rebuilt -> "not_applies" with card_field "inputs"; if the case does not say whether
   it is available -> status "undetermined", card_field "inputs", quote that input. A condition of
   do_not_use_when that the case leaves open is also "undetermined" with that item.
4. Otherwise -> status "applies", card_field "use_when", quote the use_when item that holds, and
   give case_evidence: for each condition of that item, a pair of the condition (a verbatim part of
   the quoted item) and the words of the case that state it (a verbatim fragment of the case).

Quote items and fragments verbatim, character for character.
Reply with one JSON object and nothing else:
{"status": "applies|not_applies|undetermined", "card_field": "use_when|do_not_use_when|inputs",
 "quote": "<verbatim item>", "note": "<one short sentence why>",
 "case_evidence": [{"condition": "<verbatim part of the quoted item>",
                    "case": "<verbatim fragment of the case>"}]}
case_evidence is required for "applies" and omitted otherwise."""


class JudgeReplyError(ValueError):
    """The model reply is not a valid verdict for this card."""


MIN_EVIDENCE_WORDS = 2


def _case_view(case: Mapping[str, Any]) -> dict:
    """Only the fields the judge may cite; anything else in the case is not shown."""
    facts = case.get("facts") or []
    if not isinstance(facts, (list, tuple)) or not all(isinstance(f, str) for f in facts):
        raise ValueError(f"case facts must be a list of strings, got {facts!r}")
    return {"request": str(case.get("request") or ""), "facts": list(facts)}


def build_prompt(card: Card, case: Mapping[str, Any]) -> str:
    card_view = {
        "method_id": card.method_id,
        "use_when": list(card.use_when),
        "do_not_use_when": list(card.do_not_use_when),
        "inputs": list(card.inputs),
    }
    return (
        f"{_RULES}\n\nCARD:\n{json.dumps(card_view, ensure_ascii=False, indent=1)}\n\n"
        f"CASE:\n{json.dumps(_case_view(case), ensure_ascii=False, indent=1)}\n"
    )


def _extract_json(text: str) -> dict:
    """The single JSON object with a "status" key anywhere in the reply; prose and other braces are ignored."""
    decoder = json.JSONDecoder()
    found = []
    for start, char in enumerate(text):
        if char != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "status" in obj:
            found.append(obj)
    if len(found) != 1:
        raise JudgeReplyError(f"expected one verdict object, found {len(found)}: {text[:200]!r}")
    return found[0]


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _case_segments(case: Mapping[str, Any]) -> list:
    """The request and each fact separately: a fragment must come from one of them, not span two."""
    view = _case_view(case)
    return [_normalise(segment) for segment in (view["request"], *view["facts"])]


def _is_part(fragment: Any, texts: list) -> bool:
    if not isinstance(fragment, str):
        return False
    norm = _normalise(fragment)
    return len(norm.split()) >= MIN_EVIDENCE_WORDS and any(norm in text for text in texts)


def _parse_evidence(data: dict, quote: str, case: Mapping[str, Any], method_id: str) -> tuple:
    pairs = data.get("case_evidence")
    if not isinstance(pairs, list) or not pairs:
        raise JudgeReplyError(f"applies for {method_id} has no case_evidence")
    item, segments = [_normalise(quote)], _case_segments(case)
    evidence = []
    for pair in pairs:
        if not isinstance(pair, dict):
            raise JudgeReplyError(f"applies for {method_id}: case_evidence entry is not an object: {pair!r}")
        condition, fragment = pair.get("condition"), pair.get("case")
        if not _is_part(condition, item):
            raise JudgeReplyError(f"applies for {method_id}: condition {condition!r} is not part of the quoted item")
        if not _is_part(fragment, segments):
            raise JudgeReplyError(f"applies for {method_id}: fragment {fragment!r} is not in the case")
        evidence.append((condition, fragment))
    return tuple(evidence)


def parse_reply(text: str, card: Card, case: Mapping[str, Any]) -> Verdict:
    data = _extract_json(text)
    status = data.get("status")
    note = str(data.get("note") or "")
    if status == APPLIES:
        quote = data.get("quote")
        if data.get("card_field") != FIELD_USE_WHEN or quote not in card.items(FIELD_USE_WHEN):
            raise JudgeReplyError(f"applies for {card.method_id} does not quote a use_when item verbatim")
        evidence = _parse_evidence(data, quote, case, card.method_id)
        return Verdict(APPLIES, FIELD_USE_WHEN, quote, note, evidence)
    if status not in (NOT_APPLIES, UNDETERMINED):
        raise JudgeReplyError(f"unknown status {status!r} for {card.method_id}")
    card_field, quote = data.get("card_field"), data.get("quote")
    if card_field not in CARD_FIELDS or quote not in card.items(card_field):
        raise JudgeReplyError(f"{status} for {card.method_id} does not quote a {card_field!r} item verbatim")
    return Verdict(status, card_field, quote, note)


def make_judge(complete: Callable[[str], str]) -> Callable[[Card, Mapping[str, Any]], Verdict]:
    def judge(card: Card, case: Mapping[str, Any]) -> Verdict:
        return parse_reply(complete(build_prompt(card, case)), card, case)

    return judge

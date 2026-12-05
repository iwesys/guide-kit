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
"""

from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from library_selection import APPLIES, CARD_FIELDS, NOT_APPLIES, UNDETERMINED, Card, Verdict

PROMPT_VERSION = "library-judge-v1"

_RULES = """You decide whether ONE method card applies to ONE person's case.
Use only the card fields and the case below. Do not assume facts the case does not state.

Check in this order and stop at the first rule that decides:
1. If an item of do_not_use_when clearly holds for the case -> status "not_applies",
   card_field "do_not_use_when", quote that item.
2. If no item of use_when holds for the case -> status "not_applies", card_field "use_when",
   quote the use_when item closest to the case.
3. For every input that does not start with "Optional": if the case says it is missing and
   cannot be rebuilt -> "not_applies" with card_field "inputs"; if the case does not say whether
   it is available -> status "undetermined", card_field "inputs", quote that input. A condition of
   do_not_use_when that the case leaves open is also "undetermined" with that item.
4. Otherwise -> status "applies", card_field null, quote null.

Quote items verbatim, character for character, from the card.
Reply with one JSON object and nothing else:
{"status": "applies|not_applies|undetermined", "card_field": "use_when|do_not_use_when|inputs|null",
 "quote": "<verbatim item or null>", "note": "<one short sentence why>"}"""


class JudgeReplyError(ValueError):
    """The model reply is not a valid verdict for this card."""


def build_prompt(card: Card, case: Mapping[str, Any]) -> str:
    card_view = {
        "method_id": card.method_id,
        "use_when": list(card.use_when),
        "do_not_use_when": list(card.do_not_use_when),
        "inputs": list(card.inputs),
    }
    return (
        f"{_RULES}\n\nCARD:\n{json.dumps(card_view, ensure_ascii=False, indent=1)}\n\n"
        f"CASE:\n{json.dumps(dict(case), ensure_ascii=False, indent=1)}\n"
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


def parse_reply(text: str, card: Card) -> Verdict:
    data = _extract_json(text)
    status = data.get("status")
    note = str(data.get("note") or "")
    if status == APPLIES:
        return Verdict(APPLIES, note=note)
    if status not in (NOT_APPLIES, UNDETERMINED):
        raise JudgeReplyError(f"unknown status {status!r} for {card.method_id}")
    card_field, quote = data.get("card_field"), data.get("quote")
    if card_field not in CARD_FIELDS or quote not in card.items(card_field):
        raise JudgeReplyError(f"{status} for {card.method_id} does not quote a {card_field!r} item verbatim")
    return Verdict(status, card_field, quote, note)


def make_judge(complete: Callable[[str], str]) -> Callable[[Card, Mapping[str, Any]], Verdict]:
    def judge(card: Card, case: Mapping[str, Any]) -> Verdict:
        return parse_reply(complete(build_prompt(card, case)), card)

    return judge

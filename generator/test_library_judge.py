"""Tests for library_judge.py: prompt content and strict parsing of the model reply (no network)."""

import json

import pytest

from library_judge import PROMPT_VERSION, JudgeReplyError, build_prompt, make_judge, parse_reply
from library_selection import APPLIES, FIELD_INPUTS, NOT_APPLIES, UNDETERMINED, Card

CARD = Card(
    method_id="iwe:DP.METHOD.263",
    release_id="fc08ad33",
    sha256="1453ad23",
    use_when=("A work session with an AI agent has ended badly.",),
    do_not_use_when=("The work is still in progress.",),
    inputs=("A record of a finished work session.", "Optional: the executor's error profile."),
)
CASE = {"request": "The last session ended with errors.", "facts": []}


def test_prompt_carries_the_card_fields_and_the_case_but_no_other_candidates():
    prompt = build_prompt(CARD, CASE)
    assert "A record of a finished work session." in prompt
    assert "The last session ended with errors." in prompt
    assert "release_id" not in prompt and "sha256" not in prompt
    assert PROMPT_VERSION == "library-judge-v1"


def test_applies_reply_with_surrounding_text_is_parsed():
    verdict = parse_reply('Here: {"status": "applies", "card_field": null, "quote": null, "note": "ok"}', CARD)
    assert (verdict.status, verdict.card_field, verdict.quote, verdict.note) == (APPLIES, None, None, "ok")


def test_undetermined_reply_keeps_the_verbatim_input():
    reply = json.dumps({"status": "undetermined", "card_field": "inputs", "quote": CARD.inputs[0], "note": "n"})
    verdict = parse_reply(reply, CARD)
    assert (verdict.status, verdict.card_field, verdict.quote) == (UNDETERMINED, FIELD_INPUTS, CARD.inputs[0])


@pytest.mark.parametrize(
    "reply",
    [
        "no json at all",
        '{"status": "maybe"}',
        '{"status": "not_applies", "card_field": "use_when", "quote": "A session went badly."}',
        '{"status": "not_applies", "card_field": "summary", "quote": "A record of a finished work session."}',
        '{"status": "applies"',
    ],
)
def test_invalid_reply_is_an_error_not_a_default(reply):
    with pytest.raises(JudgeReplyError):
        parse_reply(reply, CARD)


def test_braces_in_prose_around_the_verdict_do_not_break_parsing():
    reply = 'For the case {x} I answer: {"status": "applies", "card_field": null, "quote": null, "note": "a {b}"} done.'
    assert parse_reply(reply, CARD).status == APPLIES


def test_two_verdict_objects_are_an_error():
    one = '{"status": "applies", "card_field": null, "quote": null}'
    with pytest.raises(JudgeReplyError, match="found 2"):
        parse_reply(one + " or " + one, CARD)


def test_not_applies_by_a_required_input_is_parsed():
    reply = json.dumps({"status": "not_applies", "card_field": "inputs", "quote": CARD.inputs[0]})
    verdict = parse_reply(reply, CARD)
    assert (verdict.status, verdict.card_field, verdict.quote) == (NOT_APPLIES, FIELD_INPUTS, CARD.inputs[0])


def test_make_judge_sends_the_built_prompt():
    seen = []

    def complete(prompt):
        seen.append(prompt)
        return json.dumps({"status": "not_applies", "card_field": "do_not_use_when", "quote": CARD.do_not_use_when[0]})

    verdict = make_judge(complete)(CARD, CASE)
    assert verdict.status == NOT_APPLIES
    assert seen == [build_prompt(CARD, CASE)]

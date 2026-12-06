"""Tests for library_judge.py: prompt content and strict parsing of the model reply (no network)."""

import json

import pytest

from library_judge import PROMPT_VERSION, JudgeReplyError, build_prompt, make_judge, parse_reply
from library_selection import APPLIES, FIELD_INPUTS, FIELD_USE_WHEN, NOT_APPLIES, UNDETERMINED, Card

CARD = Card(
    method_id="iwe:DP.METHOD.263",
    release_id="fc08ad33",
    sha256="1453ad23",
    use_when=("A work session with an AI agent has ended badly.",),
    do_not_use_when=("The work is still in progress.",),
    inputs=("A record of a finished work session.", "Optional: the executor's error profile."),
)
CASE = {"request": "The last session  ended with errors.", "facts": ["The person keeps the transcript."]}
ITEM = CARD.use_when[0]


def applies(evidence=None, **overrides):
    reply = {
        "status": "applies",
        "card_field": "use_when",
        "quote": ITEM,
        "note": "ok",
        "case_evidence": evidence
        if evidence is not None
        else [{"condition": "has ended badly", "case": "The last session ended with errors."}],
    }
    reply.update(overrides)
    return json.dumps(reply)


def test_prompt_carries_the_card_fields_and_the_case_but_no_other_candidates():
    prompt = build_prompt(CARD, CASE)
    assert "A record of a finished work session." in prompt
    assert CASE["request"] in prompt
    assert "release_id" not in prompt and "sha256" not in prompt
    assert PROMPT_VERSION == "library-judge-v2"


def test_prompt_tells_a_named_problem_from_an_unnamed_one():
    prompt = " ".join(build_prompt(CARD, CASE).split())
    assert "not knowing the cause of a problem the person has named" in prompt
    assert "if you are in any doubt, the item does not hold" in prompt


def test_prompt_shows_only_the_citable_case_fields():
    prompt = build_prompt(CARD, {**CASE, "person_id": "p-1"})
    assert "p-1" not in prompt and "The person keeps the transcript." in prompt


def test_facts_that_are_not_a_list_are_refused():
    with pytest.raises(ValueError, match="list of strings"):
        build_prompt(CARD, {"request": "r", "facts": "one fact"})


def test_applies_reply_with_surrounding_text_is_parsed_with_its_evidence():
    verdict = parse_reply("Here: " + applies(), CARD, CASE)
    assert (verdict.status, verdict.card_field, verdict.quote, verdict.note) == (APPLIES, FIELD_USE_WHEN, ITEM, "ok")
    # Whitespace and case differ from the case text: only they are normalised.
    assert verdict.evidence == (("has ended badly", "The last session ended with errors."),)


def test_evidence_may_come_from_the_facts():
    evidence = [{"condition": "A work session", "case": "keeps the TRANSCRIPT"}]
    assert parse_reply(applies(evidence), CARD, CASE).evidence == (("A work session", "keeps the TRANSCRIPT"),)


@pytest.mark.parametrize(
    "reply, message",
    [
        ('{"status": "applies", "card_field": null, "quote": null, "note": "v1 shape"}', "use_when item"),
        (applies(card_field="inputs", quote=CARD.inputs[0]), "use_when item"),
        (applies(quote="A work session went badly."), "use_when item"),
        (applies([]), "no case_evidence"),
        (applies(case_evidence=None), "no case_evidence"),
        (applies(["has ended badly"]), "not an object"),
        (applies([{"condition": "session was a failure", "case": "ended with errors"}]), "not part of the quoted"),
        (applies([{"condition": "has ended badly", "case": "the person cannot name what is wrong"}]), "not in the case"),
        (applies([{"condition": "  ", "case": "ended with errors"}]), "not part of the quoted"),
        (applies([{"condition": "has ended badly", "case": ""}]), "not in the case"),
        (applies([{"condition": None, "case": "ended with errors"}]), "not part of the quoted"),
        (applies([{"condition": "has ended badly", "case": 7}]), "not in the case"),
        (applies("has ended badly"), "no case_evidence"),
        (applies(card_field="do_not_use_when"), "use_when item"),
        # One-word strings are a substring of almost anything.
        (applies([{"condition": "a", "case": "ended with errors"}]), "not part of the quoted"),
        (applies([{"condition": "has ended badly", "case": "the"}]), "not in the case"),
        # The end of the request and the start of a fact are two pieces of the case, not one.
        (applies([{"condition": "has ended badly", "case": "errors. The person keeps"}]), "not in the case"),
    ],
)
def test_applies_without_verbatim_use_when_and_case_evidence_is_rejected(reply, message):
    with pytest.raises(JudgeReplyError, match=message):
        parse_reply(reply, CARD, CASE)


def test_undetermined_reply_keeps_the_verbatim_input():
    reply = json.dumps({"status": "undetermined", "card_field": "inputs", "quote": CARD.inputs[0], "note": "n"})
    verdict = parse_reply(reply, CARD, CASE)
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
        parse_reply(reply, CARD, CASE)


def test_braces_in_prose_around_the_verdict_do_not_break_parsing():
    reply = "For the case {x} I answer: " + applies(note="a {b}") + " done."
    assert parse_reply(reply, CARD, CASE).status == APPLIES


def test_two_verdict_objects_are_an_error():
    with pytest.raises(JudgeReplyError, match="found 2"):
        parse_reply(applies() + " or " + applies(), CARD, CASE)


def test_not_applies_by_a_required_input_is_parsed():
    reply = json.dumps({"status": "not_applies", "card_field": "inputs", "quote": CARD.inputs[0]})
    verdict = parse_reply(reply, CARD, CASE)
    assert (verdict.status, verdict.card_field, verdict.quote) == (NOT_APPLIES, FIELD_INPUTS, CARD.inputs[0])


def test_make_judge_sends_the_built_prompt():
    seen = []

    def complete(prompt):
        seen.append(prompt)
        return json.dumps({"status": "not_applies", "card_field": "do_not_use_when", "quote": CARD.do_not_use_when[0]})

    verdict = make_judge(complete)(CARD, CASE)
    assert verdict.status == NOT_APPLIES
    assert seen == [build_prompt(CARD, CASE)]

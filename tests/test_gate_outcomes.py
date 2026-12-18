"""The texts a closed approval card hands back to the model."""

import json

from chief.gate_outcomes import (
    card_still_pending,
    pending_approved,
    pending_denied,
    pending_expired,
    pending_withdrawn,
    scope_changed,
)
from chief.gate_text import ANNOUNCE_ARG_LIMIT, announce_text, call_text
from chief.provider.base import ToolCall

CALL = ToolCall("1", "gray", {"text": "hi"})


def test_call_text_names_the_call_and_cuts_long_arguments() -> None:
    assert call_text(CALL) == 'gray {"text": "hi"}'
    arguments = json.dumps({"command": "x" * 500})
    long = call_text(ToolCall("1", "shell", {"command": "x" * 500}))
    assert long == f"shell {arguments[:ANNOUNCE_ARG_LIMIT]}…"


def test_announce_text_is_unchanged() -> None:
    assert announce_text(CALL) == '⚙ gray {"text": "hi"}'
    assert announce_text(CALL, denied=True) == (
        '⚙ gray {"text": "hi"} — denied by the gate'
    )


def test_approved_carries_the_result() -> None:
    outcome = pending_approved(1, CALL, "ran:hi")
    assert outcome.verdict == "approved"
    assert outcome.text == 'approved #1: gray {"text": "hi"} returned:\nran:hi'


def test_denied_keeps_the_reason_and_the_no_wording() -> None:
    outcome = pending_denied(2, CALL, "not on a friday")
    assert outcome.verdict == "denied"
    assert outcome.text.startswith('denied #2: gray {"text": "hi"} was denied by')
    assert "denied by the owner: not on a friday\nIt did not run." in outcome.text
    assert "Treat this as a no. Do not retry it on your own" in outcome.text
    assert "denied by the owner. It did not run." in pending_denied(2, CALL, "").text


def test_expired_and_withdrawn_say_the_call_did_not_run() -> None:
    assert pending_expired(3, CALL).text == (
        'expired #3: gray {"text": "hi"} did not run: the owner did not answer '
        "within 48h."
    )
    assert pending_withdrawn(4, CALL).verdict == "withdrawn"
    assert pending_withdrawn(4, CALL).text == (
        'withdrawn #4: gray {"text": "hi"} did not run: you withdrew it.'
    )


def test_scope_changed_says_the_call_did_not_run() -> None:
    outcome = scope_changed(1, ToolCall("1", "p", {}), "waiting (#2)")
    assert outcome.verdict == "scope changed"
    assert outcome.text == (
        "scope changed #1: p {} did not run: what it applies to changed since "
        "that card. waiting (#2)"
    )


def test_still_pending_says_the_call_has_not_run() -> None:
    assert card_still_pending(5) == (
        "pending #5: the owner has not answered yet; the call has not run."
    )

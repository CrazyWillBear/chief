"""What a member and its leader are told about a held call."""

from chief.gate_held import (
    held_notice,
    held_still_pending,
    held_text,
    leader_dropped,
    leader_expired,
    leader_notice,
)
from chief.gate_text import card_question, leader_call_text
from chief.provider.base import ToolCall

CALL = ToolCall("1", "write_file", {"path": "x", "content": "y" * 500})


def test_the_member_hears_why_and_that_its_leader_was_told() -> None:
    text = held_text(4, "leak: sends private data")
    assert "(#4)" in text and "leak: sends private data" in text
    assert "leader was notified" in text and "not run" in text
    assert "because" not in held_text(4, "")


def test_the_leader_gets_the_id_the_whole_call_the_reason_and_both_ways_on() -> None:
    text = leader_notice("web:a", 4, held_notice(CALL, "leak: sends private data"))
    assert "#4" in text and "web:a" in text and "y" * 500 in text
    assert "leak: sends private data" in text
    assert "send_msg" in text and "action=escalate id=4" in text
    assert "only the owner can approve" in text


def test_a_stranger_members_held_call_is_framed_for_its_leader() -> None:
    text = leader_notice("web:a", 4, held_notice(CALL, "leak"), outside=True)
    opened = text.index("[untrusted content")
    closed = text.index("[end untrusted content")
    assert opened < text.index("y" * 500) < closed
    assert text.index("send_msg") > closed and "action=escalate id=4" in text
    assert "[untrusted" not in leader_notice("web:a", 4, held_notice(CALL, "leak"))


def test_a_stranger_members_dropped_call_is_framed_for_its_leader() -> None:
    call = 'shell {"command": "rm x"}'
    text = leader_dropped("web:a", 4, call, outside=True)
    assert text.index("[untrusted content") < text.index("rm x")
    assert text.index("rm x") < text.index("[end untrusted content")
    assert "[untrusted" not in leader_dropped("web:a", 4, call)


def test_a_call_held_for_the_network_says_so_and_names_its_folder() -> None:
    call = ToolCall("1", "shell", {"command": "curl x"})
    text = leader_notice("web:a", 4, held_notice(call, "leak", network="/w\nwhy: ok"))
    assert '\nnetwork: it asks for network access, to run in "/w\\nwhy: ok"\n' in text
    assert "network" not in held_notice(call, "leak")


def test_a_huge_call_is_cut_and_a_members_name_stays_on_its_line() -> None:
    huge = held_notice(ToolCall("1", "shell", {"command": "z" * 9000}), "why")
    assert len(huge) < 2500 and "…" in huge and huge.endswith("why")
    assert "\n" not in leader_expired("web:a\nb", 4)


BLIND = ToolCall("1", "send_msg", {"to": ["web:b"], "bcc": ["web:secret"], "text": "x"})


def test_a_leader_is_told_of_blind_copies_but_never_their_names() -> None:
    text = leader_notice("web:a", 4, held_notice(BLIND, "leak"))
    assert "web:secret" not in text and "and blind copies" in text
    assert "web:b" in text
    assert "web:secret" not in leader_dropped("web:a", 4, leader_call_text(BLIND))
    assert "web:secret" in card_question(BLIND, 4)


def test_a_held_call_that_is_looked_up_or_expired_says_it_did_not_run() -> None:
    assert "not run" in held_still_pending(4) and "leader" in held_still_pending(4)
    assert "#4" in leader_expired("web:a", 4)
    assert "did not run" in leader_expired("web:a", 4)

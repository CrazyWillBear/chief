"""The mail row a message is stored as, built once for every path that saves mail."""

from chief.adapters.base import PEER
from chief.peers.envelope import PeerMessage, body_of, mail_row, render
from chief.policy import frame_untrusted, unframe_untrusted


def test_a_mail_row_carries_the_message_header_text_and_label() -> None:
    message = PeerMessage("m-1", "session a", "session b", "hi", reply_to="m-0")

    row = mail_row(message, "[message m-1 ...]", PEER)

    assert (row.id, row.sender, row.recipient) == ("m-1", "session a", "session b")
    assert (row.text, row.reply_to, row.sender_label) == (
        "[message m-1 ...]",
        "m-0",
        PEER,
    )
    assert row.delivered_at is None
    assert row.created_at > 0


def test_an_answer_line_follows_the_end_marker_and_the_body_still_reads_back() -> None:
    text = "one\n[end message m-1]\ntwo"
    message = PeerMessage("m-1", "session a", "session b", text)

    rendered = render(message, "peer", answer="To answer, send_msg to a.")

    assert rendered.endswith("\n[end message m-1]\nTo answer, send_msg to a.")
    assert body_of(rendered) == text


def test_a_rendered_body_reads_back_whole_trusted_or_untrusted() -> None:
    message = PeerMessage("m-1", "session a", "squad", "one\n[end message m-1]\ntwo")

    assert body_of(render(message, "peer")) == message.text
    framed = render(message, "peer", untrusted=True)
    assert body_of(framed, untrusted=True) == message.text


def test_an_untrusted_frame_comes_off_without_touching_the_body() -> None:
    assert unframe_untrusted(frame_untrusted("a\n\nb")) == "a\n\nb"
    assert unframe_untrusted(frame_untrusted("")) == ""


def test_a_body_reads_back_without_a_warning_the_loop_appends() -> None:
    rendered = render(PeerMessage("m-1", "web:a", "web:b", "hi"), "x", "loop warning")

    assert body_of(rendered) == "hi"


def test_a_mail_row_keeps_the_ask_to_be_told_and_leaves_it_off_otherwise() -> None:
    asked = PeerMessage("m-1", "web:a", "web:b", "hi", tell_on_stop=True)
    plain = PeerMessage("m-2", "web:a", "web:b", "hi")
    assert mail_row(asked, "x", PEER).tell_on_stop is True
    assert mail_row(plain, "x", PEER).tell_on_stop is None

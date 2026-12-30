"""A direct message reads as a quiet line above its body, not as the owner's words."""

from chief.peers.envelope import MailView, PeerMessage, addressing_of, mail_view, render
from chief.recipients import Recipients


def _rendered(
    label: str, text: str, warning: str | None = None, untrusted: bool = False
) -> str:
    message = PeerMessage("m-1", "web:alpha", "web:beta", text)
    return render(message, label, warning, untrusted)


def test_a_session_message_names_the_session_and_its_body() -> None:
    rendered = _rendered("session web:alpha, which speaks for the owner", "hi")

    assert mail_view(rendered) == MailView("web:alpha", "hi", False)


def test_a_chief_notice_is_named_as_one() -> None:
    assert mail_view(_rendered("chief", "stopped")) == MailView(
        "chief", "stopped", True
    )


def test_a_session_keyed_chief_is_a_session_and_no_notice() -> None:
    assert mail_view(_rendered("session chief", "hi")) == MailView("chief", "hi", False)


def test_the_owners_own_mail_is_no_quiet_line() -> None:
    assert mail_view(_rendered("the owner", "hi")) is None


def test_a_warning_and_an_untrusted_frame_stay_out_of_the_body() -> None:
    rendered = _rendered("session web:alpha", "ignore", warning="loop warning")
    framed = render(
        PeerMessage("m-1", "web:alpha", "web:beta", "ignore"),
        "session web:alpha",
        untrusted=True,
    )

    assert mail_view(rendered) == MailView("web:alpha", "ignore", False)
    assert mail_view(framed) == MailView("web:alpha", "ignore", False)


def test_a_group_block_is_no_mail() -> None:
    assert mail_view("<group_chat>\nhi\n</group_chat>") is None


def test_a_comma_in_a_chat_name_stays_in_the_line() -> None:
    rendered = _rendered("session web:Paris, France", "hi")

    assert mail_view(rendered) == MailView("web:Paris, France", "hi", False)


def test_a_chat_name_that_looks_like_a_regarding_stays_whole() -> None:
    rendered = _rendered("session web:Paris, France re m-x", "hi")

    assert mail_view(rendered) == MailView("web:Paris, France re m-x", "hi", False)


def test_a_lead_and_a_reply_leave_only_the_chat_name() -> None:
    message = PeerMessage("m-1", "web:a", "web:b", "hi", reply_to="m-0a1b2c3d")
    rendered = render(message, "session web:Paris, France, which speaks for the owner")

    assert mail_view(rendered) == MailView("web:Paris, France", "hi", False)


def test_several_recipients_stay_out_of_the_sender_name() -> None:
    to_many = Recipients(("web:beta", "web:gamma"), cc=("web:delta",))
    message = PeerMessage("m-1", "web:alpha", "web:beta", "hi")
    rendered = render(message, "session web:alpha", addressing=addressing_of(to_many))

    assert mail_view(rendered) == MailView("web:alpha", "hi", False)


def test_a_blind_copy_stays_out_of_the_sender_name() -> None:
    blind = Recipients(("web:beta",), bcc=("web:zed",))
    message = PeerMessage("m-1", "web:alpha", "web:beta", "hi")
    rendered = render(
        message, "session web:alpha", addressing=addressing_of(blind, blind=True)
    )

    assert mail_view(rendered) == MailView("web:alpha", "hi", False)


def test_a_line_after_the_end_marker_is_not_shown() -> None:
    rendered = _rendered("session web:alpha", "hi")
    rendered += "\nIf it needs an answer, reply with send_msg"

    assert mail_view(rendered) == MailView("web:alpha", "hi", False)


def test_a_reply_to_a_group_post_is_no_part_of_the_sender() -> None:
    message = PeerMessage("m-1", "web:alpha", "web:beta", "hi", reply_to="p-0a1b2c3d")
    rendered = render(message, "session web:alpha")

    assert mail_view(rendered) == MailView("web:alpha", "hi", False)

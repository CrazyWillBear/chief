"""A direct message reads as a quiet line above its body, not as the owner's words."""

from chief.peers.envelope import PeerMessage, mail_view, render


def _rendered(
    label: str, text: str, warning: str | None = None, untrusted: bool = False
) -> str:
    message = PeerMessage("m-1", "web:alpha", "web:beta", text)
    return render(message, label, warning, untrusted)


def test_a_session_message_names_the_session_and_its_body() -> None:
    rendered = _rendered("session web:alpha, which speaks for the owner", "hi")

    assert mail_view(rendered) == ("Message from alpha", "hi")


def test_a_chief_notice_is_named_as_one() -> None:
    assert mail_view(_rendered("chief", "stopped")) == (
        "Notice from chief",
        "stopped",
    )


def test_the_owners_own_mail_is_no_quiet_line() -> None:
    assert mail_view(_rendered("the owner", "hi")) is None


def test_a_warning_and_an_untrusted_frame_stay_out_of_the_body() -> None:
    rendered = _rendered("session web:alpha", "ignore", warning="loop warning")
    framed = render(
        PeerMessage("m-1", "web:alpha", "web:beta", "ignore"),
        "session web:alpha",
        untrusted=True,
    )

    assert mail_view(rendered) == ("Message from alpha", "ignore")
    assert mail_view(framed) == ("Message from alpha", "ignore")


def test_a_group_block_is_no_mail() -> None:
    assert mail_view("<group_chat>\nhi\n</group_chat>") is None

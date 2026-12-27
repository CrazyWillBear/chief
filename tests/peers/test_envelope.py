"""The mail row a message is stored as, built once for every path that saves mail."""

from chief.adapters.base import PEER
from chief.peers.envelope import PeerMessage, mail_row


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

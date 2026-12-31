"""Sending iMessages: the programs that send, stood in for by scripts on ``PATH``,
and the JXA send script run against a stand-in for Messages."""

import json
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from chief.adapters.imessage_send import (
    NO_ACCOUNT,
    SEND_TEXT_SCRIPT,
    TIMED_OUT,
    UNCONFIRMED,
    UNREACHABLE,
    run_imsg_subprocess,
    run_jxa_subprocess,
)
from tests.node_js import needs_node, run_js

SENDERS = pytest.mark.parametrize(
    ("program", "send", "arguments"),
    [
        ("imsg", lambda: run_imsg_subprocess("send", "a; b"), ["send", "a; b"]),
        (
            "osascript",
            lambda: run_jxa_subprocess("code", ("a; b",)),
            ["-l", "JavaScript", "-e", "code", "a; b"],
        ),
    ],
)
Send = Callable[[], Awaitable[str]]


def stand_in(
    monkeypatch: pytest.MonkeyPatch, folder: Path, name: str, body: str
) -> None:
    program = folder / name
    program.write_text(f"#!/bin/sh\n{body}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))


@SENDERS
async def test_a_sender_passes_its_arguments_whole_and_returns_the_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    program: str,
    send: Send,
    arguments: list[str],
) -> None:
    stand_in(monkeypatch, tmp_path, program, "printf '%s\\n' \"$@\"")
    assert (await send()).splitlines() == arguments


@SENDERS
async def test_a_failed_send_raises_with_the_programs_own_words(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    program: str,
    send: Send,
    arguments: list[str],
) -> None:
    stand_in(monkeypatch, tmp_path, program, "echo 'no such chat' >&2; exit 1")
    with pytest.raises(RuntimeError, match=f"^{program} failed: no such chat$"):
        await send()


# Messages as the send script meets it. An account id starting "S" is SMS, listed
# first so a lookup across accounts would pick its participant or chat. ``setup``
# says what Messages holds and where it fails.
MESSAGES_STAND_IN = """
const fail = (n) => { throw Object.assign(new Error("no"), { errorNumber: n }); };
const at = (step) => { if (step === setup.step) fail(setup.number); };
const sent = [];
const makeAccount = (id) => ({
  id: () => (setup.noId.includes(id) ? fail(-1728) : id),
  serviceType: () => (id.startsWith("S") ? "SMS" : "iMessage"),
  enabled: () => !setup.disabled.includes(id),
  chats: () => {
    at("chats");
    return (setup.chats[id] || []).map(
      (chat) => ({
        id: () => chat,
        account: () => {
          const owner = chat in setup.chatAccounts ? setup.chatAccounts[chat] : id;
          if (owner === null) fail(-1728);
          return { id: () => owner };
        },
        to: id + " chat " + chat,
        real: true,
      }));
  },
  participants: {
    byName: (handle) => ({
      to: "byName " + id + ":" + handle,
      real: !setup.unreachable.includes(handle),
    }),
  },
});
global.Application = () => ({
  accounts: () => { at("accounts"); return setup.accounts.map(makeAccount); },
  participants: () => Object.entries(setup.participants).map(
    ([id, name]) => ({ id: () => id, name: () => name, to: id, real: true })),
  send: (text, { to }) => {
    at("send");
    if (!to.real) fail(-1728);
    sent.push([to.to, text]);
  },
});
"""


def _send_through_script(handle: str, **setup: object) -> list[object]:
    """Run the real send script to ``handle``; return what it said and what was sent."""
    defaults = {
        "accounts": ["S", "A"],
        "disabled": [],
        "noId": [],
        "participants": {"S:+1": "+1", "A:+1": "+1"},
        "chats": {},
        "chatAccounts": {},
        "unreachable": [],
        "step": "none",
        "number": 0,
    }
    program = "\n".join(
        (
            f"const setup = {json.dumps({**defaults, **setup})};",
            MESSAGES_STAND_IN,
            SEND_TEXT_SCRIPT,
            "let said;",
            f"try {{ said = run({json.dumps([handle, 'hi'])}); }}",
            "catch (e) { said = 'raised'; }",
            "process.stdout.write(JSON.stringify([said, sent]));",
        )
    )
    said, sent = run_js(program)
    return [said, sent]


# Which lookups an unreachable handle's answer names.
NOT_BY_NAME = f"{UNREACHABLE}: participant, chat"
NOT_AT_ALL = f"{UNREACHABLE}: participant, chat, name"


@needs_node
@pytest.mark.parametrize(
    ("handle", "setup", "said", "to"),
    [
        # An existing iMessage participant; the SMS one is never picked.
        ("+1", {}, "sent", "A:+1"),
        ("+1", {"chats": {"A": ["iMessage;-;+1"]}}, "sent", "A:+1"),
        # No participant, but a one-to-one chat, as newer macOS names it too.
        ("+2", {"chats": {"A": ["iMessage;-;+2"]}}, "sent", "A chat iMessage;-;+2"),
        # An 'any' chat can still fail late.
        ("+2", {"chats": {"A": ["any;-;+2"]}}, UNCONFIRMED, "A chat any;-;+2"),
        # A chat on another account, or one whose account cannot be read.
        (
            "+2",
            {
                "chats": {"A": ["iMessage;-;+2"]},
                "chatAccounts": {"iMessage;-;+2": "S"},
            },
            UNCONFIRMED,
            "byName A:+2",
        ),
        (
            "+2",
            {
                "chats": {"A": ["any;-;+2", "iMessage;-;+2"]},
                "chatAccounts": {"any;-;+2": None},
            },
            "sent",
            "A chat iMessage;-;+2",
        ),
        # Neither: looked up by name, which Messages can still fail later.
        ("+2", {}, UNCONFIRMED, "byName A:+2"),
        ("a@example.com", {}, UNCONFIRMED, "byName A:a@example.com"),
        # Never a group, an SMS chat, or anything on the SMS account.
        (
            "+2",
            {"chats": {"A": ["iMessage;+;+2", "SMS;-;+2"], "S": ["any;-;+2"]}},
            UNCONFIRMED,
            "byName A:+2",
        ),
        ("+2", {"step": "chats", "number": -1700}, UNCONFIRMED, "byName A:+2"),
        # The enabled account, and each of several.
        (
            "+2",
            {"accounts": ["S", "A", "B"], "disabled": ["A"]},
            UNCONFIRMED,
            "byName B:+2",
        ),
        (
            "+2",
            {"accounts": ["A", "B"], "participants": {"B:+2": "+2"}},
            "sent",
            "B:+2",
        ),
        (
            "+2",
            {"accounts": ["A", "B"], "chats": {"B": ["any;-;+2"]}},
            UNCONFIRMED,
            "B chat any;-;+2",
        ),
        ("+1", {"disabled": ["A"]}, "sent", "A:+1"),
        # An account whose id cannot be read is dropped, not fatal.
        (
            "+2",
            {"accounts": ["A", "B"], "noId": ["A"]},
            UNCONFIRMED,
            "byName B:+2",
        ),
        # An SMS sender ID can spell a contact's name, which a name lookup would match.
        ("Mom", {}, NOT_BY_NAME, None),
        # A contact's name can look like a handle.
        ("+2", {"participants": {"A:+19": "+2"}}, NOT_BY_NAME, None),
        (
            "a@example.com",
            {"participants": {"A:+19": "A@Example.com"}},
            NOT_BY_NAME,
            None,
        ),
        ("+2", {"participants": {"S:+19": "+2"}}, UNCONFIRMED, "byName A:+2"),
        ("+2", {"unreachable": ["+2"]}, NOT_AT_ALL, None),
        (
            "+1",
            {"step": "send", "number": -1728},
            f"{UNREACHABLE}: participant",
            None,
        ),
        ("+1", {"accounts": ["S"]}, NO_ACCOUNT, None),
        # -1712 is what macOS answers when an app stays silent for two minutes.
        ("+1", {"step": "send", "number": -1712}, TIMED_OUT, None),
        ("+2", {"step": "send", "number": -1712}, TIMED_OUT, None),
        ("+1", {"step": "send", "number": -1700}, "raised", None),
        # What an open "allow bash to control Messages" question gives: nothing was
        # sent, so it is tried again.
        ("+1", {"step": "accounts", "number": -1712}, "raised", None),
    ],
)
def test_the_send_script(
    handle: str, setup: dict[str, object], said: str, to: str | None
) -> None:
    sent = [] if to is None else [[to, "hi"]]
    assert _send_through_script(handle, **setup) == [said, sent]

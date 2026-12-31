"""Sending iMessages: the programs that send, stood in for by scripts on ``PATH``,
and the JXA send script run against a stand-in for Messages."""

import json
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from chief.adapters.imessage_send import (
    SEND_TEXT_SCRIPT,
    TIMED_OUT,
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


# Messages as the send script meets it. The SMS account is listed first, so a
# lookup across accounts would pick its participant. ``setup`` says where it fails.
MESSAGES_STAND_IN = """
const fail = (n) => { throw Object.assign(new Error("no"), { errorNumber: n }); };
const at = (step) => { if (step === setup.step) fail(setup.number); };
const sent = [];
const makeAccount = (id, service) => ({
  id: () => id,
  serviceType: () => service,
  participants: {
    byName: (handle) => ({
      to: "byName " + id + ":" + handle,
      real: !setup.unreachable.includes(handle),
    }),
  },
});
const existing = ["S:+1", "A:+1"].map((id) => ({ id: () => id, to: id, real: true }));
global.Application = () => ({
  accounts: () => {
    at("accounts");
    return setup.services.map((s) => makeAccount(s === "SMS" ? "S" : "A", s));
  },
  participants: () => existing,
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
        "services": ["SMS", "iMessage"],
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


@needs_node
@pytest.mark.parametrize(
    ("handle", "setup", "said", "sent"),
    [
        # An existing iMessage participant; the SMS one is never picked.
        ("+1", {}, "sent", [["A:+1", "hi"]]),
        # No participant yet: looked up by name on the iMessage account only.
        ("+2", {}, "sent", [["byName A:+2", "hi"]]),
        ("friend@example.com", {}, "sent", [["byName A:friend@example.com", "hi"]]),
        # An SMS sender ID can spell a contact's name, which a name lookup would match.
        ("Mom", {}, UNREACHABLE, []),
        ("+2", {"unreachable": ["+2"]}, UNREACHABLE, []),
        ("+1", {"services": ["SMS"]}, UNREACHABLE, []),
        # -1712 is what macOS answers when an app stays silent for two minutes.
        ("+1", {"step": "send", "number": -1712}, TIMED_OUT, []),
        ("+2", {"step": "send", "number": -1712}, TIMED_OUT, []),
        ("+1", {"step": "send", "number": -1700}, "raised", []),
        # What an open "allow bash to control Messages" question gives: nothing was
        # sent, so it is tried again.
        ("+1", {"step": "accounts", "number": -1712}, "raised", []),
    ],
)
def test_the_send_script(
    handle: str, setup: dict[str, object], said: str, sent: list[list[str]]
) -> None:
    assert _send_through_script(handle, **setup) == [said, sent]

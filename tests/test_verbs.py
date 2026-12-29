"""The shared owner-command verb parser: words in, a reply out."""

import json

import pytest

from chief.adapters.base import OWNER, Message
from chief.socket_client import command_line, read_command_words, refused
from chief.verbs import Parsed, UsageError, Verb, run_verb, split_words

# Spaces, quotes, a newline, an em dash, a leading dash: none may change.
WORDS = ["site name", 'say "hi"', "line one\nline two", "—dash", "--flag-like"]
MESSAGE = '--do "this"  now — please\nthanks'


class Refused(Exception):
    """A refusal a verb raises, as ``SquadError`` is for squads."""


async def _echo(parsed: Parsed, message: Message) -> str:
    return json.dumps(
        {
            "words": parsed.words,
            "values": parsed.values,
            "switches": sorted(parsed.switches),
        }
    )


async def _refuse(parsed: Parsed, message: Message) -> str:
    raise Refused("nope")


VERBS = {
    "list": Verb(_echo, "list", 0, 0),
    "new": Verb(
        _echo,
        "new <name> [--message <text>] [--model <m>] [--effort <e>] [--sessions]",
        1,
        1,
        {"message": True, "model": True, "effort": True, "sessions": False},
    ),
    "delete": Verb(_refuse, "delete <name>", 1, 1),
}


async def run(args: str, sender: str = OWNER) -> str:
    message = Message("web", sender, "web:main", f"/session {args}")
    return await run_verb(
        "session",
        VERBS,
        args,
        message,
        change="change sessions",
        note="quote spaced names",
        refusals=(Refused,),
    )


def _args(words: list[str]) -> str:
    return command_line("session", words).partition(" ")[2]


def test_json_words_arrive_unchanged() -> None:
    assert split_words(_args(WORDS)) == WORDS


def test_typed_words_keep_the_phone_translation() -> None:
    assert split_words("new “bob's site” —model opus") == [
        "new",
        "bob's site",
        "--model",
        "opus",
    ]


def test_a_missing_quote_is_a_usage_error() -> None:
    with pytest.raises(UsageError, match="quote"):
        split_words('new "api')


async def test_a_json_message_arrives_intact() -> None:
    reply = json.loads(await run(_args(["new", "api", "--message", MESSAGE])))
    assert reply["words"] == ["api"]
    assert reply["values"] == {"message": MESSAGE}


async def test_a_value_may_start_with_dashes() -> None:
    reply = json.loads(await run('new api --message "--verbose x"'))
    assert reply["values"] == {"message": "--verbose x"}


async def test_a_value_flag_does_not_take_another_flag() -> None:
    assert await run("new api --model --effort high") == "error: --model needs a value"


async def test_a_flag_that_is_not_this_verbs_is_refused() -> None:
    assert await run("new api --modle x") == (
        "error: unknown flag --modle: the valid ones are --message, --model, "
        "--effort, --sessions"
    )


async def test_a_bad_quote_is_an_error_reply() -> None:
    assert await run('new "api') == "error: a quote is missing its other half"


async def test_a_wrong_count_gets_the_usage_line() -> None:
    assert (await run("new")).startswith("usage: /session new <name>")


async def test_an_unknown_or_missing_verb_lists_the_usage() -> None:
    for args in ("dance", ""):
        reply = await run(args)
        assert reply.startswith("usage: one of\n/session list\n/session new")
        assert reply.endswith("quote spaced names")


async def test_only_the_owner_changes_and_others_may_list() -> None:
    assert await run("delete api", sender="peer") == (
        "error: only the owner can change sessions"
    )
    assert json.loads(await run("list", sender="peer"))["words"] == []


async def test_a_refusal_becomes_an_error_reply() -> None:
    assert await run("delete api") == "error: nope"


def test_only_the_helpers_refuse_what_the_daemon_refuses() -> None:
    assert (
        refused("error: no") and refused("usage: /x") and refused("unknown command /x")
    )
    assert not refused("squad error: led by a") and not refused("no squads")


def test_command_words_are_read_only_when_they_are_a_string_list() -> None:
    assert read_command_words('["a", "b"]') == ["a", "b"]
    assert read_command_words('["a", 1]') is None
    assert read_command_words("a") is None
    assert read_command_words("[oops") is None

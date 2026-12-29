"""The owner's command verbs, read the same for ``/squad``, ``/session`` and more.

A command's text is a verb, then its words and ``--flags``. Words the terminal
sent as JSON (:func:`chief.socket_client.command_line`) arrive exactly as given;
typed words get a phone keyboard's quote and dash fixes. Imports only
``adapters.base`` and ``socket_client``, so a command package may use it freely.
"""

import re
import shlex
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from chief.adapters.base import OWNER, Message
from chief.socket_client import read_command_words

# What a phone's keyboard makes of a typed ``"`` and ``--``.
_CURLY_QUOTES = str.maketrans("“”„", '"""')
_LONG_DASHES = ("—", "–")
_NAME_THEN_TEXT = re.compile(r'\s*(?:["“”„]([^"“”„]+)["“”„]|(\S+))\s+(\S.*)', re.DOTALL)


class UsageError(ValueError):
    """The words or flags don't fit the verb."""


@dataclass(frozen=True)
class Parsed:
    """A verb's words, and its flags with their values."""

    words: list[str]
    values: dict[str, str] = field(default_factory=dict)
    switches: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Verb:
    """One verb: what it runs, how to use it, and the words and flags it takes."""

    run: Callable[[Parsed, Message], Awaitable[str]]
    usage: str
    least: int  # how few words it takes
    most: int  # and how many
    flags: Mapping[str, bool] = field(default_factory=dict)
    prose: bool = False  # a name, then text kept as typed


def _parse_prose(args: str) -> Parsed:
    """Read a name, quoted if it has spaces, then the rest as typed."""
    if (words := read_command_words(args)) is not None:
        rest = " ".join(words[2:])  # the terminal already split an unquoted text
        return Parsed([words[1], rest] if rest.strip() else words[1:2])
    match = _NAME_THEN_TEXT.match("".join(args.split(maxsplit=1)[1:]))
    if match is None:
        return Parsed([])
    quoted, bare, prose = match.groups()
    return Parsed([quoted or bare, prose])


def split_words(args: str) -> list[str]:
    """Split a command's argument text into words.

    JSON from the terminal is read as it was sent. Typed text splits on spaces,
    honouring double quotes only: names hold apostrophes.

    Args:
        args: The argument text after the command name.

    Returns:
        The words.

    Raises:
        UsageError: If a quote is missing its other half.
    """
    if (words := read_command_words(args)) is not None:
        return words
    lexer = shlex.shlex(args.translate(_CURLY_QUOTES), posix=True)
    lexer.whitespace_split = True
    lexer.quotes = '"'
    lexer.escape = ""
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        raise UsageError("a quote is missing its other half") from None
    return [
        "--" + word[1:] if word.startswith(_LONG_DASHES) else word for word in words
    ]


def _is_flag_of(word: str, flags: Mapping[str, bool]) -> bool:
    return word.startswith("--") and word[2:].partition("=")[0] in flags


def _parse_flags(words: list[str], flags: Mapping[str, bool]) -> Parsed:
    """Read a verb's words and flags.

    A value flag takes the next word unless that word is one of this verb's own
    flags, so ``--message "--verbose x"`` carries its dashes.

    Args:
        words: What follows the verb.
        flags: The valid flags, without dashes; True for one that takes a value.

    Returns:
        The words and flags.

    Raises:
        UsageError: On an unknown flag or a missing value.
    """
    parsed = Parsed([])
    words = list(words)
    while words:
        word = words.pop(0)
        if not word.startswith("--"):
            parsed.words.append(word)
            continue
        name, equals, value = word[2:].partition("=")
        if name not in flags:
            valid = ", ".join(f"--{flag}" for flag in flags)
            known = f"the valid ones are {valid}" if valid else "it takes no flags"
            raise UsageError(f"unknown flag --{name}: {known}")
        if not flags[name]:
            if equals:
                raise UsageError(f"--{name} takes no value")
            parsed.switches.add(name)
            continue
        if not equals and words and not _is_flag_of(words[0], flags):
            value = words.pop(0)
        if not value:
            raise UsageError(f"--{name} needs a value")
        parsed.values[name] = value
    return parsed


async def run_verb(
    command: str,
    verbs: Mapping[str, Verb],
    args: str,
    message: Message,
    *,
    change: str,
    note: str = "",
    refusals: tuple[type[Exception], ...] = (),
) -> str:
    """Run ``/<command> <verb> ...`` and reply with its result or the reason it failed.

    Args:
        command: The command's name, without the slash, for the replies.
        verbs: The verbs the command knows, by name.
        args: The argument text after the command name.
        message: The command message.
        change: What a non-owner may not do, for the refusal ("change squads").
        note: Added after the usage list when the verb is unknown or missing.
        refusals: Exceptions a verb raises to refuse; their text is the reply.

    Returns:
        The reply. Every refusal starts with ``error: `` or ``usage: ``, or the
        terminal cannot tell it from an answer.
    """
    # The verb is read first: a prose verb's text must not be split into words.
    sent = read_command_words(args)
    head = args.split(maxsplit=1) if sent is None else sent
    name = head[0] if head else ""
    verb = verbs.get(name)
    if verb is None:
        lines = [f"/{command} {known.usage}" for known in verbs.values()]
        return "\n".join(["usage: one of", *lines, *([note] if note else [])])
    # A schedule's or another session's text can arrive as a command too.
    if message.sender != OWNER and name != "list":
        return f"error: only the owner can {change}"
    caught: tuple[type[Exception], ...] = (UsageError, *refusals)
    try:
        parsed = (
            _parse_prose(args)
            if verb.prose
            else _parse_flags(split_words(args)[1:], verb.flags)
        )
        if not verb.least <= len(parsed.words) <= verb.most:
            return f'usage: /{command} {verb.usage} (put a name with spaces in "")'
        return await verb.run(parsed, message)
    except caught as error:
        return f"error: {error}"

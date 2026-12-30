"""Which shell commands need the network, told two ways.

The sandboxed shell has none. A command known to need it is held for the gate
before it runs; any other command runs offline, and one that fails with a
network error is held afterwards (``shell.network_commands`` and
``shell.network_errors`` add to the lists here).
"""

import os
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: Command prefixes, by leading words, that are never run offline.
CORE_NETWORK_COMMANDS = (
    "curl",
    "wget",
    "ssh",
    "scp",
    "sftp",
    "gh",
    "npm",
    "git clone",
    "git fetch",
    "git pull",
    "git push",
    "git ls-remote",
    "uv add",
    "uv sync",
    "uv lock",
    "uv pip install",
    "pip install",
    "pip3 install",
    # Make another app act (a text, a script, a window): the offline wall
    # refuses Apple events and app launches, so these run only when granted.
    "imsg send",
    "osascript",
    "open",
    "shortcuts run",
    "automator",
)

#: Lower-case output of a command that failed for want of a network, or that
#: the offline wall stopped from making another app act. An Apple event refused
#: by the wall reads as Finder not running (-600); an open as LaunchServices
#: failing (-54). macOS's own Apple event permission refusal (-1743) is not
#: listed: a network grant cannot fix it.
CORE_NETWORK_ERRORS = (
    "could not resolve host",
    "name or service not known",
    "nodename nor servname",
    "network is unreachable",
    "temporary failure in name resolution",
    "no address associated with hostname",
    "unable to resolve host",
    "enotfound",
    "eai_again",
    "application isn’t running. (-600)",
    "_lsopenurlswithcompletionhandler() failed",
)

# Lines are joined with ";" to lex them, so a comment would swallow the rest of
# the command: comments are cut first (a trailing one only when it has no quote,
# which could close a string).
_COMMENT = re.compile(r"(?m)^[ \t]*#.*$|[ \t]#[^'\"\n]*$")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SEPARATORS = frozenset("();&|")
# Shell keywords that can stand between a separator and the program it runs.
_KEYWORDS = frozenset(
    ("!", "{", "if", "then", "elif", "else", "while", "until", "do", "time", "coproc")
)


# Any way of writing an assignment, "+=" and array elements included.
_SETS_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?=")
# Builtins that set variables or rebind names for the parts after them.
_REBINDERS = frozenset(
    (".", "source", "eval", "export", "declare", "typeset", "readonly", "local")
    + ("for", "select", "read", "mapfile", "readarray", "getopts", "let", "set")
    + ("unset", "hash", "enable")
)
# A second word that reads as a subcommand, so a rule can name it.
_SUBCOMMAND = re.compile(r"[a-z][a-z0-9-]*")
# What the lexer groups into one token, and the groups that only redirect.
_PUNCTUATION = frozenset("();<>|&")
_REDIRECTS = frozenset((">&", "<&", "&>", "&>>", ">|"))
# What a cut comment must not hold: it could end a quote or start a program.
_HIDING = _SEPARATORS | frozenset("'\"")


def command_parts(command: str) -> list[list[str]] | None:
    """Split a command line into the words of each program it runs.

    Stricter than :meth:`NetworkRules.known`, since a rule grants the network:
    anything that could hide a program from the split gives up.

    Args:
        command: The command line.

    Returns:
        Each part's words, keywords stripped; None for a command with a
        substitution, one that can't be read for sure, or one where a part's
        words don't settle which program runs.
    """
    if "$(" in command or "`" in command:
        return None
    # A "#" the shell would not read as a comment must not cut a program off.
    if any(set(cut) & _HIDING for cut in _COMMENT.findall(command)):
        return None
    segments = _segments(command)
    if segments is None or any(map(_hides, (w for part in segments for w in part))):
        return None
    parts = []
    for segment in segments:
        words = _program_words(segment)
        # Up to and including the program word: what was stripped, and it.
        head = segment[: len(segment) - len(words) + 1]
        if any(map(_SETS_VARIABLE.match, head)) or (words and _unsettled(words)):
            return None
        if words:
            parts.append(words)
    return parts


def _unsettled(words: list[str]) -> bool:
    """Whether a part's words leave open which program runs, now or later."""
    program = words[0]
    # A redirect or a variable where the program goes names no program, and a
    # path names whatever file sits there.
    if "$" in program or "/" in program or program.isdigit():
        return True
    if set(program) <= _PUNCTUATION or program in _REBINDERS:
        return True
    return program == "printf" and any(word.startswith("-v") for word in words[1:])


def part_key(words: list[str]) -> str:
    """Name a command part as a rule does: the program, plus its subcommand.

    Args:
        words: One part's words, as :func:`command_parts` gives them.

    Returns:
        ``program`` or ``program subcommand``.
    """
    program = words[0]
    if len(words) > 1 and _SUBCOMMAND.fullmatch(words[1]):
        return f"{program} {words[1]}"
    return program


def ask_keys(words: list[str]) -> list[str]:
    """Every name an "ask" rule could match a command part by, as a superset.

    Each word counts as a program, and as a program with any later subcommand-like
    word, so ``git -C . push`` and ``timeout 9 git push`` match ``git push``. It
    may match more than the command runs, which only ever cards it.

    Args:
        words: One part's words, as :func:`command_parts` gives them.

    Returns:
        The names, with repeats.
    """
    keys: list[str] = []
    for index, program in enumerate(words):
        keys.append(program)
        keys.extend(
            f"{program} {word}"
            for word in words[index + 1 :]
            if _SUBCOMMAND.fullmatch(word)
        )
    return keys


def _segments(command: str) -> list[list[str]] | None:
    """Lex a command line into the words between separators; None if unlexable."""
    lines = _COMMENT.sub("", command).replace("\n", ";")
    lexer = shlex.shlex(lines, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = [[]]
    for token in tokens:
        if not set(token) <= _SEPARATORS or not token:
            segments[-1].append(token)
        else:
            segments.append([])
    return segments


def _hides(word: str) -> bool:
    """Whether a token glues a separator to a redirect, as in ``;>`` or ``<(``."""
    chars = set(word)
    if not word or not chars <= _PUNCTUATION or word in _REDIRECTS:
        return False
    return bool(chars & _SEPARATORS and chars & frozenset("<>"))


def _program_words(words: list[str]) -> list[str]:
    """Drop the shell keywords and assignments ahead of the program."""
    while words and (words[0] in _KEYWORDS or _ASSIGNMENT.match(words[0])):
        words = words[2:] if words[:2] == ["time", "-p"] else words[1:]
    return words


@dataclass(frozen=True)
class NetworkRules:
    """The commands and error texts that mark a shell call as needing network."""

    commands: tuple[str, ...] = CORE_NETWORK_COMMANDS
    errors: tuple[str, ...] = CORE_NETWORK_ERRORS

    def known(self, command: str) -> bool:
        """Whether any part of a command line starts with a network command.

        Args:
            command: The command line.

        Returns:
            True on a match; False too for a line that can't be lexed.
        """
        return any(self._matches(words) for words in _segments(command) or ())

    def _matches(self, words: list[str]) -> bool:
        words = _program_words(words)
        if not words:
            return False
        words = [os.path.basename(words[0].lstrip("`")), *words[1:]]
        return any(
            words[: len(entry)] == entry
            for entry in (command.split() for command in self.commands)
        )

    def failed(self, result: Mapping[str, Any]) -> bool:
        """Whether a finished command failed for want of a network.

        Args:
            result: A shell result dict (``stdout``, ``stderr``, ``exit_code``).

        Returns:
            True for a non-zero exit whose output holds a network error.
        """
        if result.get("exit_code") == 0:
            return False
        output = f"{result.get('stdout', '')}\n{result.get('stderr', '')}".lower()
        return any(error.lower() in output for error in self.errors)


def network_needed(command: str) -> str:
    """Build what a caller outside the gate sees for a command held for network.

    Args:
        command: The command that did not run.

    Returns:
        The error text.
    """
    return (
        "error: this command needs the network, which only a gate-approved call "
        f"gets; it did not run: {command}"
    )

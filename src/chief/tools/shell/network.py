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
)

#: Lower-case output of a command that failed for want of a network.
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
        lines = _COMMENT.sub("", command).replace("\n", ";")
        lexer = shlex.shlex(lines, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            return False
        segment: list[str] = []
        for token in (*tokens, ";"):
            if not set(token) <= _SEPARATORS or not token:
                segment.append(token)
                continue
            if self._matches(segment):
                return True
            segment = []
        return False

    def _matches(self, words: list[str]) -> bool:
        while words and (words[0] in _KEYWORDS or _ASSIGNMENT.match(words[0])):
            words = words[2:] if words[:2] == ["time", "-p"] else words[1:]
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

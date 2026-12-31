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
#: Those that make another app act (a text, a script, a window): the walls refuse
#: Apple events and app launches, so these run only when granted.
APP_COMMANDS = ("imsg send", "osascript", "open", "shortcuts run", "automator")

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
    # The sandbox refuses DNS with "Operation not permitted", the same text a
    # refused file write gives, so match the error type, not the errno.
    "dnserror",
)
#: The same of one the walls stopped from making another app act. An Apple event
#: refused by the wall reads as Finder not running (-600), or one to control an app
#: as a privilege violation (-10004); an open as LaunchServices failing (-54).
#: macOS's own Apple event permission refusal (-1743) is not listed: a grant
#: cannot fix it.
APP_ERRORS = (
    "application isn’t running. (-600)",
    "a privilege violation occurred. (-10004)",
    "_lsopenurlswithcompletionhandler() failed",
)

# Lines are joined with ";" to lex them, so a comment would swallow the rest of
# the command: comments are cut first (a trailing one only when it has no quote,
# which could close a string).
_COMMENT = re.compile(r"(?m)^[ \t]*#.*$|[ \t]#[^'\"\n]*$")
# Where a here-document begins, and the word that ends it.
_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([\w.-]+)\1")
_SHELL = re.compile(r"\b(?:ba|da|k|z)?sh\b")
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
# Builtins that run no program and reach no network, unless a redirect opens one.
_BUILTINS = frozenset(
    ("cd", "pushd", "popd", "pwd", "echo", "printf", "true", "false", "test", "[", ":")
)
# Wrappers run whatever they are given, so a rule under their name clears it all.
_WRAPPERS = frozenset(
    (
        "env", "nice", "nohup", "timeout", "command", "builtin", "exec", "xargs",
        "sudo", "stdbuf", "ionice", "doas", "setsid", "caffeinate", "watch", "parallel",
    )
)  # fmt: skip
# Programs whose option, put before the subcommand, hides which subcommand runs.
_OPTION_FIRST = frozenset(("uv", "npm", "git"))
_PYTHON = re.compile(r"python3?(\.\d+)?")
# Interpreters other than python: only a script path is named, no option is skipped.
_SCRIPTS = frozenset(("node", "ruby", "perl", "bash", "sh", "zsh"))
# What the shell expands in a word a rule names, so the text is not what runs.
_KEY_EXPANDS = re.compile(r"[${*?[~{`]")


@dataclass(frozen=True)
class _Runner:
    """A runner's own options: flags it skips, and value-taking ones it keeps."""

    skip: frozenset[str]
    keep: frozenset[str] = frozenset()


_UV = _Runner(
    skip=frozenset(
        (
            "--frozen",
            "--locked",
            "--no-sync",
            "--offline",
            "--isolated",
            "--no-progress",
            "-q",
            "-v",
            "--no-dev",
            "--all-extras",
            "--all-groups",
        )
    ),  # fmt: skip
    keep=frozenset(
        ("--project", "--directory", "-p", "--python", "--extra", "--group")
    ),
)
# Skipping an option would make the key narrower than the legacy one only by luck:
# a legacy key reads the second word, so npx, uvx and the interpreters skip none.
_NO_SKIP = _Runner(skip=frozenset())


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


def is_quiet_builtin(words: list[str]) -> bool:
    """Say whether a part needs no rule: a builtin, with no redirect to open a network.

    Args:
        words: One part's words, as :func:`command_parts` gives them.

    Returns:
        True for a builtin in ``_BUILTINS`` that no ``<`` or ``>`` touches.
    """
    return words[0] in _BUILTINS and not any("<" in w or ">" in w for w in words)


def rule_key(words: list[str]) -> str | None:
    """Name the rule a command part saves: what it runs, with its options left out.

    A runner (``uv run``, ``npx``, ``python``…) is named by the program it runs,
    and that program by its own rule. A runner's option is skipped when it is
    listed as one that changes nothing, or kept with its value when it picks
    the project. Any other option, a wrapper, or code given to a shell or an
    interpreter gets no rule.

    Args:
        words: One part's words, as :func:`command_parts` gives them.

    Returns:
        The key, shell-quoted; None when no rule may name the part.
    """
    tokens = _key_tokens(words)
    if tokens is None or any(_KEY_EXPANDS.search(t) for t in tokens):
        return None
    return shlex.join(tokens)


def _key_tokens(words: list[str]) -> list[str] | None:
    """The key's words for a part, or None (see :func:`rule_key`)."""
    program, args = words[0], words[1:]
    if program in _OPTION_FIRST and args[:1] and args[0].startswith("-"):
        return None
    if program == "uv" and args[:1] == ["run"]:
        return _run(["uv", "run"], _UV, args[1:])
    if program in ("uvx", "npx"):
        return _run([program], _NO_SKIP, args)
    if program == "npm" and args[:1] == ["exec"]:
        return _run(["npm", "exec"], _NO_SKIP, args[1:])
    if program == "npm" and args[:1] == ["run"]:
        if len(args) > 1 and not args[1].startswith("-"):
            return ["npm", "run", args[1]]
        return None
    if program in _WRAPPERS:
        return None
    if _PYTHON.fullmatch(program) or program in _SCRIPTS:
        return _script(program, args)
    # Any other program: its name, and a second word that reads as a subcommand.
    return (
        [program, *args[:1]] if args and _SUBCOMMAND.fullmatch(args[0]) else [program]
    )


def _run(prefix: list[str], runner: _Runner, args: list[str]) -> list[str] | None:
    """Key a runner's words: its options, then the program it runs."""
    kept: list[str] = []
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--":
            i += 1
            break
        flag, eq, _ = args[i].partition("=")
        if flag in runner.skip and not eq:
            i += 1
        elif flag in runner.keep and (eq or i + 1 < len(args)):
            width = 1 if eq else 2
            kept += args[i : i + width]
            i += width
        else:
            return None
    if i >= len(args) or args[i].startswith("-"):
        return None
    nested = _key_tokens(args[i:])
    return None if nested is None else [*prefix, *kept, *nested]


def _script(program: str, args: list[str]) -> list[str] | None:
    """Key an interpreter's words: a module (python -m) or a script path, by name."""
    if _PYTHON.fullmatch(program) and args[:1] == ["-m"]:
        if len(args) > 1 and not args[1].startswith("-"):
            return [program, "-m", args[1]]
        return None
    if not args or args[0].startswith("-"):
        return None
    return [program, args[0]]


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


def names_app(command: str) -> bool:
    """Whether any part of a command line starts with one that makes an app act.

    Args:
        command: The command line.
    """
    return _starts(command, APP_COMMANDS)


def part_names_app(words: list[str]) -> bool:
    """Whether one part of a command line is a command that makes an app act.

    Args:
        words: The part's words.
    """
    return _matches(words, APP_COMMANDS)


def _starts(command: str, entries: tuple[str, ...]) -> bool:
    segments = _segments(_without_here_documents(command))
    return any(_matches(words, entries) for words in segments or ())


def _without_here_documents(command: str) -> str:
    """Leave out the text a here-document feeds a program: input, not commands.

    It stays where a shell runs it: one on the same line, or by a substitution when
    the end word has no quotes. So does one with no end. A command left out wrongly
    still meets the walls, and asks once they stop it.
    """
    lines = command.split("\n")
    last = {line.strip(): number for number, line in enumerate(lines)}
    kept: list[str] = []
    at = 0
    while at < len(lines):
        line = lines[at]
        kept.append(line)
        at += 1
        goes_on = line.endswith("\\")
        found = None if goes_on or _SHELL.search(line) else _HEREDOC.search(line)
        if found is None or last.get(found[2], 0) < at:
            continue
        end = next(n for n in range(at, len(lines)) if lines[n].strip() == found[2])
        text = "\n".join(lines[at:end])
        if not found[1] and ("$(" in text or "`" in text):
            kept += lines[at : end + 1]
        at = end + 1
    return "\n".join(kept)


def _matches(words: list[str], entries: tuple[str, ...]) -> bool:
    words = _program_words(words)
    if not words:
        return False
    words = [os.path.basename(words[0].lstrip("`")), *words[1:]]
    return any(
        words[: len(entry)] == entry
        for entry in (command.split() for command in entries)
    )


@dataclass(frozen=True)
class NetworkRules:
    """The commands and error texts that mark a shell call as needing network.

    One that makes another app act needs a grant too, and more than a network.
    """

    commands: tuple[str, ...] = CORE_NETWORK_COMMANDS
    errors: tuple[str, ...] = CORE_NETWORK_ERRORS

    def known(self, command: str) -> bool:
        """Whether any part of a command line starts with a network command.

        Args:
            command: The command line.

        Returns:
            True on a match; False too for a line that can't be lexed.
        """
        return _starts(command, (*self.commands, *APP_COMMANDS))

    def failed(self, result: Mapping[str, Any]) -> bool:
        """Whether a finished command failed for want of a network.

        Args:
            result: A shell result dict (``stdout``, ``stderr``, ``exit_code``).

        Returns:
            True for a non-zero exit whose output holds a network error.
        """
        return _printed(result, self.errors) or self.wants_apps(result)

    @staticmethod
    def wants_apps(result: Mapping[str, Any]) -> bool:
        """Whether the walls stopped a finished command from making an app act.

        Args:
            result: As for ``failed``.
        """
        return _printed(result, APP_ERRORS)


def _printed(result: Mapping[str, Any], errors: tuple[str, ...]) -> bool:
    """Whether a command that failed printed one of ``errors``."""
    if result.get("exit_code") == 0:
        return False
    output = f"{result.get('stdout', '')}\n{result.get('stderr', '')}".lower()
    return any(error.lower() in output for error in errors)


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

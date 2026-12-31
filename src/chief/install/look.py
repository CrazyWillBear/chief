"""How the installer looks in a terminal: one small set of text pieces.

Each function returns text, for a caller to print or to ask with. bootstrap.sh has the
same look for the shell half. Colour and wrapping are for a real terminal only, so a log
keeps plain text with each message on one line.
"""

import os
import shlex
import shutil
import sys
import textwrap
from collections.abc import Sequence
from typing import TextIO

__all__ = [
    "bullet",
    "command",
    "entry",
    "error",
    "heading",
    "note",
    "ok",
    "step",
    "warn",
]

_MAX_WIDTH = 80
_BOLD, _DIM, _RED, _GREEN, _YELLOW = "1", "2", "1;31", "32", "33"
_ASCII = str.maketrans({"✓": "ok", "✗": "x", "—": "-", "…": "..."})


def _spell(text: str) -> str:
    """Keep to ASCII where the locale has no Unicode."""
    env = os.environ
    kind = env.get("LC_CTYPE", "")
    if kind in ("C.UTF-8", "C.utf8"):
        kind = ""  # Python puts that there itself in a C locale
    locale = env.get("LC_ALL") or kind or env.get("LANG") or ""
    known = locale.lower().endswith(("utf-8", "utf8"))
    return text if known else text.translate(_ASCII)


def _paint(code: str, text: str, out: TextIO | None = None) -> str:
    plain = os.environ.get("NO_COLOR") or os.environ.get("TERM", "dumb") == "dumb"
    if plain or not (out or sys.stdout).isatty():
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _width() -> int:
    return min(shutil.get_terminal_size().columns, _MAX_WIDTH) - 2


def _lay(text: str, indent: int = 2, out: TextIO | None = None) -> str:
    """Wrap text to the terminal; the first line comes without its indent."""
    text = _spell(text)
    if not (out or sys.stdout).isatty():
        return text
    pad = " " * indent
    return textwrap.fill(
        text,
        _width(),
        initial_indent=pad,
        subsequent_indent=pad,
        break_long_words=False,
        break_on_hyphens=False,
    )[indent:]


def _marked(code: str, mark: str, text: str, out: TextIO | None = None) -> str:
    mark = _spell(mark)
    return f"  {_paint(code, mark, out)} {_lay(text, len(mark) + 3, out)}"


def heading(title: str, *explained: str) -> str:
    """Render a question or a list's title, its explanation dimmer below it.

    Args:
        title: The question, short.
        explained: Paragraphs that explain it.

    Returns:
        The text, after an empty line.
    """
    body = "".join(f"\n{note(paragraph)}" for paragraph in explained)
    return f"\n  {_paint(_BOLD, _lay(title))}{body}"


def entry(label: str, default: str | None = None) -> str:
    """Render the line an answer is typed on.

    Args:
        label: What to type.
        default: What just pressing Enter means, if anything.

    Returns:
        The prompt.
    """
    # The label stays free of colour codes: tests/install/answer.exp waits for it.
    hint = "" if default is None else f" [Enter = {default}]"
    return f"  {_paint(_BOLD, '>')} {label}{hint}: "


def ok(text: str) -> str:
    """Render something that is done, or an answer as it was taken."""
    return _marked(_GREEN, "✓", text)


def warn(text: str) -> str:
    """Render something the owner should notice."""
    return _marked(_YELLOW, "!", text)


def bullet(text: str) -> str:
    """Render one item of a list."""
    return _marked(_DIM, "-", text)


def step(count: str, what: str) -> str:
    """Render one numbered step, ``count`` being its place in the plan."""
    what = what[:1].upper() + what[1:]
    return f"  {_paint(_BOLD, count)}  {_lay(what, len(count) + 4)}"


def note(text: str, out: TextIO | None = None) -> str:
    """Render an aside; ``out`` is where it goes, stdout when not given."""
    return f"  {_paint(_DIM, _lay(text, 2, out), out)}"


def error(text: str) -> str:
    """Render what ended the command, for stderr."""
    return f"{_paint(_RED, 'error:', sys.stderr)} {_lay(text, 7, sys.stderr)}"


def command(argv: Sequence[str], out: TextIO | None = None) -> str:
    """Render a command in full, so that pasting it runs exactly that.

    Args:
        argv: The command and its arguments.
        out: Where it goes; stdout when not given.

    Returns:
        The command. Where it is too long, it goes on after a backslash, between two
        arguments. Only an argument longer than a whole line is itself cut that way.
    """
    pad = " " * 6
    if not (out or sys.stdout).isatty():
        return pad + shlex.join(argv)
    room = shutil.get_terminal_size().columns - 2  # for the space and the backslash
    lines = [pad]
    for argument in argv:
        word = shlex.quote(argument)
        if lines[-1].strip() and len(lines[-1]) + len(word) > _width():
            lines[-1] += "\\"
            lines.append(pad + "  ")
        if len(lines[-1]) + len(word) > room:
            lines[-1] = lines[-1][: max(0, room - len(word))]
        if len(word) > room:
            # No indent: a space would end the argument.
            word = "\\\n".join(_pieces(argument, room))
        lines[-1] += f"{word} "
    return _paint(_DIM, "\n".join(lines).rstrip(), out)


def _pieces(argument: str, room: int) -> list[str]:
    """Cut an argument in quoted pieces that fit, after a slash or space if it can."""
    pieces = []
    while argument:
        end = len(argument)
        while len(shlex.quote(argument[:end])) > room:
            end -= 1
        if end < len(argument):
            end = max(argument.rfind(mark, 0, end) for mark in "/ ") + 1 or end
        pieces.append(shlex.quote(argument[:end]))
        argument = argument[end:]
    return pieces

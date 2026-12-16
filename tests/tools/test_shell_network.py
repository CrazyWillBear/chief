"""Which shell commands and failures count as needing the network."""

from typing import Any

import pytest

from chief.tools.shell.network import (
    CORE_NETWORK_COMMANDS,
    NetworkRules,
    command_parts,
    part_key,
)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("curl x", True),
        ("/usr/bin/curl x", True),
        ("FOO=1 curl x", True),
        ("git push origin x", True),
        ("ls; curl x", True),
        ("a && b | wget y", True),
        ("cat $(curl x)", True),
        ("`curl x`", True),
        ("ls\ncurl x", True),
        # A comment must not swallow the lines after it.
        ("# don't cache\ncurl x", True),
        ("ls  # list them\ncurl x", True),
        # Shell keywords come before the program they run.
        ("if git pull; then make; fi", True),
        ("if true; then curl x; fi", True),
        ("if false; then ls; else curl x; fi", True),
        ("if false; then ls; elif curl x; then ls; fi", True),
        ("for u in a b; do curl $u; done", True),
        ("while ! curl x; do sleep 1; done", True),
        ("until FOO=1 curl x; do sleep 1; done", True),
        ("! curl x", True),
        ("{ curl x; }", True),
        ("time curl x", True),
        ("time -p curl x", True),
        ("coproc curl x", True),
        ("echo if curl x", False),
        ("git status", False),
        ("uv run x", False),
        ("pip list", False),
        ("echo 'curl x'", False),
        ("echo 'a # b'", False),
        ("ls # curl x", False),
        ('echo "unterminated', False),
        ("", False),
    ],
)
def test_known(command: str, expected: bool) -> None:
    assert NetworkRules().known(command) is expected


def test_known_takes_extra_commands() -> None:
    rules = NetworkRules(commands=(*CORE_NETWORK_COMMANDS, "mytool fetch"))
    assert rules.known("mytool fetch a")


def _result(exit_code: int, stderr: str = "", stdout: str = "") -> dict[str, Any]:
    return {"exit_code": exit_code, "stderr": stderr, "stdout": stdout}


def test_failed() -> None:
    rules = NetworkRules()
    unresolved = "curl: (6) Could not resolve host: x"
    assert rules.failed(_result(6, unresolved))
    assert rules.failed(_result(1, stdout=unresolved))
    assert not rules.failed(_result(0, unresolved))
    assert not rules.failed(_result(1, "No such file"))
    assert NetworkRules(errors=("boom",)).failed(_result(1, "BOOM"))


def test_command_parts_strips_keywords_and_assignments() -> None:
    assert command_parts("git push origin x") == [["git", "push", "origin", "x"]]
    assert command_parts("A=1 cd r && git push; gh pr view | cat") == [
        ["cd", "r"],
        ["git", "push"],
        ["gh", "pr", "view"],
        ["cat"],
    ]
    assert command_parts("if true; then curl x; fi") == [
        ["true"],
        ["curl", "x"],
        ["fi"],
    ]


@pytest.mark.parametrize("command", ["echo $(curl x)", "echo `curl x`", "echo 'oops"])
def test_command_parts_gives_up_on_what_it_cannot_read(command: str) -> None:
    assert command_parts(command) is None


@pytest.mark.parametrize(
    ("words", "key"),
    [
        (["git", "push", "origin"], "git push"),
        (["/usr/bin/curl", "https://x"], "curl"),
        (["python3", "x.py"], "python3"),
        (["gh", "pr", "create"], "gh pr"),
    ],
)
def test_part_key(words: list[str], key: str) -> None:
    assert part_key(words) == key


@pytest.mark.parametrize(
    "command",
    [
        # Each would run a program no part names.
        "git push;>x curl y",
        "cat <(curl x)",
        "tee >(curl x)",
        ">x curl y",
        "2>x curl y",
        "$PROG y",
        "git push ${A:- #}; curl y",
    ],
)
def test_command_parts_gives_up_where_a_program_could_hide(command: str) -> None:
    assert command_parts(command) is None


def test_command_parts_reads_plain_redirects_and_comments() -> None:
    assert command_parts("git push 2>&1  # publish") == [
        ["git", "push", "2", ">&", "1"]
    ]

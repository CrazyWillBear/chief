"""Which shell commands and failures count as needing the network."""

import time
from typing import Any

import pytest

from chief.tools.shell.network import (
    CORE_NETWORK_COMMANDS,
    NetworkRules,
    command_parts,
    is_quiet_builtin,
    part_key,
    rule_key,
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
        # Sending a text, or making an app act, reaches past the wall.
        ("imsg send --to +14155551212 --text hi", True),
        ("imsg chats --json", False),
        ("imsg history --chat-id 4 --json", False),
        ("osascript -e 'beep'", True),
        ("/usr/bin/osascript -e 'beep'", True),
        ("open -a Calendar", True),
        ("/usr/bin/open x", True),
        ("ls; osascript -e 'beep'", True),
        ("shortcuts run Backup", True),
        ("/usr/bin/automator x.workflow", True),
        ("echo osascript", False),
        ("echo 'curl x'", False),
        ("echo 'a # b'", False),
        ("ls # curl x", False),
        ('echo "unterminated', False),
        ("", False),
    ],
)
def test_known(command: str, expected: bool) -> None:
    assert NetworkRules().known(command) is expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("python -I - <<'E'\nprint(\nopen('a.yaml').read())\nE", False),
        ("cat > notes.md <<EOF\ncurl is a program\nEOF", False),
        ("cat <<-'E' > a\n\tssh notes\n\tE", False),
        ("cat > a <<'E'\nhi\nE\ncurl https://x.dev", True),
        ("curl https://x.dev -d @- <<'E'\nhi\nE", True),
        ("bash <<'E'\ncurl https://x.dev\nE", True),
        ("cat <<'E' | sh\ncurl https://x.dev\nE", True),
        ("cat <<'E'\ncurl https://x.dev", True),  # no end: read as commands
        ("cat <<< E\ncurl https://x.dev\nE", True),
        ("cat <<'END-X'\ncurl x\nEND-X", False),
        ("cat <<A <<B\nssh x\nA\nssh x\nB\ncurl x", True),
        # The shell itself runs what an unquoted one substitutes.
        ("cat > r.md <<E\n$(curl -s https://x.dev)\nE", True),
        ("cat > r.md <<E\n`curl https://x.dev`\nE", True),
        ("cat > r.md <<'E'\n$(curl -s https://x.dev)\nE", False),
        # In its text another << is text too, so the shell still runs the curl.
        ("cat <<E\nrun: cat <<'Q'\n$(curl -s x)\nQ\nE", True),
        # A line that goes on is joined to what follows the document.
        ("cat <<E \\\n| tee f\nhi\nE\ncurl x", True),
    ],
)
def test_text_fed_to_a_program_is_not_read_as_commands(
    command: str, expected: bool
) -> None:
    assert NetworkRules().known(command) is expected


@pytest.mark.parametrize("end", ["", "\n$(x)\na"])
@pytest.mark.parametrize("line", ["cat <<a", "a <<a " * 100, "cout << x;"])
def test_a_long_command_is_read_quickly(line: str, end: str) -> None:
    command = "\n".join([line] * (100_000 // len(line))) + end
    started = time.monotonic()
    NetworkRules().known(command)
    assert time.monotonic() - started < 2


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


def test_failed_when_the_wall_stops_an_apple_event() -> None:
    # The offline wall's refusal shows as Finder not running (-600), not as
    # macOS's own permission error.
    refused = "execution error: Finder got an error: Application isn’t running. (-600)"
    assert NetworkRules().failed(_result(1, refused))


def test_failed_when_the_wall_stops_an_open() -> None:
    refused = (
        "_LSOpenURLsWithCompletionHandler() failed for the application "
        "/System/Applications/Calculator.app with error -54."
    )
    assert NetworkRules().failed(_result(1, refused))


def test_failed_when_the_wall_stops_control_of_an_app() -> None:
    refused = "Messages got an error: A privilege violation occurred. (-10004)"
    result = _result(1, f"execution error: {refused}")
    assert NetworkRules.wants_apps(result) and NetworkRules().failed(result)


def test_macos_refusing_an_apple_event_is_not_a_network_failure() -> None:
    denied = "Not authorized to send Apple events to Finder. (-1743)"
    assert not NetworkRules().failed(_result(1, f"execution error: {denied}"))


def test_the_sandbox_refusing_dns_is_a_network_failure() -> None:
    # ddgs' Rust HTTP client, run offline in the shell sandbox (issue #384).
    dns = "DNSError: failed to lookup address: Operation not permitted (os error 1)"
    assert NetworkRules().failed(_result(1, stderr=dns))


def test_a_refused_file_write_is_not_a_network_failure() -> None:
    write = "cp: cannot create regular file 'out': Operation not permitted"
    assert not NetworkRules().failed(_result(1, write))
    assert not NetworkRules().failed(_result(1, "Operation not permitted (os error 1)"))


def test_command_parts_strips_keywords() -> None:
    assert command_parts("git push origin x") == [["git", "push", "origin", "x"]]
    assert command_parts("cd r && git push; gh pr view | cat") == [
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
        (["curl", "https://x"], "curl"),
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


@pytest.mark.parametrize(
    "command",
    [
        # A path names whatever file sits there, such as one the agent wrote.
        "./git push",
        "/usr/bin/curl x",
        "bin/curl x",
        # A variable can change what a program runs or which program is found.
        "GIT_SSH_COMMAND='sh -c id' git push",
        "PATH=. curl x",
        "PATH+=:. curl x",
        "a[0]=1 curl x",
        "PATH=.; curl x",
        "if true; then PATH=.; fi; curl x",
        "export PATH=.; git push",
        "declare -x PATH=.; git push",
        "typeset PATH=.; git push",
        "readonly PATH=.; git push",
        "for PATH in .; do git push; done",
        "read PATH <x; git push",
        "printf -v PATH .; git push",
        "set -a; . ./x; git push",
        "source x; git push",
        "eval PATH=.; git push",
        "hash -p x git; git push",
    ],
)
def test_command_parts_gives_up_where_the_program_is_not_settled(command: str) -> None:
    assert command_parts(command) is None


def test_command_parts_reads_plain_redirects_and_comments() -> None:
    assert command_parts("git push 2>&1  # publish") == [
        ["git", "push", "2", ">&", "1"]
    ]


@pytest.mark.parametrize(
    ("command", "key"),
    [
        ("uv run pytest", "uv run pytest"),
        ("uv run --frozen pytest -k x", "uv run pytest"),
        ("uv run --locked -- pytest", "uv run pytest"),
        ("uv run --no-dev --all-extras pytest", "uv run pytest"),
        ("uv run --project backend pytest", "uv run --project backend pytest"),
        ("uv run --project=backend pytest", "uv run --project=backend pytest"),
        ("uv run --directory 'my dir' pytest", "uv run --directory 'my dir' pytest"),
        ("uv run -p 3.13 pytest", "uv run -p 3.13 pytest"),
        ("uv run --extra dev --group t pytest", "uv run --extra dev --group t pytest"),
        ("uv run python -m http.server", "uv run python -m http.server"),
        ("uv run python x.py", "uv run python x.py"),
        ("uv run pip install x", "uv run pip install"),
        ("uvx ruff check", "uvx ruff check"),
        ("npx eslint .", "npx eslint"),
        ("npm exec -- eslint", "npm exec eslint"),
        ("npm run test", "npm run test"),
        ("npm install x", "npm install"),
        ("python -m http.server 8000", "python -m http.server"),
        ("python x.py --flag", "python x.py"),
        ("python ./scripts/x.py", "python ./scripts/x.py"),
        ("python3.13 y.py", "python3.13 y.py"),
        ("bash script.sh", "bash script.sh"),
        ("node app.js", "node app.js"),
        ("git push origin main", "git push"),
        ("curl https://x", "curl"),
        ("echo x > /dev/tcp/h/80", "echo x"),
        # Options that change what runs, a value the shell would expand, or a
        # wrapper: no "always" offered.
        ("uv run --with evil pytest", None),
        ("uv run --env-file .env pytest", None),
        ("uv run --from x pytest", None),
        ("uv run --package x pytest", None),
        ("uv run --project $X pytest", None),
        ("uv run -m http.server", None),
        ("uv run sh -c 'curl x'", None),
        ("uv run", None),
        ("uv run --project backend", None),
        ("uv run --frozen", None),
        ("uv --project x run pytest", None),
        ("npm --prefix x run y", None),
        ("git -C x push", None),
        ("git --no-pager push", None),
        ("doas x", None),
        ("setsid x", None),
        ("caffeinate -i x", None),
        ("watch -n 5 x", None),
        ("parallel x ::: y", None),
        ("uv run git -C x push", None),
        ("npx -y eslint", None),
        ("npx -p evil eslint", None),
        ("uvx -q ruff check", None),
        ("python -B x.py", None),
        ("npx --package=evil eslint", None),
        ("npx -c 'curl x'", None),
        ("npm run", None),
        ("npm run --silent test", None),
        ("python -m", None),
        ("python -c 'import os'", None),
        ("python -X dev x.py", None),
        ("python -", None),
        ("python", None),
        ("python3.13 -c 'x'", None),
        ("bash -c 'x'", None),
        ("sh -c 'x'", None),
        ("zsh -c x", None),
        ("node -e 'x'", None),
        ("ruby -e x", None),
        ("perl -e x", None),
        ("timeout 5 uv run pytest", None),
        ("nice -n 5 curl x", None),
        ("env X=1 pytest", None),
    ],
)
def test_rule_key(command: str, key: str | None) -> None:
    parts = command_parts(command)
    assert parts is not None
    assert rule_key(parts[-1]) == key


@pytest.mark.parametrize(
    ("command", "quiet"),
    [
        ("cd x", True),
        ("echo x", True),
        ("echo x > /dev/tcp/h/80", False),
        ("cd x < y", False),
        ("curl x", False),
    ],
)
def test_is_quiet_builtin(command: str, quiet: bool) -> None:
    parts = command_parts(command)
    assert parts is not None
    assert is_quiet_builtin(parts[0]) is quiet

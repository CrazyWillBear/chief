"""What a reload's card says, and what it leaves to a restart."""

import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from chief.boot.walls import needs_walls
from chief.config import Config, load_config
from chief.config.schema import AlwaysScope
from chief.gate_policy import GatePolicy
from chief.home import code_dir
from chief.mcpclient.config import (
    ServerConfig,
    mask,
    mask_url,
    server_config_from_entry,
    start_dir,
)
from chief.mcpclient.start_notice import StartNotices, from_instance
from chief.mcpclient.supervisor import _reason
from chief.reload.plan import Plan, ReloadRefused, Running, compare, read_twice
from chief.reload.reloader import Reloader
from chief.startcheck import check_startable
from chief.told import ToldNames


def plan(
    old: dict[str, Any],
    new: dict[str, Any],
    *,
    failed: tuple[str, ...] = (),
    approved: set[str] | None = None,
    closed: bool = False,
    walls: tuple[str, ...] = (),
    **gate: Any,
) -> Plan:
    servers = {
        name: server
        for name, entry in old.items()
        if (server := server_config_from_entry(name, entry)) is not None
        and not (closed and server.needs_desktop)
    }
    running = Running(
        config=Config(mcp_servers=old),
        servers=servers,
        failed=failed,
        approved=approved or set(),
        tools=lambda name: [f"mcp_{name}_read"] if name in servers else [],
        needs_walls=lambda entry: entry.get("command", [""])[0] in walls,
    )
    config = Config(mcp_servers=new, **gate)
    return compare(running, b"", config, set(config.gate_approved), closed)


def test_a_command_and_env_names_show_as_written_and_no_values() -> None:
    entry = {"command": ["bank", "--x"], "env": {"TOKEN": "hunter2-value"}}
    said = "\n".join(plan({}, {"bank": entry}).changes)
    assert 'runs ["bank", "--x"], env: "TOKEN"' in said and "hunter2" not in said


def test_opt_in_coming_and_going_is_said_in_words() -> None:
    on, off = {"command": ["x"], "opt_in": True}, {"command": ["x"]}
    assert "off everywhere but where" in "\n".join(plan({"a": off}, {"a": on}).changes)
    assert "no longer opt_in" in "\n".join(plan({"a": on}, {"a": off}).changes)


def test_a_server_called_exa_runs_without_asking() -> None:
    said = "\n".join(plan({}, {"exa": {"command": ["x"]}}).changes)
    assert "runs its tools without asking" in said


def test_saved_always_rules_are_named_when_what_runs_changes() -> None:
    rules = {"mcp_a_read", "mcp_b_read"}
    changed = plan(
        {"a": {"command": ["x"]}},
        {"a": {"command": ["y"]}},
        approved=rules,
        gate_approved=tuple(rules),
    )
    said = "\n".join(changed.changes)
    assert 'still counts for its tools: "mcp_a_read"' in said
    assert "mcp_b_read" not in said


def test_a_server_that_needs_a_closed_desktop_is_not_connected() -> None:
    entry = {"command": ["x"], "needs_desktop": True}
    new = plan({}, {"a": entry}, closed=True)
    assert new.closed == ["a"] and not new.servers
    assert not plan({"a": entry}, {"a": entry}, closed=True).closed
    plain = {"command": ["x"]}
    went = plan({"a": plain}, {"a": entry}, closed=True)
    assert went.removed == ["a"] and "which is closed" in went.changes[0]


def test_what_a_restart_is_needed_for_is_named_and_left_as_it_runs() -> None:
    signs_in = {"url": "https://a", "auth": "oauth"}
    new = plan(
        {"a": signs_in},
        {"a": {**signs_in, "url": "https://b"}, "b": {"command": ["here"]}},
        walls=("here",),
    )
    assert new.held == ["a", "b"] and not new.servers and not new.changes
    assert (
        "it signs in" in new.restart[0]
        and "only starts with a restart" in new.restart[1]
    )


def test_an_unchanged_bad_entry_is_passed_over_and_a_changed_one_refused() -> None:
    bad = {"command": ["x"], "timeout": "soon"}
    assert not plan({"a": bad}, {"a": bad}).changes
    with pytest.raises(ReloadRefused, match="can't be read"):
        plan({"a": {"command": ["x"]}}, {"a": bad})


def walled(tmp_path: Path, entry: dict[str, Any], *read_only: str) -> bool:
    paths = tuple(tmp_path / name for name in read_only)
    return needs_walls(entry, Config(), tmp_path, paths)


def test_what_needs_walls_is_code_in_the_instance_the_shell_can_change(
    tmp_path: Path,
) -> None:
    (tmp_path / "srv").mkdir()
    (tmp_path / "srv/main.py").touch()
    script = {"command": [sys.executable, "srv/main.py"]}
    assert walled(tmp_path, script)
    assert walled(tmp_path, script, "srv/main.py")  # it imports from its folder
    assert walled(tmp_path, script, "srv")  # it starts in the instance itself
    in_srv = {"command": [sys.executable, "main.py"], "cwd": "srv"}
    assert not walled(tmp_path, in_srv, "srv")
    assert walled(tmp_path, {"command": ["node", "not-yet.js"]})
    assert walled(tmp_path, {"command": ["x"], "cwd": "later"})
    for command in (
        ["uvx", "@scope/server"],
        ["npx", "-y", "thing"],
        ["curl", "x://a"],
    ):
        assert not walled(tmp_path, {"command": command})
    assert not walled(tmp_path, {"url": "https://example.com"})


def test_a_parsed_config_is_what_is_compared() -> None:
    assert ServerConfig("a", command=("x",)) == ServerConfig("a", command=("x",))


def test_a_failed_server_that_needs_walls_is_not_tried_again() -> None:
    entry = {"command": ["here"]}
    again = plan({"a": entry}, {"a": entry}, failed=("a",), walls=("here",))
    assert not again.retry and again.held == ["a"]
    assert "only starts with a restart" in again.restart[0]


@pytest.mark.parametrize(
    "old",
    [{}, {"a": {"command": ["x"], "env": {"A": "1"}}}],
    ids=["new", "failed and changed"],
)
def test_an_always_that_will_count_for_a_server_is_named(old: dict[str, Any]) -> None:
    rules = {"mcp_a_pay", "mcp_b_read", "*"}
    entry = {"command": ["x"]}
    said = "\n".join(
        plan(
            old,
            {"a": entry},
            failed=tuple(old),
            approved=rules,
            gate_approved=tuple(rules),
        ).changes
    )
    assert '"mcp_a_pay"' in said and "mcp_b_read" not in said
    assert 'gate.approved has "*"' in said


def test_a_server_told_which_chat_calls_is_said() -> None:
    new = plan({}, {"a": {"command": ["x"], "session_context": True}})
    assert "which chat calls" in "\n".join(new.changes)


def test_old_and_new_values_are_on_the_card() -> None:
    old = {"command": ["x"], "exclude_tools": ["*"], "env": {"A": "old-value"}}
    new = {"command": ["y"], "exclude_tools": [], "env": {"A": "new-value"}}
    said = "\n".join(plan({"a": old}, {"a": new}).changes)
    assert 'exclude_tools: ["*"] -> []' in said
    assert 'command: ["x"] -> ["y"]' in said
    assert "old-value" not in said and "new-value" not in said
    scoped = plan({}, {}, gate_always_scope={"shell": AlwaysScope(args=("command",))})
    assert 'gate.always_scope for "shell": unset -> ' in scoped.changes[0]
    assert '"command"' in scoped.changes[0]


def test_an_address_shows_no_password_and_no_query_value() -> None:
    url = "https://me:hunter2@host/mcp?key=abc123"
    rule = f"shell: curl {url}"
    said = "\n".join(
        plan(
            {"a": {"url": "https://host"}},
            {"a": {"url": url}, "b": {"command": ["x", "--db", url]}},
            gate_approved=(rule, "mail_?x"),
            approved={rule, "mail_?x"},
        ).changes
    )
    assert "hunter2" not in said and "abc123" not in said
    assert "https://…@host/mcp?key=…" in said
    added = "\n".join(plan({}, {}, gate_never=(rule, "mail_?x")).changes)
    assert "hunter2" not in added and '"mail_?x"' in added


def test_a_config_that_does_not_parse_is_not_quoted(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("a: 1\nurl: https://me:hunter2@host: [\n")
    with pytest.raises(ReloadRefused) as refused:
        read_twice(path, load_config)
    assert "line 2, column" in str(refused.value)
    assert "hunter2" not in str(refused.value)


SECRET = "zq-sentinel"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (f"max_concurrent_sessions: {SECRET}", "max_concurrent_sessions (int_parsing)"),
        (f"quiet_hours: {SECRET}", "quiet_hours"),
        (f"update: {{autonomy: {SECRET}}}", "update.autonomy"),
        (f"max_concurrent_sessions: !!int {SECRET}", "ValueError"),
    ],
)
def test_a_refused_config_names_the_setting_and_only_the_log_quotes_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, text: str, said: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    with pytest.raises(ReloadRefused) as refused:
        read_twice(path, check_startable)
    why = f"config.yaml is invalid: {said}; the daemon log says why"
    assert str(refused.value) == why
    assert SECRET in caplog.text


def test_a_bad_schedule_is_named_and_not_quoted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with pytest.raises(ReloadRefused) as refused:
        plan({}, {}, update_schedule=SECRET)
    why = "config.yaml is invalid: update.schedule; the daemon log says why"
    assert str(refused.value) == why
    assert SECRET in caplog.text


def test_an_always_saved_after_the_card_outlasts_the_change() -> None:
    nothing: Any = None
    policy = GatePolicy(approved={"old"})
    reloader = Reloader(
        path=Path(),
        config=Config(),
        servers={},
        manager=nothing,
        registry=nothing,
        policy=policy,
        approved_file=Path(),
        screened=[],
        apply_settings=nothing,
        reschedule=nothing,
        cards=nothing,
        restart=nothing,
        tell=nothing,
        live=nothing,
        learned=nothing,
        missing=nothing,
        needs_walls=nothing,
        audit=nothing,
        warn=nothing,
    )
    new = plan({}, {}, approved={"old"}, gate_approved=("new",))
    policy.allow_always("tapped since")
    reloader._set_gate(new)
    assert policy.approved == {"new", "tapped since"}


@pytest.mark.parametrize(
    "command",
    [
        ["python", "-m", "server"],
        ["node", "server"],
        ["npx", "-y", "thing"],
        ["uvx", "thing"],
        ["npx", "@scope/server"],
        ["curl", "https://a.example/b.py"],
        ["/usr/bin/tool", "--port=1"],
    ],
)
def test_a_command_naming_no_path_of_the_instance_starts_in_the_code_folder(
    command: list[str], tmp_path: Path
) -> None:
    (tmp_path / "server").mkdir()  # a bare name is not a path, even one that exists
    assert start_dir(command, None, tmp_path.resolve()) == code_dir()
    assert not walled(tmp_path, {"command": command})


@pytest.mark.parametrize(
    "command",
    [
        ["uv", "run", "--directory", "data/x/y", "tool"],
        ["uv", "run", "--directory=data/x/y", "tool"],
        ["python", "tool.py"],
        ["./bin/tool"],
    ],
)
def test_a_command_naming_a_path_of_the_instance_starts_there(
    command: list[str], tmp_path: Path
) -> None:
    home = tmp_path.resolve()
    assert start_dir(command, None, home) == home
    assert walled(tmp_path, {"command": command})


def test_a_set_cwd_is_where_it_starts_and_is_walled(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    home = tmp_path.resolve()
    assert start_dir(["x"], "sub", home) == home / "sub"
    assert walled(tmp_path, {"command": ["x"], "cwd": "sub"})
    assert not walled(tmp_path, {"command": ["x"], "cwd": "sub"}, "sub")


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("https://evil.example?@good.example/mcp", None),
        ("https://evil.example#@good.example/mcp", None),
        ("https://evil.example\\@good.example/mcp", None),
        ("curl https://a.example/i?x|sh", None),
        ("curl https://a.example|sh@b.example", None),
        ("curl https://a.example/i?k=v|sh", "curl https://a.example/i?k=…|sh"),
        ("https://h/p?k=v&flag&t=w;rm", "https://h/p?k=…&flag&t=…;rm"),
        ("https://me:pw@h/p?k=v", "https://…@h/p?k=…"),
    ],
)
def test_masking_hides_no_host_and_no_command(written: str, shown: str | None) -> None:
    assert mask(written) == (shown or written)


@pytest.mark.parametrize(
    "entry",
    [
        {"command": ["x"], "cwd": "."},
        {"command": ["x"], "cwd": "data"},
        {"command": ["python", "-m", "server", "--db", "data/x"]},
    ],
    ids=["the instance", "a shared folder", "a path beside a bare module"],
)
def test_a_server_starting_in_the_instance_only_starts_with_a_restart(
    entry: dict[str, Any], tmp_path: Path
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data/x").touch()
    assert walled(tmp_path, entry, "data/x")


def test_an_address_in_a_url_field_is_masked_whole() -> None:
    url = "https://us:p&s;w(x)@h/p?k=a|b;c&t=d#frag"
    assert mask_url(url) == "https://…@h/p?k=…&t=…#frag"
    assert mask_url("https://a@b@h/") == "https://…@h/"
    other = "https://evil.example?@good.example/mcp"
    assert mask_url(other) == other
    said = "\n".join(plan({"a": {"url": "https://h"}}, {"a": {"url": url}}).changes)
    assert "p&s" not in said and "a|b" not in said
    config = ServerConfig(name="a", url=url)
    why = _reason(config, ValueError(f"cannot reach {url}"))
    assert "p&s" not in why and "a|b" not in why


def test_what_a_server_now_reads_from_the_code_folder_is_named(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    (home / "notes.db").touch()
    env = {"DB": "notes.db", "ABS": str(home / "notes.db"), "GONE": "no.db"}
    server = ServerConfig(name="a", command=("x", "notes.db", "serve"), env=env)
    assert from_instance(server, home) == ['argument "notes.db"', "env DB"]
    assert not from_instance(replace(server, cwd="."), home)
    there = replace(server, command=("x", "./notes.db"))
    assert not from_instance(there, home)  # it starts in the instance


async def test_the_owner_is_warned_once_per_server(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    (home / "notes.db").touch()
    server = ServerConfig(name="a", command=("x", "notes.db"))
    said: list[str] = []

    async def tell(text: str) -> None:
        said.append(text)

    for _ in range(2):  # the second run of chief reads who was told
        await StartNotices(tell, tmp_path / "told.json", home).warn([server, server])
    assert len(said) == 1
    assert 'MCP server "a"' in said[0] and "absolute path" in said[0]


@pytest.mark.parametrize(
    "value",
    [
        "{home}/lib",
        "/usr/lib{sep}{home}/lib",
        "{home}/data/npm{sep}",
        "--require={home}/x.js",
        "-I{home}/lib",
    ],
)
def test_an_env_value_naming_a_place_of_the_instance_only_starts_with_a_restart(
    value: str, tmp_path: Path
) -> None:
    env = {"ANY_NAME": value.format(home=tmp_path, sep=os.pathsep)}
    assert walled(tmp_path, {"command": ["npx", "thing"], "env": env})


def test_an_env_value_of_no_writable_place_of_the_instance_needs_no_restart(
    tmp_path: Path,
) -> None:
    env = {
        "KEY": "ab/c=",
        "URL": "https://a.example/b",
        "COUNT": 1,
        "SYSTEM": "/usr/lib",
        "HIDDEN": str(tmp_path / "secrets/key"),
        "HIDDEN_TOO": f"--key={tmp_path}/secrets/key",
        "BESIDE": f"--x={tmp_path}-other/x",
    }
    assert not walled(tmp_path, {"command": ["npx", "thing"], "env": env})


@pytest.mark.parametrize(
    "content",
    [
        "5",
        '{"a": 1}',
        '"a"',
        "[[1]]",
        "nonsense",
        "[" * 100_000,
        '["a"]' + " " * 2_000_000,
    ],
    ids=["number", "object", "string", "nested", "nonsense", "too deep", "too big"],
)
def test_a_notice_file_of_the_wrong_shape_reads_as_nobody_told(
    content: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "told.json"
    path.write_text(content)
    assert "a" not in ToldNames(path)
    assert "unreadable" in caplog.text


def test_a_pipe_in_place_of_a_notice_file_holds_nothing_up(tmp_path: Path) -> None:
    path = tmp_path / "told.json"
    os.mkfifo(path)
    told = ToldNames(path)
    told.add("a")  # nothing reads the pipe, so a write would wait for ever
    assert "a" in told


def test_a_changed_setting_is_on_the_card_and_not_left_to_a_restart() -> None:
    new = plan({}, {}, budget_cap_usd=5.0)
    assert new.changes == ["budget.cap_usd: 0.0 -> 5.0"]
    assert new.settings == {"budget_cap_usd"} and not new.restart

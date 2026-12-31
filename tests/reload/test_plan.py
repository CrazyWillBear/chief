"""What a reload's card says, and what it leaves to a restart."""

import sys
from pathlib import Path
from typing import Any

import pytest

from chief.boot.walls import needs_walls
from chief.config import Config
from chief.mcpclient.config import ServerConfig, server_config_from_entry
from chief.reload.plan import Plan, ReloadRefused, Running, compare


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
    assert "it signs in" in new.restart[0] and "until a restart" in new.restart[1]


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
    assert not walled(tmp_path, script, "srv")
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

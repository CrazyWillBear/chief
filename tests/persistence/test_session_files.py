"""Per-thread files: ``Settings.yaml`` and ``Instructions.md``.

Covers path safety, round-trip, atomic writes, bad files, and the per-turn
session instructions reader (cap, marker, one notice).
"""

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
import yaml

from chief.permissions import NARROWEST, Permissions
from chief.persistence.session_dirs import session_dir, sweep_orphans
from chief.persistence.session_files import (
    INSTRUCTIONS_FILE,
    LOCKED_TOOLS,
    OWNER_HOLDER,
    SESSION_INSTRUCTIONS_MAX_CHARS,
    SETTINGS_FILE,
    SETTINGS_MAX_CHARS,
    SessionFiles,
    read_instructions,
)
from chief.private_file import write_private

MAX = SESSION_INSTRUCTIONS_MAX_CHARS
OVERSIZE_MARKER = (
    f"[truncated: this file is {MAX + 1} chars; only the first {MAX} are shown]"
)


def _instructions_path(root: Path, key: str = "cli:t") -> Path:
    path = session_dir(key, root) / INSTRUCTIONS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.parametrize("key", ["imessage:+15551234567", "web:abc", "cli:self"])
def test_session_dir_round_trips_the_thread_key(key: str) -> None:
    assert unquote(session_dir(key).name) == key


@pytest.mark.parametrize("key", ["web:Foo", "web:FOO", "a%2fB", "é:É"])
def test_session_dir_round_trips_mixed_case_keys(key: str) -> None:
    assert unquote(session_dir(key).name) == key


def test_keys_differing_only_by_case_get_names_that_differ_case_insensitively(
    tmp_path: Path,
) -> None:
    keys = ["web:Foo", "web:foo", "web:FOO", "a/b", "a%2fb", "a%2Fb"]
    names = {session_dir(k, tmp_path).name.casefold() for k in keys}
    assert len(names) == len(keys)


@pytest.mark.parametrize("key", [".", "..", "a/b"])
def test_session_dir_never_escapes_the_root(key: str, tmp_path: Path) -> None:
    path = session_dir(key, tmp_path)
    assert path.resolve().parent == tmp_path.resolve()
    assert path.name not in (".", "..")


def test_session_dir_refuses_an_empty_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        session_dir("", tmp_path)


def test_set_writes_and_clear_removes_the_key(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set("cli:t", "model", "opus")
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    assert yaml.safe_load(path.read_bytes()) == {"model": "opus"}
    assert files.model("cli:t") == "opus"
    files.set("cli:t", "model", None)
    assert (yaml.safe_load(path.read_bytes()) or {}) == {}
    assert files.model("cli:t") is None


def test_effort_round_trips_and_clears(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set("cli:t", "effort", "high")
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    assert yaml.safe_load(path.read_bytes()) == {"effort": "high"}
    assert files.effort("cli:t") == "high"
    files.set("cli:t", "effort", None)
    assert (yaml.safe_load(path.read_bytes()) or {}) == {}
    assert files.effort("cli:t") is None


def test_a_bad_effort_is_ignored_with_one_problem(tmp_path: Path) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_bytes(b"effort: 3\n")
    files = SessionFiles(tmp_path)
    assert files.effort("cli:t") is None
    # Match the reason, not just the word: tmp_path's name contains the test's.
    problem = files.take_problem("cli:t")
    assert problem is not None and "'effort' must be a non-empty string" in problem
    assert files.take_problem("cli:t") is None


@pytest.mark.parametrize("value", [100_000, 0.4, 1.0])
def test_autocompact_round_trips_and_clears(tmp_path: Path, value: int | float) -> None:
    files = SessionFiles(tmp_path)
    files.set("cli:t", "autocompact", value)
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    assert yaml.safe_load(path.read_bytes()) == {"autocompact": value}
    # Read back from disk: a share must not come back as a count of tokens.
    stored = SessionFiles(tmp_path).autocompact("cli:t")
    assert (stored, type(stored)) == (value, type(value))
    files.set("cli:t", "autocompact", None)
    assert files.autocompact("cli:t") is None


@pytest.mark.parametrize("text", ["100k", "true", "0", "-1", "0.0", "1.5", ".nan"])
def test_a_bad_autocompact_is_ignored_with_one_problem(
    tmp_path: Path, text: str
) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_bytes(f"autocompact: {text}\n".encode())
    files = SessionFiles(tmp_path)
    assert files.autocompact("cli:t") is None
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert "'autocompact' must be a number of tokens above 0" in problem
    assert files.take_problem("cli:t") is None


def test_autocompact_is_not_copied_to_a_chat_an_agent_makes(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set("cli:src", "autocompact", 100_000)
    assert files.limits_of("cli:src") == {}


def test_clearing_with_no_file_creates_no_directory(tmp_path: Path) -> None:
    SessionFiles(tmp_path).set("cli:t", "model", None)
    assert not session_dir("cli:t", tmp_path).exists()


def test_set_refuses_an_unknown_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        SessionFiles(tmp_path).set("cli:t", "bogus", "x")


def test_add_rule_refuses_a_file_chief_could_not_read_back(tmp_path: Path) -> None:
    # A file over the cap cannot be used on load, which would make every call in
    # the chat ask, so the write is refused before anything changes.
    files = SessionFiles(tmp_path)
    files.add_rule("cli:t", "allow", "shell: git")
    with pytest.raises(OSError):
        files.add_rule("cli:t", "allow", "x" * SETTINGS_MAX_CHARS)
    assert files.rules("cli:t", "allow") == ("shell: git",)
    assert SessionFiles(tmp_path).rules("cli:t", "allow") == ("shell: git",)


def test_set_refuses_a_gate_rule_list(tmp_path: Path) -> None:
    # Rules change only through add_rule, which the gate's own card answers use.
    files = SessionFiles(tmp_path)
    with pytest.raises(ValueError):
        files.set("cli:t", "allow", ["shell: rm"])
    assert files.rules("cli:t", "allow") == ()


def test_a_failed_write_leaves_the_old_file_and_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = SessionFiles(tmp_path)
    files.set("cli:t", "model", "a")
    path = session_dir("cli:t", tmp_path)

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("chief.private_file.os.replace", boom)
    with pytest.raises(OSError):
        files.set("cli:t", "model", "b")
    assert yaml.safe_load((path / SETTINGS_FILE).read_bytes()) == {"model": "a"}
    assert [p.name for p in path.iterdir()] == [SETTINGS_FILE]
    assert files.model("cli:t") == "a"


@pytest.mark.parametrize(
    "content",
    [b"model: [unclosed", b"- a\n- b\n", b"bogus: 1\n", b"model: 5\n", b"a: \x80\x81"],
)
def test_a_bad_file_means_defaults_and_one_problem(
    tmp_path: Path, content: bytes
) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_bytes(content)
    files = SessionFiles(tmp_path)
    assert files.model("cli:t") is None
    problem = files.take_problem("cli:t")
    assert problem is not None and SETTINGS_FILE in problem
    assert files.take_problem("cli:t") is None


def test_a_valid_model_survives_an_unknown_key(tmp_path: Path) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_bytes(b"model: opus\nbogus: 1\n")
    files = SessionFiles(tmp_path)
    assert files.model("cli:t") == "opus"
    assert files.take_problem("cli:t") is not None


def test_remove_deletes_the_directory(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set("cli:t", "model", "opus")
    files.remove("cli:t")
    assert not session_dir("cli:t", tmp_path).exists()
    assert files.model("cli:t") is None


def _seed(thread_key: str, root: Path) -> Path:
    path = session_dir(thread_key, root)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_text("model: opus\n")
    return path


def test_sweep_removes_an_orphan_and_keeps_a_live_thread(tmp_path: Path) -> None:
    orphan = _seed("web:gone", tmp_path)
    live = _seed("web:Live", tmp_path)
    assert sweep_orphans({"web:Live"}, tmp_path) == [orphan]
    assert not orphan.exists()
    assert (live / SETTINGS_FILE).exists()


def test_sweep_ignores_a_plain_file(tmp_path: Path) -> None:
    stray = tmp_path / "stray.txt"
    stray.write_text("not a thread")
    assert sweep_orphans(set(), tmp_path) == []
    assert stray.exists()


def test_sweep_unlinks_an_orphan_symlink_and_never_follows_it(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("keep")
    root = tmp_path / "sessions"
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    assert sweep_orphans(set(), root) == [root / "link"]
    assert not os.path.lexists(root / "link")
    assert (outside / "file").exists()


def test_sweep_does_not_follow_a_link_inside_an_orphan(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("keep")
    root = tmp_path / "sessions"
    root.mkdir()
    orphan = _seed("web:gone", root)
    (orphan / "escape").symlink_to(outside, target_is_directory=True)
    assert sweep_orphans(set(), root) == [orphan]
    assert not orphan.exists()
    assert (outside / "file").exists()


def test_sweep_does_nothing_when_the_root_is_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    orphan = _seed("web:gone", real)
    root = tmp_path / "sessions"
    root.symlink_to(real, target_is_directory=True)
    assert sweep_orphans(set(), root) == []
    assert orphan.exists()


def test_sweep_with_no_sessions_dir_is_a_noop(tmp_path: Path) -> None:
    assert sweep_orphans({"web:x"}, tmp_path / "missing") == []


def test_sweep_logs_and_skips_an_orphan_it_cannot_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    orphan = _seed("web:gone", tmp_path)

    def refuse(path: str, *args: object, **kwargs: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr("chief.persistence.session_dirs.shutil.rmtree", refuse)
    with caplog.at_level(logging.WARNING, logger="chief.persistence.session_dirs"):
        assert sweep_orphans(set(), tmp_path) == []
    assert orphan.exists()
    assert "could not remove orphan dir" in caplog.text


def test_mcp_lists_are_set_and_cleared_one_at_a_time(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    files.set_mcp("cli:t", "shown", ("a_*",))
    assert yaml.safe_load(path.read_bytes()) == {"mcp": {"shown": ["a_*"]}}
    assert files.mcp("cli:t", "shown") == ("a_*",)
    files.set_mcp("cli:t", "hidden", ("h_*",))
    assert files.mcp("cli:t", "shown") == ("a_*",)
    assert yaml.safe_load(path.read_bytes()) == {
        "mcp": {"shown": ["a_*"], "hidden": ["h_*"]}
    }
    files.set_mcp("cli:t", "shown", ())
    assert yaml.safe_load(path.read_bytes()) == {"mcp": {"hidden": ["h_*"]}}
    files.set_mcp("cli:t", "hidden", ())
    assert yaml.safe_load(path.read_bytes()) == {}
    assert files.mcp("cli:t", "hidden") == ()


def test_allow_and_ask_rules_are_added_once_per_chat(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    files.add_rule("cli:t", "allow", "shell: git push")
    files.add_rule("cli:t", "allow", "shell: git push")
    files.add_rule("cli:t", "ask", "shell")
    assert files.rules("cli:t", "allow") == ("shell: git push",)
    assert files.rules("cli:t", "ask") == ("shell",)
    assert files.rules("cli:other", "allow") == ()
    assert yaml.safe_load(path.read_bytes()) == {
        "allow": ["shell: git push"],
        "ask": ["shell"],
    }


def test_set_tools_moves_a_tool_between_on_ask_and_off(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools("cli:t", {"shell": ["ask"]})
    assert files.rules("cli:t", "ask") == ("shell",)
    files.set_tools("cli:t", {"shell": ["off"]})
    assert files.tools("cli:t") == {"off": {"shell": OWNER_HOLDER}}
    assert files.rules("cli:t", "ask") == ()
    files.set_tools("cli:t", {"shell": []})
    assert files.tools("cli:t") is None
    assert files.rules("cli:t", "ask") == ()


def test_set_tools_keeps_other_tools_and_rules(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_off("cli:t", {"web_search": "cli:lead"})
    files.add_rule("cli:t", "ask", "send_msg")
    files.set_tools("cli:t", {"shell": ["off"]})
    files.set_tools("cli:t", {"shell": ["ask"]})
    assert files.tools("cli:t") == {"off": {"web_search": "cli:lead"}}
    assert files.rules("cli:t", "ask") == ("send_msg", "shell")


def test_set_tools_is_one_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools("cli:t", {"shell": ["off"]})
    writes: list[Path] = []

    def counting(*args: Any, **kwargs: Any) -> None:
        writes.append(args[0])
        write_private(*args, **kwargs)

    monkeypatch.setattr("chief.persistence.session_files.write_private", counting)
    files.set_tools("cli:t", {"shell": ["ask"]})
    assert len(writes) == 1


def test_a_failed_set_tools_write_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools("cli:t", {"shell": ["off"]})
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    before = path.read_bytes()

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("chief.private_file.os.replace", boom)
    with pytest.raises(OSError):
        files.set_tools("cli:t", {"shell": ["ask"]})
    assert path.read_bytes() == before
    assert files.tools("cli:t") == {"off": {"shell": OWNER_HOLDER}}
    assert files.rules("cli:t", "ask") == ()


def test_remove_rule_drops_one_rule_and_leaves_the_others(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.add_rule("cli:t", "allow", "shell: git push")
    files.add_rule("cli:t", "allow", "shell: git pull")

    files.remove_rule("cli:t", "allow", "shell: git push")
    files.remove_rule("cli:t", "allow", "shell: git push")
    assert files.rules("cli:t", "allow") == ("shell: git pull",)

    files.remove_rule("cli:t", "allow", "shell: git pull")
    assert files.rules("cli:t", "allow") == ()
    assert "allow" not in yaml.safe_load(
        (session_dir("cli:t", tmp_path) / SETTINGS_FILE).read_bytes()
    )


def test_a_hand_written_rule_that_is_not_a_list_is_ignored(tmp_path: Path) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_bytes(b"allow: shell\n")
    files = SessionFiles(tmp_path)
    assert files.rules("cli:t", "allow") == ()
    assert files.take_problem("cli:t")


def test_a_hand_written_mcp_block_reads_back_through_a_fresh_store(
    tmp_path: Path,
) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_bytes(b"mcp:\n  shown: [x]\n  hidden: [y]\n")
    files = SessionFiles(tmp_path)
    assert files.mcp("cli:t", "shown") == ("x",)
    assert files.mcp("cli:t", "hidden") == ("y",)
    assert files.take_problem("cli:t") is None


@pytest.mark.parametrize(
    "block",
    [
        "mcp: [x]",
        "mcp: {shown: x}",
        "mcp: {shown: [3]}",
        "mcp: {shown: ['']}",
        "mcp: {bogus: []}",
    ],
)
def test_a_malformed_mcp_block_hides_every_mcp_tool_and_reports_one_problem(
    tmp_path: Path, block: str
) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_text(f"model: opus\n{block}\n")
    files = SessionFiles(tmp_path)
    assert files.mcp("cli:t", "shown") == ()
    assert files.mcp("cli:t", "hidden") == ("*",)
    assert files.model("cli:t") == "opus"
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert SETTINGS_FILE in problem and "'mcp' must map shown/hidden" in problem
    assert "every MCP tool is hidden until the file is fixed" in problem
    assert files.take_problem("cli:t") is None


@pytest.mark.parametrize("text", ["model: 2026-13-45\n", "model: " + "[" * 5000 + "\n"])
def test_yaml_that_cannot_be_built_makes_the_file_unusable(
    tmp_path: Path, text: str
) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_text(text)
    files = SessionFiles(tmp_path)
    assert files.unusable("cli:t") is not None
    assert files.blocked("cli:t") is not None
    assert files.mcp("cli:t", "hidden") == ()


def test_the_instructions_path_is_the_thread_directorys_file(tmp_path: Path) -> None:
    path = SessionFiles(tmp_path).instructions_path("web:main")
    assert path == session_dir("web:main", tmp_path) / INSTRUCTIONS_FILE


def test_a_missing_instructions_file_reads_empty_with_no_problem(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    assert files.instructions("cli:t") == ""
    assert files.take_problem("cli:t") is None


def test_instructions_are_stripped_and_read_fresh_on_every_call(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    path = _instructions_path(tmp_path)
    path.write_text("  Be terse.\n\n")
    assert files.instructions("cli:t") == "Be terse."
    path.write_text("Be thorough.")
    assert files.instructions("cli:t") == "Be thorough."
    assert files.take_problem("cli:t") is None


def test_a_whitespace_only_instructions_file_reads_empty(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    _instructions_path(tmp_path).write_text(" \n\t ")
    assert files.instructions("cli:t") == ""
    assert files.take_problem("cli:t") is None


def test_exactly_the_cap_is_kept_whole_with_no_notice(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    _instructions_path(tmp_path).write_text("x" * MAX)
    assert files.instructions("cli:t") == "x" * MAX
    assert files.take_problem("cli:t") is None


def test_an_oversize_file_is_cut_and_ends_with_the_marker(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    # No trailing newline, so the stripped length the marker reports is exact.
    _instructions_path(tmp_path).write_text("x" * (MAX + 1))
    assert files.instructions("cli:t") == "x" * MAX + "\n" + OVERSIZE_MARKER
    problem = files.take_problem("cli:t")
    assert problem is not None and INSTRUCTIONS_FILE in problem


def test_the_oversize_notice_is_taken_once_across_repeated_reads(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    _instructions_path(tmp_path).write_text("x" * (MAX + 1))
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is not None
    assert files.take_problem("cli:t") is None
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is None


def test_a_fixed_then_oversize_file_notifies_again(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    path = _instructions_path(tmp_path)
    path.write_text("x" * (MAX + 1))
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is not None
    path.write_text("short")
    assert files.instructions("cli:t") == "short"
    path.write_text("x" * (MAX + 1))
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is not None


def test_remove_lets_an_oversize_notice_come_again(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    _instructions_path(tmp_path).write_text("x" * (MAX + 1))
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is not None
    files.remove("cli:t")
    _instructions_path(tmp_path).write_text("x" * (MAX + 1))
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is not None


def test_a_directory_at_the_instructions_path_reads_empty_with_one_notice(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    _instructions_path(tmp_path).mkdir()
    assert files.instructions("cli:t") == ""
    problem = files.take_problem("cli:t")
    assert problem is not None and INSTRUCTIONS_FILE in problem
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is None


def test_invalid_utf8_instructions_read_empty_with_one_notice(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    _instructions_path(tmp_path).write_bytes(b"\xff\xfe\x80 not utf-8")
    assert files.instructions("cli:t") == ""
    problem = files.take_problem("cli:t")
    assert problem is not None and INSTRUCTIONS_FILE in problem
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is None


def test_a_settings_problem_and_an_instructions_problem_are_both_kept(
    tmp_path: Path,
) -> None:
    # Instructions first, then Settings.yaml loads: its problem must not
    # overwrite the instructions notice, or that notice would never come back.
    files = SessionFiles(tmp_path)
    _instructions_path(tmp_path).write_text("x" * (MAX + 1))
    (session_dir("cli:t", tmp_path) / SETTINGS_FILE).write_bytes(b"model: [unclosed")
    files.instructions("cli:t")
    assert files.model("cli:t") is None
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert SETTINGS_FILE in problem and INSTRUCTIONS_FILE in problem


def test_a_settings_problem_is_queued_once_however_often_settings_are_read(
    tmp_path: Path,
) -> None:
    (session_dir("cli:t", tmp_path)).mkdir(parents=True)
    (session_dir("cli:t", tmp_path) / SETTINGS_FILE).write_bytes(b"model: [unclosed")
    files = SessionFiles(tmp_path)
    files.model("cli:t")
    files.model("cli:t")
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert problem.count(SETTINGS_FILE) == 1
    assert files.take_problem("cli:t") is None


SEED_TEXT = "Plain text only.\n"


def test_seed_instructions_writes_the_text_and_reports_it_wrote(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    assert files.seed_instructions("imessage:+15551234567", SEED_TEXT) is True
    path = files.instructions_path("imessage:+15551234567")
    assert path.read_text(encoding="utf-8") == SEED_TEXT


def test_a_second_seed_returns_false_and_leaves_the_file_alone(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.seed_instructions("imessage:+1", SEED_TEXT)
    path = files.instructions_path("imessage:+1")
    path.write_text("the owner's own edit\n")
    assert files.seed_instructions("imessage:+1", SEED_TEXT) is False
    assert path.read_text() == "the owner's own edit\n"


def test_seed_never_overwrites_a_file_the_owner_already_wrote(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    _instructions_path(tmp_path, "imessage:+1").write_text("mine\n")
    assert files.seed_instructions("imessage:+1", SEED_TEXT) is False
    assert _instructions_path(tmp_path, "imessage:+1").read_text() == "mine\n"


def test_seed_logs_and_returns_false_when_the_thread_dir_is_a_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A file where the thread's directory should be: mkdir fails with
    # FileExistsError, which must not pass for "already seeded".
    files = SessionFiles(tmp_path)
    session_dir("imessage:+1", tmp_path).write_text("")
    with caplog.at_level(logging.WARNING):
        assert files.seed_instructions("imessage:+1", SEED_TEXT) is False
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


def test_a_symlinked_instructions_file_is_not_read(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("hunter2")
    _instructions_path(tmp_path).symlink_to(secret)
    files = SessionFiles(tmp_path)
    assert files.instructions("cli:t") == ""
    problem = files.take_problem("cli:t")
    assert problem is not None and "symlink" in problem
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is None


def _squad_file(root: Path) -> Path:
    """A squad's Instructions.md path under ``root``, its folder made."""
    path = root / "squads" / "1-x" / INSTRUCTIONS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_read_instructions_gives_the_whole_text_uncapped(tmp_path: Path) -> None:
    path = _squad_file(tmp_path)
    path.write_text("x" * (MAX + 1) + "\n")
    assert read_instructions(path) == ("x" * (MAX + 1), None)


def test_a_squad_file_is_capped_and_its_notice_queued_once(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    path = _squad_file(tmp_path)
    path.write_text("x" * (MAX + 1))
    assert files.instructions("cli:t", path) == "x" * MAX + "\n" + OVERSIZE_MARKER
    problem = files.take_problem("cli:t")
    assert problem is not None and str(path) in problem
    files.instructions("cli:t", path)
    assert files.take_problem("cli:t") is None


def test_the_session_file_and_a_squad_file_keep_separate_notice_states(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    squad = _squad_file(tmp_path)
    squad.write_text("x" * (MAX + 1))
    own = _instructions_path(tmp_path)
    own.write_text("y" * (MAX + 1))
    files.instructions("cli:t", squad)
    files.instructions("cli:t")
    problem = files.take_problem("cli:t")
    assert problem is not None and str(squad) in problem and str(own) in problem
    squad.write_text("short")
    assert files.instructions("cli:t", squad) == "short"
    squad.write_text("x" * (MAX + 1))
    files.instructions("cli:t", squad)
    assert files.take_problem("cli:t") is not None  # clean in between, so told again
    files.instructions("cli:t")
    assert files.take_problem("cli:t") is None  # the session's own is not repeated


def test_a_symlinked_squad_file_is_not_read_nor_its_target(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("hunter2")
    path = _squad_file(tmp_path)
    path.symlink_to(secret)
    files = SessionFiles(tmp_path)
    assert files.instructions("cli:t", path) == ""
    problem = files.take_problem("cli:t")
    assert problem is not None and "symlink" in problem
    assert secret.read_text() == "hunter2"


def test_a_symlinked_squad_folder_is_not_read(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / INSTRUCTIONS_FILE).write_text("hunter2")
    link = tmp_path / "squads" / "1-x"
    link.parent.mkdir(parents=True)
    link.symlink_to(elsewhere, target_is_directory=True)
    files = SessionFiles(tmp_path)
    assert files.instructions("cli:t", link / INSTRUCTIONS_FILE) == ""
    problem = files.take_problem("cli:t")
    assert problem is not None and "symlink" in problem


def test_a_symlinked_settings_file_is_not_read(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.yaml"
    target.write_text("model: opus\n")
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).symlink_to(target)
    files = SessionFiles(tmp_path)
    assert files.model("cli:t") is None
    problem = files.take_problem("cli:t")
    assert problem is not None and "symlink" in problem


@pytest.mark.timeout(10)
@pytest.mark.parametrize("name", [SETTINGS_FILE, INSTRUCTIONS_FILE])
def test_a_pipe_for_a_session_file_is_reported_not_waited_on(
    tmp_path: Path, name: str
) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    os.mkfifo(path / name)
    files = SessionFiles(tmp_path)
    assert files.model("cli:t") is None
    assert files.instructions("cli:t") == ""
    problem = files.take_problem("cli:t")
    assert problem is not None and "could not be read" in problem


def test_a_symlinked_settings_file_is_not_written(tmp_path: Path) -> None:
    target = tmp_path / "daemon-writable.txt"
    target.write_text("precious\n")
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).symlink_to(target)
    files = SessionFiles(tmp_path)
    with pytest.raises(OSError):
        files.set("cli:t", "mcp", {"shown": ["x*"]})
    assert target.read_text() == "precious\n"
    assert (path / SETTINGS_FILE).is_symlink()
    problem = files.take_problem("cli:t")
    assert problem is not None and "symlink" in problem


def test_a_set_keeps_a_hand_edit_made_since_the_file_was_cached(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    files.set("cli:t", "model", "a")
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    path.write_text("model: a\neffort: high\n")
    assert files.effort("cli:t") == "high"
    files.set("cli:t", "model", "b")
    assert yaml.safe_load(path.read_bytes()) == {"model": "b", "effort": "high"}


def test_an_oversize_settings_file_is_ignored_with_one_notice(tmp_path: Path) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    padding = "#" * SETTINGS_MAX_CHARS
    (path / SETTINGS_FILE).write_text(f"model: opus\n{padding}\n")
    files = SessionFiles(tmp_path)
    assert files.model("cli:t") is None
    problem = files.take_problem("cli:t")
    assert problem is not None and f"{SETTINGS_MAX_CHARS}-char cap" in problem
    assert files.take_problem("cli:t") is None


def _linked_folder(
    tmp_path: Path, key: str = "cli:t", *, files: bool = True
) -> tuple[Path, Path]:
    """A thread folder that is a symlink to a directory elsewhere; (root, target)."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if files:
        (elsewhere / SETTINGS_FILE).write_text("model: opus\n")
        (elsewhere / INSTRUCTIONS_FILE).write_text("Be terse.\n")
    root = tmp_path / "sessions"
    root.mkdir()
    session_dir(key, root).symlink_to(elsewhere, target_is_directory=True)
    return root, elsewhere


def test_a_symlinked_session_folder_is_not_a_turn_error(tmp_path: Path) -> None:
    root, _ = _linked_folder(tmp_path)
    assert session_dir("cli:t", root).is_symlink()
    files = SessionFiles(root)
    assert files.model("cli:t") is None
    assert files.instructions("cli:t") == ""


def test_a_symlinked_session_folder_is_never_read(tmp_path: Path) -> None:
    root, _ = _linked_folder(tmp_path)
    files = SessionFiles(root)
    assert files.model("cli:t") is None
    assert files.effort("cli:t") is None
    assert files.mcp("cli:t", "shown") == ()
    assert files.instructions("cli:t") == ""


def test_a_symlinked_session_folder_is_noticed_once(tmp_path: Path) -> None:
    root, _ = _linked_folder(tmp_path)
    files = SessionFiles(root)
    for _ in range(3):
        files.model("cli:t")
        files.instructions("cli:t")
    problem = files.take_problem("cli:t")
    assert problem is not None and "symlink" in problem
    assert files.take_problem("cli:t") is None


def test_a_symlinked_session_folder_is_never_written(tmp_path: Path) -> None:
    root, elsewhere = _linked_folder(tmp_path)
    with pytest.raises(OSError):
        SessionFiles(root).set("cli:t", "model", "sonnet")
    assert (elsewhere / SETTINGS_FILE).read_text() == "model: opus\n"


def test_seeding_never_writes_through_a_symlinked_session_folder(
    tmp_path: Path,
) -> None:
    root, elsewhere = _linked_folder(tmp_path, "imessage:+1", files=False)
    assert SessionFiles(root).seed_instructions("imessage:+1", SEED_TEXT) is False
    assert list(elsewhere.iterdir()) == []


def test_remove_unlinks_a_symlinked_session_folder_and_keeps_its_target(
    tmp_path: Path,
) -> None:
    root, elsewhere = _linked_folder(tmp_path)
    SessionFiles(root).remove("cli:t")
    assert not os.path.lexists(session_dir("cli:t", root))
    assert (elsewhere / SETTINGS_FILE).read_text() == "model: opus\n"
    assert (elsewhere / INSTRUCTIONS_FILE).read_text() == "Be terse.\n"


def test_sweep_keeps_a_symlinked_folder_whose_thread_is_live(tmp_path: Path) -> None:
    root, elsewhere = _linked_folder(tmp_path)
    assert sweep_orphans({"cli:t"}, root) == []
    assert session_dir("cli:t", root).is_symlink()
    assert (elsewhere / SETTINGS_FILE).exists()


def test_sweep_unlinks_an_orphaned_symlinked_folder_without_following_it(
    tmp_path: Path,
) -> None:
    root, elsewhere = _linked_folder(tmp_path)
    assert sweep_orphans(set(), root) == [session_dir("cli:t", root)]
    assert not os.path.lexists(session_dir("cli:t", root))
    assert (elsewhere / SETTINGS_FILE).exists()
    assert (elsewhere / INSTRUCTIONS_FILE).exists()


def test_a_pin_round_trips_and_clears(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set("web:t", "model", "opus")
    files.set("web:t", "pinned", True)
    assert SessionFiles(tmp_path).pinned("web:t")
    files.set("web:t", "pinned", None)
    assert not files.pinned("web:t")
    assert files.model("web:t") == "opus"


def test_a_bad_pin_is_ignored_with_one_problem(tmp_path: Path) -> None:
    path = session_dir("web:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_bytes(b"pinned: 'no'\n")
    files = SessionFiles(tmp_path)
    assert not files.pinned("web:t")
    problem = files.take_problem("web:t")
    assert problem is not None and "'pinned' must be true or false" in problem
    assert files.take_problem("web:t") is None


def test_auto_round_trips_and_clears(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    assert files.auto("cli:t") is None
    files.set_auto("cli:t", True)
    assert files.auto("cli:t") is True
    files.set_auto("cli:t", False)
    assert files.auto("cli:t") is False
    files.set_auto("cli:t", None)
    assert files.auto("cli:t") is None


def test_a_bad_auto_is_off_with_one_problem(tmp_path: Path) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_text("auto: sometimes\n")
    files = SessionFiles(tmp_path)
    assert files.auto("cli:t") is False
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert "'auto' must be true or false" in problem
    assert "auto mode is off for this chat until it is fixed" in problem


def test_a_failed_auto_write_is_told_to_the_owner(tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    session_dir("cli:t", tmp_path).symlink_to(tmp_path / "elsewhere")
    files = SessionFiles(tmp_path)
    with pytest.raises(OSError, match="symlink"):
        files.set_auto("cli:t", True)
    problem = files.take_problem("cli:t")
    assert problem is not None and "auto mode could not be saved" in problem


def test_a_pin_for_a_chat_with_no_folder_creates_it(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_auto("cli:t", True)
    assert files.auto("cli:t") is True
    assert (session_dir("cli:t", tmp_path) / SETTINGS_FILE).is_file()


def test_with_auto_lists_the_chats_that_have_their_own_setting(tmp_path: Path) -> None:
    for key, text in [
        ("cli:hand", "auto: true\n"),
        ("cli:panel", "pinned: true\nauto: false\n"),
        ("cli:plain", "pinned: true\n"),
        ("cli:bad", "auto: sometimes\n"),
    ]:
        path = session_dir(key, tmp_path)
        path.mkdir(parents=True)
        (path / SETTINGS_FILE).write_text(text)
    files = SessionFiles(tmp_path)
    # A bad setting is off, so the chat still has its own setting.
    assert files.with_auto() == ["cli:bad", "cli:hand", "cli:panel"]


def _write_settings(root: Path, text: str) -> Path:
    path = session_dir("cli:t", root)
    path.mkdir(parents=True, exist_ok=True)
    (path / SETTINGS_FILE).write_text(text)
    return path / SETTINGS_FILE


def test_set_tools_off_round_trips_and_clears_when_no_name_is_off(
    tmp_path: Path,
) -> None:
    SessionFiles(tmp_path).set_tools_off("cli:t", {"shell": "cli:lead"})
    assert SessionFiles(tmp_path).tools("cli:t") == {"off": {"shell": "cli:lead"}}
    files = SessionFiles(tmp_path)
    files.set_tools_off("cli:t", {})
    assert files.tools("cli:t") is None
    text = (session_dir("cli:t", tmp_path) / SETTINGS_FILE).read_text()
    assert yaml.safe_load(text) == {}


def test_set_tools_list_round_trips_and_clears(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("cli:t", ["texting"])
    assert files.tools("cli:t") == {"set": "texting"}
    files.set_tools_list("cli:t", ["texting", "research"])
    assert files.tools("cli:t") == {"set": ["texting", "research"]}
    files.set_tools_list("cli:t", [])
    assert SessionFiles(tmp_path).tools("cli:t") == {"set": []}


def test_a_chat_left_with_no_group_keeps_what_the_owner_set_itself(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("cli:t", ["texting"])
    files.set_tools("cli:t", {"shell": ["on"]})
    files.set_tools("cli:t", {"web_fetch": ["off"]})
    files.set_tools_list("cli:t", [])
    assert files.tools("cli:t") == {
        "set": [],
        "on": ["shell"],
        "off": {"web_fetch": OWNER_HOLDER},
    }


def test_set_tools_places_each_tool_afresh_in_one_write(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("cli:t", ["texting"])
    files.set_tools("cli:t", {"shell": ["on"], "web_fetch": ["on", "ask"]})
    files.set_tools("cli:t", {"shell": ["on", "ask"], "server:mail": ["off"]})
    assert files.tools("cli:t") == {
        "set": "texting",
        "on": ["web_fetch", "shell"],
        "off": {"server:mail": OWNER_HOLDER},
    }
    assert files.rules("cli:t", "ask") == ("web_fetch", "shell")
    files.set_tools("cli:t", {"shell": [], "web_fetch": [], "server:mail": []})
    assert files.tools("cli:t") == {"set": "texting"}
    assert files.rules("cli:t", "ask") == ()


def test_sending_unasked_is_an_entry_of_its_own_that_no_copy_gets(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools("cli:t", {"send_msg": ["on", "unasked"]})
    assert SessionFiles(tmp_path).tools("cli:t") == {
        "on": ["send_msg"],
        "unasked": ["send_msg"],
    }
    assert files.limits_of("cli:t") == {"tools": {"on": ["send_msg"]}}
    # What a session takes leaves the owner's entry as it is.
    files.set_tools_off("cli:t", {"shell": "cli:lead"})
    assert "unasked" in (files.tools("cli:t") or {})
    files.set_tools("cli:t", {"send_msg": ["unasked"], "shell": []})
    assert files.limits_of("cli:t") == {}
    files.set_tools("cli:t", {"send_msg": []})
    assert files.tools("cli:t") is None


def test_a_name_round_trips_clears_and_is_not_copied(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    assert files.name("cli:t") is None
    files.set("cli:t", "name", "Garden plans")
    assert SessionFiles(tmp_path).name("cli:t") == "Garden plans"
    assert files.limits_of("cli:t") == {}
    files.set("cli:t", "name", None)
    assert files.name("cli:t") is None


def test_a_bad_name_is_ignored_with_one_problem(tmp_path: Path) -> None:
    _write_settings(tmp_path, "name: [a]\n")
    files = SessionFiles(tmp_path)
    assert files.name("cli:t") is None
    problem = files.take_problem("cli:t")
    assert problem is not None and "'name'" in problem


@pytest.mark.parametrize(
    ("text", "chats", "problem"),
    [
        ("{}", None, None),
        ("permissions: {}", None, None),
        ("permissions: {chats: all}", "all", None),
        ("permissions: {chats: own}", "own", None),
        ("permissions: {chats: ALL}", "own", "own or all"),
        ("permissions: {chats: }", "own", "own or all"),
        ("permissions: {chats: [all]}", "own", "own or all"),
        ("permissions: all", "own", "mapping"),
        ("permissions: {chat: own}", None, "unknown chat"),
        ("permissions: {chats: all, network: true}", "all", "unknown network"),
        ("[not, a, mapping]", "own", "not a mapping"),
    ],
)
def test_a_chats_permissions_are_read_narrowly_when_bad(
    tmp_path: Path, text: str, chats: str | None, problem: str | None
) -> None:
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text(text)
    files = SessionFiles(tmp_path)
    assert files.permissions("cli:t").chats == chats
    told = files.take_problem("cli:t")
    assert problem is None if told is None else problem is not None and problem in told


def test_a_permission_set_writes_and_clears_only_its_own_entry(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("cli:t", ["texting"])
    files.set_permission("cli:t", "chats", "all")
    path = session_dir("cli:t", tmp_path) / SETTINGS_FILE
    assert yaml.safe_load(path.read_text())["permissions"] == {"chats": "all"}
    files.set_permission("cli:t", "chats", None)
    assert yaml.safe_load(path.read_text()) == {"tools": {"set": "texting"}}


def test_permissions_change_only_through_their_own_writer(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown setting"):
        SessionFiles(tmp_path).set("cli:t", "permissions", {"chats": "all"})


def test_a_chat_made_by_another_gets_its_narrow_scope_but_never_its_wide_one(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path)
    files.set_permission("cli:t", "chats", "own")
    assert files.limits_of("cli:t") == {"permissions": {"chats": "own"}}
    files.set_permission("cli:t", "chats", "all")
    assert files.limits_of("cli:t") == {}


def test_setting_one_permission_keeps_the_other(tmp_path: Path) -> None:
    path = _write_settings(tmp_path, "permissions: {chats: all}\n")
    files = SessionFiles(tmp_path)
    files.set_permission("cli:t", "internet", "no")
    saved = yaml.safe_load(path.read_text())
    assert saved == {"permissions": {"chats": "all", "internet": "no"}}
    files.set_permission("cli:t", "chats", None)
    assert files.permissions("cli:t") == Permissions(internet="no")


def test_a_file_that_cannot_be_used_gives_no_internet(tmp_path: Path) -> None:
    _write_settings(tmp_path, "permissions: {internet: yes}\n: ][")
    assert SessionFiles(tmp_path).permissions("cli:t") == NARROWEST


def test_a_tools_set_must_hold_names(tmp_path: Path) -> None:
    _write_settings(tmp_path, "tools: {set: ['']}\n")
    assert SessionFiles(tmp_path).tools("cli:t") is LOCKED_TOOLS


def test_a_bad_tools_value_locks_the_thread_until_it_is_fixed(tmp_path: Path) -> None:
    path = _write_settings(tmp_path, "tools: {off: 3}\n")
    files = SessionFiles(tmp_path)
    assert files.tools("cli:t") is LOCKED_TOOLS
    problem = files.take_problem("cli:t")
    assert problem is not None and "'tools'" in problem
    with pytest.raises(OSError, match="not saved, fix the file first"):
        files.set_tools_off("cli:t", {"shell": "cli:lead"})
    assert path.read_text() == "tools: {off: 3}\n"


def test_a_write_of_another_key_keeps_a_bad_tools_value(tmp_path: Path) -> None:
    path = _write_settings(tmp_path, "tools: {off: 3}\n")
    SessionFiles(tmp_path).set("cli:t", "pinned", True)
    assert yaml.safe_load(path.read_text()) == {"pinned": True, "tools": {"off": 3}}


@pytest.mark.parametrize("key", ["auto", "tools"])
def test_set_refuses_a_key_with_its_own_writer(tmp_path: Path, key: str) -> None:
    # auto and tools change only through set_auto and set_tools_off, which check.
    files = SessionFiles(tmp_path)
    with pytest.raises(ValueError):
        files.set("cli:t", key, True)
    assert files.tools("cli:t") is None and files.auto("cli:t") is None


def test_a_typo_asks_every_call_and_keeps_the_file_whole(tmp_path: Path) -> None:
    path = _write_settings(
        tmp_path, "auto: true\ntools: {off: {shell: cli:lead}}\nbogus: [\n"
    )
    files = SessionFiles(tmp_path)
    assert files.unusable("cli:t") == "not valid YAML"
    assert files.blocked("cli:t") == "not valid YAML"
    assert files.model("cli:t") is None and files.tools("cli:t") is None
    assert files.auto("cli:t") is False
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert "every call in this chat asks the owner" in problem
    assert "auto mode is off" in problem and "nothing is saved" in problem
    with pytest.raises(OSError, match="not saved, fix the file first"):
        files.set("cli:t", "pinned", True)
    assert path.read_text().endswith("bogus: [\n")


def test_an_oversize_file_asks_every_call_and_refuses_a_write(tmp_path: Path) -> None:
    padding = "#" * SETTINGS_MAX_CHARS
    text = f"model: opus\n{padding}\n"
    path = _write_settings(tmp_path, text)
    files = SessionFiles(tmp_path)
    assert files.blocked("cli:t") == f"over the {SETTINGS_MAX_CHARS}-char cap"
    with pytest.raises(OSError, match="not saved, fix the file first"):
        files.set("cli:t", "pinned", True)
    assert path.read_text() == text


def test_an_unreadable_settings_file_asks_every_call(tmp_path: Path) -> None:
    # A directory where the file should be can be neither read nor parsed.
    (session_dir("cli:t", tmp_path) / SETTINGS_FILE).mkdir(parents=True)
    files = SessionFiles(tmp_path)
    assert files.blocked("cli:t") is not None
    with pytest.raises(OSError, match="not saved, fix the file first"):
        files.set("cli:t", "pinned", True)


def test_a_missing_settings_file_is_usable_with_defaults(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    assert files.blocked("cli:t") is None and files.unusable("cli:t") is None
    assert files.auto("cli:t") is None and files.tools("cli:t") is None


def test_a_bad_ask_asks_every_call_and_says_so(tmp_path: Path) -> None:
    _write_settings(tmp_path, "ask: shell\n")
    files = SessionFiles(tmp_path)
    assert files.blocked("cli:t") == "'ask' must be a list of rule strings"
    assert files.unusable("cli:t") is None and files.rules("cli:t", "ask") == ()
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert "every call in this chat asks until it is fixed" in problem


def test_a_bad_auto_is_off_and_is_kept_on_a_write(tmp_path: Path) -> None:
    path = _write_settings(tmp_path, "auto: maybe\n")
    files = SessionFiles(tmp_path)
    assert files.auto("cli:t") is False
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert "auto mode is off for this chat until it is fixed" in problem
    files.set("cli:t", "pinned", True)
    assert yaml.safe_load(path.read_text()) == {"auto": "maybe", "pinned": True}


def test_an_empty_tools_line_is_a_bad_block_not_an_unset_one(tmp_path: Path) -> None:
    _write_settings(tmp_path, "tools:\n")
    assert SessionFiles(tmp_path).tools("cli:t") is LOCKED_TOOLS


def test_an_unquoted_rule_reads_as_the_string_it_was_meant_to_be(
    tmp_path: Path,
) -> None:
    _write_settings(tmp_path, "ask:\n  - shell: git push\n")
    files = SessionFiles(tmp_path)
    assert files.rules("cli:t", "ask") == ("shell: git push",)
    assert files.blocked("cli:t") is None


def test_a_bad_known_key_is_kept_on_a_write_of_another(tmp_path: Path) -> None:
    path = _write_settings(tmp_path, "allow: shell\n")
    SessionFiles(tmp_path).set("cli:t", "pinned", True)
    assert yaml.safe_load(path.read_text()) == {"allow": "shell", "pinned": True}


def test_a_symlinked_session_folder_asks_every_call_and_is_not_written(
    tmp_path: Path,
) -> None:
    root, _ = _linked_folder(tmp_path)
    files = SessionFiles(root)
    reason = files.blocked("cli:t")
    assert reason is not None and "symlink" in reason
    assert files.auto("cli:t") is False
    with pytest.raises(OSError, match="not saved, fix the file first"):
        files.set("cli:t", "pinned", True)


def test_the_owner_can_hold_a_tool_it_switched_off(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_off("cli:t", {"shell": "owner"})
    assert files.tools("cli:t") == {"off": {"shell": "owner"}}


def test_a_file_naming_owner_as_a_holder_keeps_its_tools(tmp_path: Path) -> None:
    _write_settings(tmp_path, "tools: {off: {shell: owner}}\n")
    assert SessionFiles(tmp_path).tools("cli:t") == {"off": {"shell": "owner"}}


@pytest.mark.parametrize(
    ("text", "read", "expected"),
    [
        ('model: ""\n', lambda f: f.model("cli:t"), None),
        ('effort: ""\n', lambda f: f.effort("cli:t"), None),
        ("pinned: 'yes'\n", lambda f: f.pinned("cli:t"), False),
        ("auto: maybe\n", lambda f: f.auto("cli:t"), False),
        ("mcp:\n  shown: 3\n", lambda f: f.mcp("cli:t", "shown"), ()),
        ("allow: shell\n", lambda f: f.rules("cli:t", "allow"), ()),
        ("tools: {off: 3}\n", lambda f: f.tools("cli:t"), LOCKED_TOOLS),
    ],
)
def test_a_bad_value_is_never_read_back_as_itself(
    tmp_path: Path, text: str, read: Callable[[SessionFiles], object], expected: object
) -> None:
    _write_settings(tmp_path, text)
    assert read(SessionFiles(tmp_path)) == expected


def test_add_rule_refuses_to_extend_a_bad_rule_list(tmp_path: Path) -> None:
    path = _write_settings(tmp_path, "allow: shell\n")
    with pytest.raises(OSError, match="not saved, fix the file first"):
        SessionFiles(tmp_path).add_rule("cli:t", "allow", "shell: git")
    assert path.read_text() == "allow: shell\n"


def test_set_mcp_refuses_to_extend_a_bad_mcp_block(tmp_path: Path) -> None:
    path = _write_settings(tmp_path, "mcp:\n  shown: 3\n")
    with pytest.raises(OSError, match="not saved, fix the file first"):
        SessionFiles(tmp_path).set_mcp("cli:t", "hidden", ("mcp_x_*",))
    assert path.read_text() == "mcp:\n  shown: 3\n"


def test_a_plain_write_replaces_a_bad_value_of_its_own_key(tmp_path: Path) -> None:
    _write_settings(tmp_path, 'model: ""\n')
    SessionFiles(tmp_path).set("cli:t", "model", "opus")
    assert SessionFiles(tmp_path).model("cli:t") == "opus"


def test_unread_lists_every_chat_whose_groups_cannot_be_told(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("web:fine", ["mine"])
    for key, text in (("web:Broken", "a: ["), ("+1", "tools: 3"), ("+2", "ask: 3")):
        files.settings_path(key).parent.mkdir()
        files.settings_path(key).write_text(text)
    files.settings_path("web:gone").parent.symlink_to(tmp_path / "nowhere")

    assert sorted(files.unread()) == ["+1", "web:Broken", "web:gone"]


def test_naming_finds_every_chat_whose_file_picks_a_list(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    files.set_tools_list("web:One Chat", ["mine"])
    files.set_tools_list("cli:two", ["basic", "mine"])
    files.set_tools_list("cli:other", ["basic"])
    files.set_auto("cli:none", True)
    for key, text in (("cli:bad", "tools: {set: mine, x: 1}"), ("cli:cut", "[")):
        folder = session_dir(key, tmp_path)
        folder.mkdir()
        (folder / SETTINGS_FILE).write_text(text)

    assert files.naming("mine") == {
        "cli:two": ["basic", "mine"],
        "web:One Chat": ["mine"],
    }
    assert SessionFiles(tmp_path / "none").naming("mine") == {}


def test_changing_a_chats_lists_keeps_what_is_on_and_off(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path)
    folder = session_dir("cli:a", tmp_path)
    folder.mkdir()
    (folder / SETTINGS_FILE).write_text(
        "tools: {set: mine, on: [shell], off: {reply: owner}}\n"
    )

    files.set_tools_list("cli:a", ["yours"])

    block = {"set": "yours", "on": ["shell"], "off": {"reply": "owner"}}
    assert files.tools("cli:a") == block

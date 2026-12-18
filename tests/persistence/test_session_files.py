"""Per-thread ``Settings.yaml``: path safety, round-trip, atomic writes, bad files."""

from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml

from chief.persistence.session_files import SETTINGS_FILE, SessionFiles, session_dir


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


def test_clearing_with_no_file_creates_no_directory(tmp_path: Path) -> None:
    SessionFiles(tmp_path).set("cli:t", "model", None)
    assert not session_dir("cli:t", tmp_path).exists()


def test_set_refuses_an_unknown_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        SessionFiles(tmp_path).set("cli:t", "bogus", "x")


def test_a_failed_write_leaves_the_old_file_and_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = SessionFiles(tmp_path)
    files.set("cli:t", "model", "a")
    path = session_dir("cli:t", tmp_path)

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("chief.config_history.os.replace", boom)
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
def test_a_malformed_mcp_block_gives_no_globs_and_one_problem(
    tmp_path: Path, block: str
) -> None:
    path = session_dir("cli:t", tmp_path)
    path.mkdir(parents=True)
    (path / SETTINGS_FILE).write_text(f"model: opus\n{block}\n")
    files = SessionFiles(tmp_path)
    assert files.mcp("cli:t", "shown") == ()
    assert files.mcp("cli:t", "hidden") == ()
    assert files.model("cli:t") == "opus"
    problem = files.take_problem("cli:t")
    assert problem is not None
    assert SETTINGS_FILE in problem and "'mcp' must map shown/hidden" in problem
    assert files.take_problem("cli:t") is None

"""File tools: full-filesystem read/grep (read-only) and write/edit (gated)."""

from collections.abc import Sequence
from pathlib import Path

import pytest

from chief.provider.base import ToolCall
from chief.tools import ToolContext, ToolRegistry, files
from chief.tools.files import Reach, is_within, register_file_tools
from chief.tools.nofollow import real_path


def make_registry(root: Path) -> ToolRegistry:
    registry = ToolRegistry()
    register_file_tools(registry, root)
    return registry


async def call(root: Path, name: str, **args: str) -> str:
    return await make_registry(root).dispatch(
        ToolCall(id="1", name=name, arguments=args)
    )


# --- read_file --------------------------------------------------------------


async def test_read_file_returns_contents(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hi there")
    assert await call(tmp_path, "read_file", path="hello.txt") == "hi there"


async def test_read_file_missing_is_error(tmp_path: Path) -> None:
    result = await call(tmp_path, "read_file", path="nope.txt")
    assert result.startswith("error: no such file")


async def test_read_file_reaches_absolute_paths(tmp_path: Path) -> None:
    # Reads broaden to the full filesystem — no repo confinement, no carve-outs.
    outside = tmp_path / "outside" / "secret.txt"
    outside.parent.mkdir()
    outside.write_text("off-repo")
    result = await call(tmp_path / "repo", "read_file", path=str(outside))
    assert result == "off-repo"


# --- write_file / edit_file -------------------------------------------------


async def test_write_file_creates_parent_dirs(tmp_path: Path) -> None:
    result = await call(tmp_path, "write_file", path="a/b/c.txt", content="deep")
    assert "wrote" in result
    assert (tmp_path / "a" / "b" / "c.txt").read_text() == "deep"


async def test_write_file_has_no_carve_outs(tmp_path: Path) -> None:
    # secrets/.git/data are writable by design — the gate is the only guard.
    for path in ("secrets/key", "data/state", ".git/hook"):
        result = await call(tmp_path, "write_file", path=path, content="x")
        assert "wrote" in result, path
        assert (tmp_path / path).read_text() == "x"


async def test_edit_file_replaces_all_occurrences(tmp_path: Path) -> None:
    (tmp_path / "f.py").write_text("a = old\nb = old\n")
    result = await call(tmp_path, "edit_file", path="f.py", old="old", new="new")
    assert "2 replacement" in result
    assert (tmp_path / "f.py").read_text() == "a = new\nb = new\n"


async def test_edit_file_missing_old_is_error(tmp_path: Path) -> None:
    (tmp_path / "f.py").write_text("nothing\n")
    result = await call(tmp_path, "edit_file", path="f.py", old="ghost", new="x")
    assert result.startswith("error: `old` not found")
    assert (tmp_path / "f.py").read_text() == "nothing\n"


async def test_edit_file_missing_file_is_error(tmp_path: Path) -> None:
    result = await call(tmp_path, "edit_file", path="nope.py", old="a", new="b")
    assert result.startswith("error: no such file")


# --- read-only classification ----------------------------------------------


async def test_only_read_tools_are_read_only(tmp_path: Path) -> None:
    by_name = {s.name: s.read_only for s in make_registry(tmp_path).specs()}
    assert by_name == {
        "read_file": True,
        "write_file": False,
        "edit_file": False,
    }


async def test_edit_file_write_failure_is_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "f.py").write_text("a = old\n")

    def refuse(target: Path, content: str) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(files, "_write", refuse)
    result = await call(tmp_path, "edit_file", path="f.py", old="old", new="new")
    assert result.startswith("error: cannot write f.py")


# --- secrets/ is unreadable ---------------------------------------------------


def _seed_secret(root: Path) -> Path:
    secret = root / "secrets" / "openrouter_api_key"
    secret.parent.mkdir(parents=True)
    secret.write_text("sk-SUPERSECRET")
    return secret


@pytest.mark.parametrize(
    "path", ["secrets/openrouter_api_key", "secrets/../secrets/openrouter_api_key"]
)
async def test_read_file_refuses_secrets(tmp_path: Path, path: str) -> None:
    _seed_secret(tmp_path)
    result = await call(tmp_path, "read_file", path=path)
    assert result.startswith("error:")
    assert "SUPERSECRET" not in result


async def test_read_file_refuses_secrets_absolute_and_via_symlink(
    tmp_path: Path,
) -> None:
    secret = _seed_secret(tmp_path)
    (tmp_path / "link").symlink_to(secret)
    for path in (str(secret), "link"):
        result = await call(tmp_path, "read_file", path=path)
        assert "SUPERSECRET" not in result


async def test_edit_file_refuses_secrets(tmp_path: Path) -> None:
    secret = _seed_secret(tmp_path)
    result = await call(
        tmp_path, "edit_file", path="secrets/openrouter_api_key", old="sk-", new="x"
    )
    assert result.startswith("error:")
    assert secret.read_text() == "sk-SUPERSECRET"


async def test_write_file_may_still_store_a_secret(tmp_path: Path) -> None:
    result = await call(tmp_path, "write_file", path="secrets/new_key", content="v")
    assert result.startswith("wrote")
    assert (tmp_path / "secrets" / "new_key").read_text() == "v"


async def test_read_file_refuses_a_hardlinked_secret(tmp_path: Path) -> None:
    secret = _seed_secret(tmp_path)
    (tmp_path / "innocent.txt").hardlink_to(secret)
    result = await call(tmp_path, "read_file", path="innocent.txt")
    assert "SUPERSECRET" not in result


async def test_read_file_refuses_secrets_in_another_case(tmp_path: Path) -> None:
    _seed_secret(tmp_path)
    if not (tmp_path / "SECRETS").exists():
        pytest.skip("filesystem is case-sensitive (macOS APFS is not)")
    result = await call(tmp_path, "read_file", path="Secrets/openrouter_api_key")
    assert "SUPERSECRET" not in result


async def test_there_is_no_grep_tool(tmp_path: Path) -> None:
    # Searching goes through the gated shell; a read-only grep was one more
    # unapproved way to read files.
    names = {spec.name for spec in make_registry(tmp_path).specs()}
    assert "grep" not in names
    assert {"read_file", "write_file", "edit_file"} <= names


async def test_blocked_dirs_are_refused_like_secrets(tmp_path: Path) -> None:
    ssh = tmp_path / "home" / ".ssh"
    ssh.mkdir(parents=True)
    (ssh / "id_ed25519").write_text("PRIVATE-KEY")
    registry = ToolRegistry()
    register_file_tools(registry, tmp_path / "repo", blocked=(ssh,))
    for args in (
        {"path": str(ssh / "id_ed25519")},
        {"path": str(ssh / "id_ed25519"), "old": "PRIVATE", "new": "x"},
    ):
        name = "read_file" if len(args) == 1 else "edit_file"
        result = await registry.dispatch(ToolCall(id="1", name=name, arguments=args))
        assert result.startswith("error:") and "PRIVATE" not in result
    assert (ssh / "id_ed25519").read_text() == "PRIVATE-KEY"


# --- is_within ----------------------------------------------------------------


def test_is_within_by_identity_and_symlink(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(root / "sub")
    assert is_within(root / "sub" / "new.txt", (root,))
    assert is_within(tmp_path / "link" / "new.txt", (root,))
    assert is_within(root, (root,))


def test_is_within_a_root_that_does_not_exist_yet(tmp_path: Path) -> None:
    assert is_within(tmp_path / "later" / "x.md", (tmp_path / "later",))


def test_is_within_outside_is_false(tmp_path: Path) -> None:
    (tmp_path / "root").mkdir()
    assert not is_within(tmp_path / "other" / "x", (tmp_path / "root",))
    assert not is_within(tmp_path / "root" / ".." / "x", (tmp_path / "root",))


async def test_read_file_refuses_a_link_swapped_in_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "secrets" / "key"
    secret.parent.mkdir()
    secret.write_text("sk-hidden")
    plain = tmp_path / "plain.txt"
    plain.write_text("harmless")
    check = files._is_hidden

    def check_then_swap(path: Path, hidden: Sequence[Path]) -> bool:
        answer = check(path, hidden)
        plain.unlink()
        plain.symlink_to(secret)
        return answer

    monkeypatch.setattr(files, "_is_hidden", check_then_swap)

    result = await call(tmp_path, "read_file", path="plain.txt")

    assert result.startswith("error: cannot read")


# --- a chat held to its own folder ------------------------------------------


async def held(root: Path, folder: Path, name: str, **args: str) -> str:
    async def reach(_context: ToolContext | None) -> Reach:
        return Reach((real_path(folder.parent) / folder.name,), False, True)

    registry = ToolRegistry()
    register_file_tools(registry, root, confine=reach, kept=("Settings.yaml",))
    call = ToolCall(id="1", name=name, arguments=args)
    return await registry.dispatch(call, ToolContext("+1999", "imessage"))


async def test_a_held_chat_reaches_only_its_own_folder(tmp_path: Path) -> None:
    folder = tmp_path / "data" / "sessions" / "chat"
    folder.mkdir(parents=True)
    (folder / "note.txt").write_text("mine")
    outside = tmp_path / "other.txt"
    outside.write_text("not yours")
    (folder / "link.txt").symlink_to(outside)

    note = str(folder / "note.txt")
    assert await held(tmp_path, folder, "read_file", path=note) == "mine"
    new = str(folder / "new.txt")
    assert "wrote" in await held(tmp_path, folder, "write_file", path=new, content="ok")
    ways = [
        "other.txt",
        str(outside),
        str(folder / "link.txt"),
        f"{folder}/../../../other.txt",
    ]
    for way in ways:
        read = await held(tmp_path, folder, "read_file", path=way)
        wrote = await held(tmp_path, folder, "write_file", path=way, content="x")
        edited = await held(tmp_path, folder, "edit_file", path=way, old="not", new="x")
        assert all(r.startswith("error:") for r in (read, wrote, edited)), way
    assert outside.read_text() == "not yours"


async def test_a_held_chat_cannot_write_its_own_settings(tmp_path: Path) -> None:
    folder = tmp_path / "chat"
    folder.mkdir()
    for path in ("Settings.yaml", "settings.YAML"):
        target = str(folder / path)
        result = await held(tmp_path, folder, "write_file", path=target, content="x")
        assert result.startswith("error:")
        assert not (folder / path).exists()


async def test_a_held_chat_whose_folder_is_a_link_reaches_nothing(
    tmp_path: Path,
) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f.txt").write_text("x")
    folder = tmp_path / "chat"
    folder.symlink_to(tmp_path / "real")
    path = str(folder / "f.txt")
    assert (await held(tmp_path, folder, "read_file", path=path)).startswith("error:")


@pytest.mark.skipif(not Path("/proc/self").exists(), reason="no /proc here")
async def test_file_tools_do_not_open_proc(tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to("/proc/self")
    for path in ("/proc/self/status", "/proc/version", "link/status"):
        assert "you may not read it" in await call(tmp_path, "read_file", path=path)
    wrote = await call(tmp_path, "write_file", path="/proc/self/comm", content="x")
    assert "you may not write it" in wrote


async def test_a_worktrees_files_may_be_named_like_a_chats_setup(
    tmp_path: Path,
) -> None:
    folder, tree = tmp_path / "chat", tmp_path / "tree"

    async def reach(_context: ToolContext | None) -> Reach:
        return Reach((folder, tree), anywhere=False, guests=True)

    registry = ToolRegistry()
    register_file_tools(registry, tmp_path, confine=reach, kept=("Settings.yaml",))
    for place, said in ((tree, "wrote"), (folder, "own setup")):
        path = str(place / "settings.yaml")
        args = {"path": path, "content": "x"}
        assert said in await registry.dispatch(ToolCall("1", "write_file", args))


async def test_a_chat_with_other_people_opens_nothing_in_a_private_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    note = vault / "note.md"
    note.write_text("VAULT-SECRET")
    plain = tmp_path / "plain.txt"
    plain.write_text("harmless")

    async def reach(_context: ToolContext | None) -> Reach:
        return Reach((tmp_path / "chat",), guests=True, private=(vault,))

    registry = ToolRegistry()
    register_file_tools(registry, tmp_path, confine=reach)

    async def said(name: str, **args: str) -> str:
        return await registry.dispatch(ToolCall("1", name, args))

    for path in ("vault/note.md", "vault/new.md"):
        for name, args in (
            ("read_file", {}),
            ("write_file", {"content": "x"}),
            ("edit_file", {"old": "VAULT", "new": "x"}),
        ):
            result = await said(name, path=path, **args)
            assert "private folder" in result, (name, path, result)
    assert note.read_text() == "VAULT-SECRET"
    assert not (vault / "new.md").exists()
    assert await said("read_file", path="plain.txt") == "harmless"

    check = Reach.refusal

    def check_then_swap(chat: Reach, target: Path) -> str | None:
        answer = check(chat, target)
        plain.unlink()
        plain.symlink_to(note)
        return answer

    monkeypatch.setattr(Reach, "refusal", check_then_swap)
    assert "VAULT-SECRET" not in await said("read_file", path="plain.txt")

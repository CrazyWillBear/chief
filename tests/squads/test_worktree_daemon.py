"""Squad worktrees in the real daemon: real shells, sandbox, git, gate and database.

Only the model and the device transports are faked.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import text

from chief.boot.app import App
from chief.persistence.session_files import SessionFiles
from chief.tools.shell.host import resolve_shell
from chief.tools.shell.sandbox import build_sandbox
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, mail_in, running
from tests.squads.test_repo_git import commit, git, make_repo
from tests.squads.test_scope_daemon import use
from tests.squads.test_squad_daemon import on_web
from tests.squads.test_squad_tool import next_card, open_cards, until, wake
from tests.subagents.test_subagents_async import AGENT_MD, SUB_PROMPT, spawn
from tests.tools.test_shell_sandbox import require_sandbox


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The instance dir, entered as the daemon enters it; the repo is outside."""
    folder = tmp_path / "inst"
    (folder / "agents").mkdir(parents=True)
    (folder / "agents" / "researcher.md").write_text(AGENT_MD)
    monkeypatch.chdir(folder)
    monkeypatch.setenv("CHIEF_HOME", str(folder))
    require_sandbox(
        build_sandbox(resolve_shell(), folder / "secrets", (), enabled=True)
    )
    return folder


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "repo")


@asynccontextmanager
async def daemon(
    instance: Path, sock_path: Path, provider: FakeProvider
) -> AsyncIterator[App]:
    async with running(
        instance,
        sock_path,
        provider,
        agents_dir=instance / "agents",
        typesafe_screen_tools=(),
    ) as (app, _, _web):
        yield app


async def make_site(app: App, repo: Path) -> None:
    """Squad ``site`` on the repo: web:lead over web:a, with web:b joining later."""
    for thread in ("web:lead", "web:a", "web:b"):
        await app.store.ensure_session(thread, "web")
    await on_web(app, "/squad new site")
    await on_web(app, "/squad add site a")
    await on_web(app, f'/squad repo site "{repo}"')
    await on_web(app, "/squad add site b")


async def test_members_edit_one_file_apart_and_across_a_restart(
    instance: Path, repo: Path, sock_path: Path
) -> None:
    trees = instance / "worktrees" / "site"
    provider = FakeProvider([])
    async with daemon(instance, sock_path, provider) as app:
        await make_site(app, repo)

        async def shell(thread: str, command: str) -> str:
            return await use(app, provider, thread, "shell", command=command)

        for name in ("a", "b"):
            assert str(trees / name) in await shell(f"web:{name}", "pwd")
            await shell(f"web:{name}", f"echo from-{name} >> f.txt")
        for name, other in (("a", "b"), ("b", "a")):
            seen = await shell(f"web:{name}", "cat f.txt")
            assert f"from-{name}" in seen and f"from-{other}" not in seen
        saved = await shell(
            "web:a", "git -c user.name=a -c user.email=a@x commit -qam mine && echo ok"
        )
        assert "ok" in saved
        # The leader's shell is not moved.
        assert str(trees) not in await shell("web:lead", "pwd")
        assert (repo / "f.txt").read_text() == "one\n"
        assert git(repo, "status", "--porcelain") == ""
        assert git(repo, "branch", "--show-current") == "main"

    provider = FakeProvider([])
    async with daemon(instance, sock_path, provider) as app:
        for name in ("a", "b"):
            seen = await use(
                app, provider, f"web:{name}", "shell", command="pwd; cat f.txt"
            )
            assert str(trees / name) in seen and f"from-{name}" in seen
        await on_web(app, "/squad rename site shop")  # a sync makes nothing new
        assert sorted(p.name for p in trees.iterdir()) == ["a", "b", "lead"]
    assert "worktrees" not in git(instance, "ls-files")


async def test_a_boot_makes_a_worktree_that_was_left_unmade(
    instance: Path, repo: Path, sock_path: Path
) -> None:
    folder = instance / "worktrees" / "site" / "b"
    async with daemon(instance, sock_path, FakeProvider([])) as app:
        await make_site(app, repo)
        git(repo, "worktree", "remove", str(folder))
        git(repo, "branch", "-D", "squad/site/b")
        async with app.engine.begin() as conn:
            gone = "DELETE FROM squad_worktrees WHERE thread_key = 'web:b'"
            await conn.execute(text(gone))
    async with daemon(instance, sock_path, FakeProvider([])):
        await until(lambda: (folder / "f.txt").exists())


async def test_a_member_writes_unasked_only_in_its_own_worktree(
    instance: Path, repo: Path, sock_path: Path
) -> None:
    trees = instance / "worktrees" / "site"
    provider = FakeProvider([])
    provider.route(
        "WRITE-ACROSS",
        [
            tool_turn("write_file", {"path": str(trees / "b/f.txt"), "content": "x"}),
            text_turn("asked"),
        ],
    )
    async with daemon(instance, sock_path, provider) as app:
        await make_site(app, repo)
        own = str(trees / "a" / "f.txt")
        wrote = await use(app, provider, "web:a", "write_file", path=own, content="v2")
        assert "wrote" in wrote and (trees / "a" / "f.txt").read_text() == "v2"
        assert open_cards(app, "web:lead") == []
        pending = wake(app, "web:a", "WRITE-ACROSS")
        await next_card(app, "web:lead")
        await pending
        assert (trees / "b" / "f.txt").read_text() == "one\n"


async def test_a_member_held_to_its_own_folder_keeps_its_worktree(
    instance: Path, repo: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    async with daemon(instance, sock_path, provider) as app:
        await make_site(app, repo)
        SessionFiles().set_permission("web:a", "files", "own")

        async def write(path: Path) -> str:
            return await use(
                app, provider, "web:a", "write_file", path=str(path), content="v2"
            )

        own = instance / "worktrees" / "site" / "a" / "f.txt"
        shared = instance / "data" / "squads"
        [folder] = shared.iterdir()
        for path in (own, folder / "note.md"):
            assert "wrote" in await write(path)
            assert path.read_text() == "v2"
        for path in (repo / "f.txt", instance / "worktrees" / "site" / "b" / "f.txt"):
            assert "file tools only reach" in await write(path)
            assert path.read_text() == "one\n"


async def test_a_leader_held_to_its_own_folder_keeps_its_worktree(
    instance: Path, repo: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    async with daemon(instance, sock_path, provider) as app:
        await make_site(app, repo)
        SessionFiles().set_permission("web:lead", "files", "own")
        trees = instance / "worktrees" / "site"
        for name, said in (("lead", "one"), ("a", "file tools only reach")):
            path = str(trees / name / "f.txt")
            assert said in await use(app, provider, "web:lead", "read_file", path=path)


async def test_a_subagent_shares_its_parents_worktree(
    instance: Path, repo: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(
        SUB_PROMPT,
        [tool_turn("shell", {"command": "echo sub > sub.txt"}), text_turn("done")],
    )
    provider.route("MEMBER-SPAWN", [spawn("SUB-GO"), *[text_turn("ok")] * 4])
    async with daemon(instance, sock_path, provider) as app:
        await make_site(app, repo)
        await wake(app, "web:a", "MEMBER-SPAWN")
        made = instance / "worktrees" / "site" / "a" / "sub.txt"
        await until(lambda: made.exists() and made.read_text() == "sub\n")


async def test_the_leader_sets_the_repo_and_hears_what_it_must_know(
    instance: Path, repo: Path, sock_path: Path
) -> None:
    (repo / "draft.txt").write_text("not committed")
    provider = FakeProvider([])
    provider.route("no longer uses its worktree", [text_turn("noted")] * 3)
    provider.route("has uncommitted changes", [text_turn("noted")] * 3)
    provider.route(
        "LEAD-GO",
        [
            tool_turn(
                "squad",
                {"action": "repo", "path": str(repo), "landing": "merge into dev"},
            ),
            *[text_turn("set")] * 3,
        ],
    )
    async with daemon(instance, sock_path, provider) as app:
        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        refused = await use(
            app, provider, "web:a", "squad", action="repo", path=str(repo)
        )
        assert "only the leader" in refused

        await wake(app, "web:lead", "LEAD-GO")

        async def told(words: str) -> str:
            async with asyncio.timeout(5):
                while True:
                    for mail in await mail_in(app, "web:lead"):
                        if words in str(mail["content"]):
                            return str(mail["content"])
                    await asyncio.sleep(0.01)

        assert str(repo) in await told("uncommitted changes")
        await wake(app, "web:lead", "next turn")  # the prompt is built per turn
        assert "How work lands: merge into dev" in str(provider.calls[-1][0]["content"])

        folder = instance / "worktrees" / "site" / "a"
        commit(folder)
        ticks = Ticks(app)
        await on_web(app, "/squad remove site a")  # the last member: the squad goes
        kept = await told("is kept")
        assert str(folder) in kept and "squad/site/a" in kept
        await ticks.wait("web:lead")
        assert (folder / "new.txt").exists()
        assert not (instance / "worktrees" / "site" / "lead").exists()

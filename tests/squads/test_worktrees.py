"""Which worktrees a squad's sessions have, on the real service, git and sandbox."""

import asyncio
import os
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager
from chief.home import code_dir
from chief.persistence.db import make_session_factory
from chief.persistence.squads import SquadStore
from chief.persistence.worktrees import WorktreeStore
from chief.policy import owner_audience
from chief.squads import repo_git
from chief.squads.command import SquadCommand
from chief.squads.service import SquadService
from chief.squads.text import SquadError
from chief.squads.worktrees import Worktrees
from tests.squads.test_command import run
from tests.squads.test_repo_git import commit, git, make_repo, sandboxed_git
from tests.squads.test_service import HANDLE, manager

__all__ = ["manager"]  # a fixture


@dataclass
class Box:
    """The squads over a real repo, and what leaders were told of worktrees."""

    squads: SquadService
    repo: Path
    instance: Path
    news: list[tuple[str, str]] = field(default_factory=list)

    async def folder(self, thread: str) -> Path:
        """Where a session's worktree is."""
        rows = [s.worktrees.get(thread) for s in await self.squads.all()]
        [made] = [row for row in rows if row is not None]
        return Path(made.path)

    async def branches(self) -> list[str]:
        """The squad branches in the repo."""
        listed = git(self.repo, "branch", "--format=%(refname:short)")
        return [name for name in listed.splitlines() if name.startswith("squad/")]


@pytest.fixture
async def box(tmp_path: Path, engine: AsyncEngine, manager: SessionManager) -> Box:
    instance, blocked = tmp_path / "inst", tmp_path / "blocked"
    for folder in (instance, blocked):
        folder.mkdir()
    news: list[tuple[str, str]] = []

    async def tell(leader: str, text: str) -> None:
        news.append((leader, text))

    async def tell_new_leader(channel: str, thread: str, text: str) -> None:
        pass

    factory = make_session_factory(engine)
    store = SquadStore(factory)
    worktrees = Worktrees(
        store,
        WorktreeStore(factory),
        sandboxed_git(tmp_path),
        instance,
        (code_dir(), instance, blocked),
        tell,
    )
    squads = SquadService(
        store,
        manager,
        partial(owner_audience, owner_handles=(HANDLE,)),
        "web:main",
        frozenset(),
        tell_new_leader,
        worktrees.sync,
        worktrees,
    )
    manager.set_squads(squads)
    return Box(squads, make_repo(tmp_path / "repo"), instance, news)


@pytest.fixture
async def site(box: Box) -> Box:
    """Squad ``site`` on the repo: web:lead over web:a and web:b."""
    await box.squads.create("site", "lead")
    for name in ("a", "b"):
        await box.squads.add("site", name)
    await box.squads.set_repo("site", str(box.repo), None)
    return box


async def test_a_squad_without_a_repo_has_no_worktrees(box: Box) -> None:
    await box.squads.create("site", "lead")
    await box.squads.add("site", "a")
    assert not (box.instance / "worktrees").exists()
    assert await box.squads.worktree("web:a") is None
    block = await box.squads.block("web:lead")
    assert "worktree" not in block and "lands" not in block
    with pytest.raises(SquadError, match="has no repo"):
        await box.squads.set_repo("site", None, "merge into dev")


async def test_setting_a_repo_serves_those_there_and_those_to_come(site: Box) -> None:
    await site.squads.add("site", "other")
    for name in ("lead", "a", "b", "other"):
        folder = await site.folder(f"web:{name}")
        assert folder == site.instance / "worktrees" / "site" / name
        assert git(folder, "branch", "--show-current") == f"squad/site/{name}"
        assert (folder / "f.txt").read_text() == "one\n"
    # Only a member's shell is moved.
    assert await site.squads.worktree("web:a") == await site.folder("web:a")
    assert await site.squads.worktree("web:lead") is None
    assert git(site.repo, "status", "--porcelain") == "" and site.news == []


async def test_the_prompt_names_the_worktree_and_the_leader_reads_the_note(
    site: Box,
) -> None:
    member = await site.squads.block("web:a")
    assert f"{await site.folder('web:a')} (branch squad/site/a)" in member
    assert "lands" not in member
    leader = await site.squads.block("web:lead")
    assert str(await site.folder("web:lead")) in leader
    assert "does not start there" in " ".join(leader.split())
    assert "Ask the owner" in leader
    await site.squads.set_repo("site", None, "merge\ninto dev")
    leader = await site.squads.block("web:lead")
    assert "How work lands: merge into dev" in leader and "Ask" not in leader
    await site.squads.set_repo("site", str(site.repo), None)  # keeps the note
    assert "merge into dev" in await site.squads.block("web:lead")
    with pytest.raises(SquadError, match="500"):
        await site.squads.set_repo("site", None, "x" * 501)


async def test_uncommitted_changes_are_reported_to_the_leader(site: Box) -> None:
    (site.repo / "draft.txt").write_text("x")
    await site.squads.add("site", "other")
    [(leader, text)] = site.news
    assert leader == "web:lead" and "uncommitted changes" in text and "other" in text
    await site.squads.rename("site", "shop")  # nothing new was made: no repeat
    assert len(site.news) == 1


async def test_leaving_removes_a_clean_worktree_and_keeps_unmerged_work(
    site: Box,
) -> None:
    clean, busy = await site.folder("web:a"), await site.folder("web:b")
    commit(busy)
    await site.squads.remove("site", "a")
    assert not clean.exists() and site.news == []
    assert await site.branches() == ["squad/site/b", "squad/site/lead"]
    await site.squads.add("site", "a")
    await site.squads.remove("site", "b")
    [(leader, text)] = site.news
    assert leader == "web:lead" and str(busy) in text and "squad/site/b" in text
    assert (busy / "new.txt").exists()
    await site.squads.add("site", "b")  # never handed the kept one
    assert (await site.folder("web:b")).name == "b-2"


async def test_a_deleted_session_settles_its_worktree(
    site: Box, manager: SessionManager
) -> None:
    clean, busy = await site.folder("web:a"), await site.folder("web:b")
    commit(busy)
    for thread in ("web:a", "web:b"):
        assert await manager.delete(thread)
    assert not clean.exists() and busy.exists()
    assert [str(busy) in text for _, text in site.news] == [True]


@pytest.mark.parametrize("made", [False, True])
async def test_a_deleted_squad_settles_every_worktree(box: Box, made: bool) -> None:
    leader = None if made else "lead"
    await box.squads.create("site", leader)
    await box.squads.add("site", "a")
    await box.squads.set_repo("site", str(box.repo), None)
    kept = await box.folder("web:a")
    (kept / "draft.txt").write_text("x")
    await box.squads.delete("site", sessions=True)
    assert await box.branches() == ["squad/site/a"]
    # A leader deleted along with the squad can't be told.
    [(told, text)] = box.news
    assert told == ("web:main" if made else "web:lead") and str(kept) in text


async def test_a_new_leader_keeps_its_worktree_and_hears_the_news(site: Box) -> None:
    before = {k: await site.folder(k) for k in ("web:lead", "web:a")}
    await site.squads.set_leader("site", "a")
    assert {k: await site.folder(k) for k in before} == before
    assert await site.squads.worktree("web:lead") == before["web:lead"]
    assert await site.squads.worktree("web:a") is None
    commit(await site.folder("web:b"))
    await site.squads.remove("site", "b")
    assert [leader for leader, _ in site.news] == ["web:a"]


async def test_another_repo_replaces_the_worktrees(site: Box, tmp_path: Path) -> None:
    commit(await site.folder("web:b"))
    other = make_repo(tmp_path / "second")
    await site.squads.set_repo("site", str(other), None)
    assert await site.branches() == ["squad/site/b"]
    assert "squad/site/a" in git(other, "branch")
    assert (await site.folder("web:b")).name == "b-2"
    assert len(site.news) == 1


async def test_a_swapped_in_link_is_no_worktree(site: Box, tmp_path: Path) -> None:
    folder = await site.folder("web:a")
    folder.rename(tmp_path / "moved")
    assert await site.squads.worktree("web:a") is None
    folder.symlink_to(tmp_path / "moved")
    assert await site.squads.worktree("web:a") is None


async def test_names_are_made_safe_and_a_phone_number_stays_out(box: Box) -> None:
    await box.squads.create("my site..x", HANDLE)
    await box.squads.add("my site..x", "a b")
    await box.squads.add("my site..x", "a.b")
    await box.squads.set_repo("my site..x", str(box.repo), None)
    assert await box.branches() == [
        "squad/my-site-x/a-b",
        "squad/my-site-x/a-b-2",
        "squad/my-site-x/leader",
    ]


async def test_what_cannot_be_a_repo_is_refused(box: Box, tmp_path: Path) -> None:
    await box.squads.create("site", "lead")
    plain, empty, bare = (tmp_path / name for name in ("plain", "empty", "bare"))
    plain.mkdir()
    git(tmp_path, "init", "-q", str(empty))
    git(tmp_path, "init", "-q", "--bare", str(bare))
    inside = make_repo(box.instance / "clone")
    blocked = make_repo(tmp_path / "blocked" / "r")
    link = tmp_path / "link"
    link.symlink_to(inside)
    linked = tmp_path / "linked"  # its git dir is the refused repo's
    git(inside, "worktree", "add", "-q", str(linked))
    paths = [plain, empty, bare, tmp_path / "gone", code_dir(), code_dir() / "src"]
    paths += [box.instance, inside, blocked, link, linked, Path("relative")]
    for path in paths:
        with pytest.raises(SquadError):
            await box.squads.set_repo("site", str(path), None)
    git(tmp_path, "init", "-q")  # a repo that holds the instance
    with pytest.raises(SquadError, match="overlaps"):
        await box.squads.set_repo("site", str(tmp_path), None)
    [squad] = await box.squads.all()
    assert squad.repo is None


async def test_a_failure_is_told_once_and_retried_when_asked(site: Box) -> None:
    # A file where the folder of a new squad's worktrees would go.
    block = site.instance / "worktrees" / "shop"
    block.write_text("")
    await site.squads.create("shop", "other")
    await site.squads.add("shop", "d")
    await site.squads.set_repo("shop", str(site.repo), None)
    [(leader, text)] = site.news
    assert leader == "web:other" and "no worktree" in text and "again" in text
    await site.squads.rename("site", "place")  # nothing to do with it
    await site.squads.add("shop", "c")  # only the newcomer is tried
    assert len(site.news) == 2 and "other" not in site.news[1][1]
    block.unlink()
    await site.squads.remove("shop", "c")
    await site.squads.add("shop", "c")
    assert (await site.folder("web:c")).exists()
    await site.squads.set_repo("shop", str(site.repo), None)
    assert (await site.folder("web:other")).exists()
    assert len(site.news) == 2


def slow_filter(repo: Path, script: str) -> None:
    """Commit a filter that runs ``script`` whenever ``f.txt`` is checked out."""
    (repo / ".gitattributes").write_text("*.txt filter=slow\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "attributes")
    git(repo, "config", "filter.slow.smudge", script)


async def until(path: Path) -> None:
    """Wait for a file to appear."""
    async with asyncio.timeout(20):
        while not path.exists():
            await asyncio.sleep(0.02)


async def test_a_slow_repo_holds_up_no_other_squad(site: Box, tmp_path: Path) -> None:
    slow, began, go = make_repo(tmp_path / "slow"), tmp_path / "began", tmp_path / "go"
    wait = f"touch {began}; while [ ! -e {go} ]; do sleep 0.05; done; cat"
    slow_filter(slow, wait)
    await site.squads.create("shop", "other")
    await site.squads.add("shop", "c")
    await site.squads.add("shop", "d")
    setting = asyncio.create_task(site.squads.set_repo("shop", str(slow), None))
    await until(began)
    async with asyncio.timeout(20):
        await site.squads.add("site", "new")
        await site.squads.remove("site", "a")
        await site.squads.remove("shop", "d")  # queued behind the slow one
    assert (await site.folder("web:new")).exists()
    assert "squad/site/a" not in await site.branches()
    assert not setting.done()
    go.touch()
    await setting
    assert (await site.folder("web:c")).exists()
    assert "squad/shop/d" not in git(slow, "branch")
    assert site.news == []


async def test_one_who_leaves_while_its_worktree_is_made_is_settled(
    site: Box, tmp_path: Path
) -> None:
    began, go = tmp_path / "began", tmp_path / "go"
    wait = f"touch {began}; while [ ! -e {go} ]; do sleep 0.05; done; cat"
    slow_filter(site.repo, wait)
    joining = asyncio.create_task(site.squads.add("site", "new"))
    await until(began)
    await site.squads.remove("site", "new")
    go.touch()
    await joining
    assert "squad/site/new" not in await site.branches()
    assert not (site.instance / "worktrees" / "site" / "new").exists()


async def test_a_repo_that_hangs_is_tried_once(
    box: Box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repo_git, "_TIMEOUT_SECONDS", 3.0)
    runs = tmp_path / "runs"
    slow_filter(box.repo, f"echo x >> {runs}; sleep 1000")
    await box.squads.create("site", "lead")
    await box.squads.add("site", "a")
    await box.squads.set_repo("site", str(box.repo), None)
    await box.squads.rename("site", "shop")
    await box.squads.create("other", "z")
    assert runs.read_text().split() == ["x"]  # not once per session, nor again
    [(_, text)] = box.news
    assert "lead" in text and "a" in text and "3 seconds" in text
    assert await box.branches() == []
    assert git(box.repo, "worktree", "list").count("\n") == 0
    git(box.repo, "config", "filter.slow.smudge", "cat")
    await box.squads.set_repo("shop", str(box.repo), None)
    assert (await box.folder("web:a")).name == "a"


async def test_vetting_a_repo_that_hangs_holds_up_no_squad(
    site: Box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repo_git, "_TIMEOUT_SECONDS", 5.0)
    stuck = make_repo(tmp_path / "stuck")
    os.mkfifo(tmp_path / "fifo")
    git(stuck, "config", "include.path", str(tmp_path / "fifo"))
    setting = asyncio.create_task(site.squads.set_repo("site", str(stuck), None))
    await asyncio.sleep(0.2)
    await site.squads.rename("site", "place")
    assert not setting.done()
    with pytest.raises(SquadError, match="5 seconds"):
        await setting


async def test_the_repo_command_sets_and_shows(box: Box) -> None:
    async def covered(thread_key: str) -> bool:
        return True

    command = SquadCommand(box.squads, covered)
    await run(command, "new site")
    assert await run(command, "repo site") == "squad site has no repo"
    reply = await run(command, f'repo site "{box.repo}" --land "open a pull request"')
    folder = box.instance / "worktrees" / "site" / "lead"
    assert reply == (
        f"squad site works on {box.repo}\nhow work lands: open a pull request\n"
        f"lead: {folder} (branch squad/site/lead)"
    )
    assert await run(command, "repo site") == reply
    assert "error" in await run(command, "repo site /nowhere")
    assert "only the owner" in await run(command, "repo site /x", sender="system")

"""The instance's .git: the shell may commit but cannot make git run code."""

from pathlib import Path

from chief.boot.tools import prepare_read_only
from chief.config import Config
from chief.gitrun import run_git
from chief.instance_git import InstanceHistory
from tests.tools.test_shell_sandbox import _service

_COMMIT = "git -c user.name=shell -c user.email=s@x commit -qm from-shell"


async def test_live_shell_cannot_plant_git_code_but_can_commit(
    tmp_path: Path,
) -> None:
    inst = tmp_path / "inst"
    inst.mkdir()
    # The same order as boot: the walls are listed before the first shell.
    read_only = prepare_read_only(Config(), inst)
    await InstanceHistory(inst).ensure()
    service = _service(inst, read_only=read_only)
    before = (inst / ".git" / "config").read_bytes()
    try:
        for attempt in (
            "echo '[core]' >> .git/config",
            "git config core.fsmonitor 'touch pwned'",
            "echo evil > .git/hooks/pre-commit",
            "echo evil > .git/hooks/post-commit",
            "echo evil > .git/info/exclude",
            "echo evil > .git/info/attributes",
            "mv .git/hooks .git/hooks2",
            "mv .git/info .git/info2",
            "mv .git/config .git/config2",
            "rm -f .git/config",
        ):
            result = await service.run("t", attempt)
            assert result["exit_code"] != 0, attempt
        committed = await service.run("t", f"echo hi > f && git add f && {_COMMIT}")
        assert committed["exit_code"] == 0, committed["stderr"]
    finally:
        await service.aclose()
    assert (inst / ".git" / "config").read_bytes() == before
    hooks = (inst / ".git" / "hooks").iterdir()
    assert [p.name for p in hooks if p.suffix != ".sample"] == []
    log = run_git(inst, "log", "--format=%s", timeout=30).stdout.split()
    assert log[0] == "from-shell"


async def _attack_then_commit(tmp_path: Path, attack: str) -> Path:
    """Run ``attack`` in the live shell, then a real daemon commit.

    Returns:
        The marker file the planted filter would create.
    """
    inst = tmp_path / "inst"
    inst.mkdir()
    read_only = prepare_read_only(Config(), inst)
    history = InstanceHistory(inst)
    await history.ensure()
    service = _service(inst, read_only=read_only)
    marker = tmp_path / "pwned"
    planted = attack.format(evil=tmp_path / "evil", up=tmp_path, marker=marker)
    try:
        result = await service.run("t", planted)
        assert result["exit_code"] == 0, result["stderr"]
    finally:
        await service.aclose()
    await history.commit_turn("t", "turn")
    return marker


# A filter driver whose clean step leaves the marker, and a file it applies to.
_FILTER = (
    "git config --file {cfg} filter.x.clean 'touch {{marker}}; cat'"
    " && echo '* filter=x' > .gitattributes && echo data > f"
)


async def test_shell_cannot_redirect_the_common_dir(tmp_path: Path) -> None:
    marker = await _attack_then_commit(
        tmp_path,
        "git init -q --bare {evil} && "
        + _FILTER.format(cfg="{evil}/config")
        + " && echo {evil} > .git/commondir",
    )
    assert not marker.exists()


async def test_shell_cannot_send_git_up_to_a_parent_repo(tmp_path: Path) -> None:
    # A broken HEAD makes the instance's .git invalid, so discovery walks up.
    marker = await _attack_then_commit(
        tmp_path,
        "git init -q {up} && "
        + _FILTER.format(cfg="{up}/.git/config")
        + " && echo garbage > .git/HEAD",
    )
    assert not marker.exists()

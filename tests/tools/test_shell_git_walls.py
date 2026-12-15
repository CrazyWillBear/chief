"""The instance's .git: the shell may commit but cannot make git run code."""

from pathlib import Path

from chief.boot.walls import prepare_read_only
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

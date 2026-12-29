"""A squad's shared folder: where it is, and whose writes it takes unasked."""

from pathlib import Path
from typing import Any

import pytest

from chief.gate_rules import CoreRules
from chief.hooks.context import SquadSeat
from chief.provider.base import ToolCall
from chief.squads.service import SquadService
from chief.squads.shared import in_shared_folder, shared_dir
from tests.squads.test_service import manager, squads, told, woken

__all__ = ["manager", "squads", "told", "woken"]  # the service fixtures

SEAT = SquadSeat("1@2026-12-27T03:37:20.000001", "site", "web:lead")


def write(path: object, tool: str = "write_file") -> ToolCall:
    """A call as the gate judges it: its path resolved."""
    call = ToolCall("1", tool, {"path": path, "content": "x"})
    return CoreRules(instance=shared_dir(SEAT.key)).pin(call)


async def test_the_folder_is_made_with_the_squad_and_outlives_a_rename_and_it(
    squads: SquadService,
) -> None:
    first = await squads.create("site", "lead")
    folder = shared_dir(first.key)
    assert folder.is_dir()
    (folder / "notes.md").write_text("kept")
    await squads.rename("site", "shop")
    [renamed] = await squads.all()
    assert shared_dir(renamed.key) == folder
    await squads.delete("shop")
    assert (folder / "notes.md").read_text() == "kept"
    second = await squads.create("site", "lead")
    assert second.id == first.id and shared_dir(second.key) != folder


async def test_a_folder_that_cannot_be_made_does_not_stop_the_squad(
    squads: SquadService,
) -> None:
    blocker = shared_dir("x").parent
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("a file in the way")
    assert (await squads.create("site", "lead")).name == "site"


def test_a_seated_session_writes_and_edits_inside_its_folder() -> None:
    folder = shared_dir(SEAT.key)
    for tool in ("write_file", "edit_file"):
        assert in_shared_folder(SEAT, write(str(folder / "a/b.md"), tool))


def test_nothing_else_is_covered() -> None:
    folder = shared_dir(SEAT.key)
    folder.mkdir(parents=True)
    other = SquadSeat("2@2026-12-27T03:37:20.000001", "shop", "web:boss")
    assert not in_shared_folder(None, write(str(folder / "a.md")))
    assert not in_shared_folder(other, write(str(folder / "a.md")))
    assert not in_shared_folder(SEAT, write(str(folder / "../a.md")))
    assert not in_shared_folder(SEAT, write(str(folder / "a.md"), "publish"))
    junk: list[Any] = [None, "", 5, "a\0b", "a.md/../../b"]
    for path in junk:
        assert not in_shared_folder(SEAT, write(path)), path


@pytest.mark.parametrize("whole", [True, False])
def test_a_planted_symlink_widens_nothing(tmp_path: Path, whole: bool) -> None:
    folder = shared_dir(SEAT.key)
    link = folder if whole else folder / "out"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path)
    assert not in_shared_folder(SEAT, write(str(link / "a.md")))

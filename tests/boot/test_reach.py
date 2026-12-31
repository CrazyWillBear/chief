"""Which folders count as a chat's own in a squad."""

from pathlib import Path
from typing import Any, cast

import pytest

from chief.agent.squad_link import NoSquads
from chief.boot.reach import file_reach
from chief.home import enter_home
from chief.hooks.context import SquadSeat
from chief.permissions import Permissions
from chief.squads.shared import shared_dir
from chief.tools import ToolContext


@pytest.mark.parametrize(
    ("channel", "cut_off", "shared"),
    [
        ("web", False, True),
        ("web", True, False),  # as the gate, which cards its writes there
        ("imessage", False, False),  # other people write there
    ],
)
async def test_the_squads_shared_folder_is_the_owners_sessions_alone(
    channel: str, cut_off: bool, shared: bool
) -> None:
    home = enter_home()
    tree = home / "worktrees" / "site" / "a"

    class Squads(NoSquads):
        def cut_off(self, thread_key: str) -> bool:
            return cut_off

        async def seat(self, thread_key: str) -> SquadSeat | None:
            return cast(SquadSeat, seat)

        async def worktree(
            self, thread_key: str, *, leading: bool = False
        ) -> Path | None:
            return tree

    class Seat:
        key = "s:1"

    seat: Any = Seat()
    reach = file_reach(
        home,
        lambda channel, thread: Permissions(files="own"),
        lambda channel, thread: channel == "web",
        Squads,
    )
    chat = await reach(ToolContext("t", channel))
    assert chat.is_own((tree / "f.txt").resolve())
    assert chat.is_own((shared_dir("s:1") / "note.md").resolve()) is shared
    assert not chat.is_own((home / "config.yaml").resolve())

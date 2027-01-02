"""The notice of chats set to a missing model."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chief.missing_models import MissingModels
from chief.told import ToldNames


class Notices:
    """A dispatcher that records no notice, and sends it, fails to, or raises."""

    def __init__(self) -> None:
        self.outcome: bool | Exception = True
        self.asked = 0

    async def post_notice(self, channel: str, thread_key: str, text: str) -> bool:
        return False

    async def send_notice(self, channel: str, thread_key: str, text: str) -> bool:
        self.asked += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _missing(tmp_path: Path, notices: Notices) -> MissingModels:
    async def list_sessions() -> list[dict[str, Any]]:
        return [{"thread": "cli:t"}]

    manager: Any = SimpleNamespace(
        list_sessions=list_sessions,
        files=SimpleNamespace(model=lambda thread: "fast", profile=lambda thread: None),
        defaults=SimpleNamespace(
            own=lambda model, thread: None,
            model="a/b",
            default="",
            profiles={"": SimpleNamespace(model="a/b")},
            profile_of=lambda profile: "",
            lost_model=lambda profile: None,
            notices=(),
        ),
    )
    dispatcher: Any = notices
    told = ToldNames(tmp_path / "told.json")
    return MissingModels(manager, dispatcher, told, ("web", "web:main"))


async def test_a_notice_that_got_nowhere_is_tried_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    notices = Notices()
    missing = _missing(tmp_path, notices)
    for outcome in (False, RuntimeError("no database"), True, True):
        notices.outcome = outcome
        await missing.tell_owner()  # never raises: a reload or boot goes on
    assert notices.asked == 3
    assert "no database" in caplog.text

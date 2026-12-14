"""The statusbar's /posture line also reports an unsandboxed shell."""

from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from chief.install.posture import Posture
from chief.web import status_routes


async def _posture(shell_problem: str | None) -> str:
    app = Starlette(routes=status_routes.build_status_routes(None, shell_problem))  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return (await c.get("/posture")).text


@pytest.fixture(autouse=True)
def _healthy_login(monkeypatch: pytest.MonkeyPatch) -> None:
    def healthy(**_: Any) -> Posture:
        return Posture(user="u", encryption="n/a", auto_login="n/a", session="n/a")

    monkeypatch.setattr(status_routes, "read_posture", healthy)


async def test_sandboxed_shell_keeps_posture_ok() -> None:
    assert await _posture(None) == "ok"


async def test_unsandboxed_shell_shows_in_posture() -> None:
    assert await _posture("no bwrap") == "shell NOT sandboxed: no bwrap"

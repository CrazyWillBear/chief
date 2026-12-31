"""Adding, changing and removing MCP servers while chief runs, with real servers.

A new connection is made beside the old one and only then takes its place, so a server
that can't start leaves everything as it was.
"""

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp import ClientSession

from chief.agent.tool_sets import ToolSets
from chief.config.schema import ToolProfile
from chief.mcpclient import manager, supervisor
from chief.mcpclient.config import ServerConfig
from chief.mcpclient.manager import McpManager
from chief.mcpclient.supervisor import _reason
from chief.persistence.session_files import SessionFiles
from chief.provider.base import ToolCall
from chief.tools import ToolRegistry

SCRIPT = """
import asyncio
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("stub")


def said(text):
    async def tool() -> str:
        return text
    return tool


for name in {tools!r}:
    mcp.tool(name=name)(said({says!r}))


@mcp.tool()
async def slow() -> str:
    await asyncio.sleep(60)
    return "late"


mcp.run()
"""


class Rig:
    """A manager with what the gate and the groups read of its servers."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.registry = ToolRegistry()
        self.server_of: dict[str, str] = {}
        self.names: set[str] = set()
        self.opt_in_tools: set[str] = set()
        self.opt_in: list[str] = []
        self.manager = McpManager(
            self.registry,
            opt_in_tools=self.opt_in_tools,
            mcp_tools=self.names,
            server_of=self.server_of,
            opt_in_servers=self.opt_in,
        )

    def config(
        self, name: str, *tools: str, says: str = "one", opt_in: bool = False
    ) -> ServerConfig:
        script = self.root / f"{name}-{says}.py"
        script.write_text(SCRIPT.format(tools=tools, says=says))
        command = (sys.executable, str(script))
        return ServerConfig(name=name, command=command, opt_in=opt_in)

    async def call(self, tool: str) -> str:
        return await self.registry.dispatch(ToolCall("1", tool, {}))

    def tools(self) -> list[str]:
        names = [spec.name for spec in self.registry.specs()]
        assert {*names} == self.names == {*self.server_of}
        return [name for name in names if not name.endswith("_slow")]


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    rig = Rig(tmp_path)
    await rig.manager.connect(rig.config("mail", "read", "send"))
    await rig.manager.connect(rig.config("cal", "list"))
    yield rig
    await rig.manager.stop()


async def test_a_prepared_server_shows_nothing_until_it_is_swapped_in(rig: Rig) -> None:
    before = rig.tools()
    new = await rig.manager.prepare(rig.config("bank", "pay"))
    assert rig.tools() == before and len(new.tools) == 2
    assert rig.manager.swap([new], []) == []
    assert rig.tools() == [*before, "mcp_bank_pay"]
    assert await rig.call("mcp_bank_pay") == "one"


async def test_a_changed_server_takes_the_place_of_the_old_one(rig: Rig) -> None:
    changed = rig.config("mail", "read", "draft", says="two", opt_in=True)
    new = await rig.manager.prepare(changed)
    assert await rig.call("mcp_mail_read") == "one"  # the old one still answers
    waiting = asyncio.create_task(rig.call("mcp_mail_slow"))
    await asyncio.sleep(0.05)

    [closing] = rig.manager.swap([new], [])

    assert await rig.call("mcp_mail_read") == "two"
    assert rig.tools() == ["mcp_cal_list", "mcp_mail_read", "mcp_mail_draft"]
    assert "not connected" in await waiting  # and not left without an answer
    await asyncio.wait([closing], timeout=5)
    assert closing.done()
    assert rig.opt_in == ["mail"]
    assert rig.opt_in_tools == {"mcp_mail_read", "mcp_mail_draft", "mcp_mail_slow"}
    assert "unknown tool" in await rig.call("mcp_mail_send")


async def test_a_removed_server_says_so_and_can_come_back(rig: Rig) -> None:
    rig.manager.swap([], ["mail"])
    assert rig.tools() == ["mcp_cal_list"]
    said = await rig.call("mcp_mail_send")
    assert "'mail' was removed" in said
    assert await rig.call("mcp_cal_list") == "one"

    rig.manager.swap([await rig.manager.prepare(rig.config("mail", "read"))], [])
    assert await rig.call("mcp_mail_read") == "one"
    assert "unknown tool" in await rig.call("mcp_mail_send")


async def test_a_server_that_cannot_start_changes_nothing(rig: Rig) -> None:
    before = rig.tools()
    broken = ServerConfig(
        name="mail", command=(sys.executable, "-c", "raise SystemExit")
    )
    with pytest.raises(RuntimeError, match="mail"):
        await rig.manager.prepare(broken)
    assert rig.tools() == before and await rig.call("mcp_mail_read") == "one"
    assert rig.manager.failed == {}  # the one that runs did not fail


async def test_one_that_failed_at_start_is_remembered_until_it_is_there(
    rig: Rig,
) -> None:
    broken = ServerConfig(
        name="bank", command=(sys.executable, "-c", "raise SystemExit")
    )
    with pytest.raises(RuntimeError):
        await rig.manager.connect(broken)
    assert "failed to start" in rig.manager.failed["bank"]
    rig.manager.swap([await rig.manager.prepare(rig.config("bank", "pay"))], [])
    assert rig.manager.failed == {}
    with pytest.raises(RuntimeError):
        await rig.manager.connect(ServerConfig(name="gone", command=broken.command))
    rig.manager.swap([], ["gone"])
    assert rig.manager.failed == {}


async def test_a_prepared_server_that_is_not_wanted_after_all_ends(rig: Rig) -> None:
    before = rig.tools()
    new = await rig.manager.prepare(rig.config("mail", "read", says="two"))
    await rig.manager.discard(new)
    assert new.task.done() and rig.tools() == before
    assert await rig.call("mcp_mail_read") == "one"


async def test_stopping_also_ends_a_server_that_was_only_prepared(rig: Rig) -> None:
    new = await rig.manager.prepare(rig.config("bank", "pay"))
    await rig.manager.stop()
    assert new.task.done()


async def test_a_tools_name_stays_with_the_server_that_has_it(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """``mcp_mail_box_open`` may be mail's ``box_open`` or mail_box's ``open``."""
    rig.manager.swap([await rig.manager.prepare(rig.config("mail", "box_open"))], [])
    new = await rig.manager.prepare(rig.config("mail_box", "open", "shut", says="two"))
    rig.manager.swap([new], [])
    assert "another server has the name: mcp_mail_box_open" in caplog.text
    assert await rig.call("mcp_mail_box_open") == "one"
    assert await rig.call("mcp_mail_box_shut") == "two"
    # Nor does a reconnect take it, as an "always" may be saved for it.
    new.take(new.config, SimpleNamespace(tools=[_listed("open")]))
    assert await rig.call("mcp_mail_box_open") == "one"
    # With the other one gone in the same step, it is free.
    again = await rig.manager.prepare(rig.config("mail_box", "open", says="two"))
    rig.manager.swap([again], ["mail"])
    assert await rig.call("mcp_mail_box_open") == "two"
    assert rig.server_of["mcp_mail_box_open"] == "mail_box"


def _listed(name: str, schema: object = None) -> SimpleNamespace:
    return SimpleNamespace(name=name, description="", inputSchema=schema or {})


async def test_a_server_that_lists_a_bad_tool_is_never_prepared(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = rig.tools()
    bad = SimpleNamespace(tools=[_listed("read", {"properties": True})])
    monkeypatch.setattr(ClientSession, "list_tools", AsyncMock(return_value=bad))
    config = replace(rig.config("mail", "read"), session_context=True)
    with pytest.raises(RuntimeError, match="mail"):
        await rig.manager.prepare(config)
    assert rig.tools() == before and await rig.call("mcp_mail_read") == "one"


@pytest.mark.parametrize("mail_first", [True, False], ids=["holder", "newcomer"])
async def test_a_changed_server_keeps_the_names_it_had_in_any_order(
    rig: Rig, mail_first: bool
) -> None:
    rig.manager.swap([await rig.manager.prepare(rig.config("mail", "box_open"))], [])
    mail = await rig.manager.prepare(rig.config("mail", "box_open", says="two"))
    other = await rig.manager.prepare(rig.config("mail_box", "open", says="other"))
    rig.manager.swap([mail, other] if mail_first else [other, mail], [])
    assert await rig.call("mcp_mail_box_open") == "two"


async def test_a_freed_name_goes_to_the_running_server_that_lists_it_too(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.manager.swap([await rig.manager.prepare(rig.config("mail", "box_open"))], [])
    other = await rig.manager.prepare(rig.config("mail_box", "open", says="two"))
    rig.manager.swap([other], [])
    rig.manager.swap([], ["cal"])  # it is looked at again, and not warned of again
    assert caplog.text.count("another server has the name") == 1
    rig.manager.swap([], ["mail"])
    assert await rig.call("mcp_mail_box_open") == "two"
    assert rig.server_of["mcp_mail_box_open"] == "mail_box"
    assert "mcp_mail_box_open" in rig.tools()


async def test_a_reconnect_drops_the_tools_the_server_no_longer_lists(
    rig: Rig,
) -> None:
    mail = await rig.manager.prepare(rig.config("mail", "box_open", "read"))
    rig.manager.swap([mail], [])
    mail.take(mail.config, SimpleNamespace(tools=[_listed("read")]))
    assert rig.tools() == ["mcp_cal_list", "mcp_mail_read"]
    assert rig.opt_in_tools == set()
    other = await rig.manager.prepare(rig.config("mail_box", "open", says="two"))
    rig.manager.swap([other], [])
    assert await rig.call("mcp_mail_box_open") == "two"


async def test_the_groups_follow_which_servers_are_opt_in(
    rig: Rig, tmp_path: Path
) -> None:
    groups = {"mail": ToolProfile(("server:mail",))}
    sets = ToolSets(SessionFiles(tmp_path), groups, rig.server_of, opt_in=rig.opt_in)
    assert sets.all_of(["full"], "mail")
    changed = await rig.manager.prepare(rig.config("mail", "read", opt_in=True))
    rig.manager.swap([changed], [])
    assert sets.is_opt_in("mcp_mail_read") and not sets.all_of(["full"], "mail")
    rig.manager.swap([], ["mail"])
    assert rig.opt_in == [] and rig.opt_in_tools == set()
    assert sets.all_of(["full"], "mail")


async def test_a_stop_ends_a_server_still_starting_and_nothing_starts_after(
    rig: Rig,
) -> None:
    hangs = ServerConfig(
        name="slowpoke", command=(sys.executable, "-c", "import time; time.sleep(60)")
    )
    preparing = asyncio.create_task(rig.manager.prepare(hangs))
    await asyncio.sleep(0.2)
    await rig.manager.stop()
    with pytest.raises(RuntimeError, match="stopped"):
        await asyncio.wait_for(preparing, 5)
    with pytest.raises(RuntimeError, match="stopping"):
        await rig.manager.prepare(rig.config("bank", "pay"))


def test_why_a_server_did_not_start_carries_no_secret() -> None:
    config = ServerConfig(
        name="a", url="https://x", headers={"Authorization": "Bearer tok-123456"}
    )
    error = ValueError(
        "refused Bearer tok-123456 at https://me:pw@host/mcp?key=abc123 tok-123456"
    )
    why = _reason(config, ExceptionGroup("g", [error]))
    assert why.startswith("ValueError: refused … at https://…@host/mcp?key=…")
    assert "123456" not in why and "abc123" not in why


async def test_boot_is_done_connecting_only_after_the_last_server(rig: Rig) -> None:
    assert not rig.manager.booted
    broken = ServerConfig(name="gone", command=("no-such-program-here",))
    await rig.manager.connect_boot([broken, rig.config("bank", "pay")])
    assert rig.manager.booted and "mcp_bank_pay" in rig.names


async def test_a_prepared_server_that_will_not_end_is_left_behind(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = await rig.manager.prepare(rig.config("bank", "pay"))
    real, over = server.task, asyncio.Event()

    async def stubborn() -> None:
        while not over.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await over.wait()

    server.task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    monkeypatch.setattr(manager, "CLOSE_SECONDS", 0.1)
    await asyncio.wait_for(rig.manager.discard(server), 5)
    over.set()
    real.cancel()


async def test_a_failed_start_logs_no_password(
    rig: Rig, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "http://me:hunter2@127.0.0.1:1/mcp?key=abc123"
    refused = AsyncMock(side_effect=ValueError(f"cannot reach {url}"))
    monkeypatch.setattr(supervisor, "open_session", refused)
    with pytest.raises(RuntimeError) as failed:
        await rig.manager.prepare(ServerConfig(name="a", url=url, timeout=5))
    for text in (str(failed.value), caplog.text):
        assert "hunter2" not in text and "abc123" not in text


async def test_a_cancel_swallowed_by_a_teardown_still_ends_the_supervisor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served: list[int] = []

    async def serve(*_: object) -> None:
        served.append(1)
        if len(served) > 1:
            await asyncio.Event().wait()
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(1)

    link = supervisor.Supervisor(ServerConfig(name="a"), lambda *_: 0)
    monkeypatch.setattr(link, "_serve_once", serve)
    ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(link.supervise(ready))
    done, _ = await asyncio.wait({task}, timeout=5)
    assert done and task.cancelled() and served == [1]


async def test_a_stop_does_not_wait_for_a_connection_that_will_not_end(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    over = asyncio.Event()

    async def stubborn() -> None:
        while not over.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await over.wait()

    stuck = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    rig.manager._tasks.add(stuck)
    monkeypatch.setattr(manager, "CLOSE_SECONDS", 0.1)
    stopping = asyncio.create_task(rig.manager.stop())
    done, _ = await asyncio.wait({stopping}, timeout=5)
    over.set()
    await asyncio.gather(stuck, stopping, return_exceptions=True)
    assert done

"""``reload`` and ``/reload`` in the booted daemon, with real MCP servers.

The instance is a folder of its own with a real config.yaml, and the server scripts are
outside it, as installed programs are.
"""

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml

from chief.adapters.base import Message
from chief.boot.app import App
from chief.config import load_config
from chief.home import code_dir
from chief.mcpclient.manager import McpManager
from chief.provider.base import ToolCall
from chief.reload import reloader
from chief.reload.reloader import Reloader, reload_command
from chief.web.adapter import WebAdapter
from tests.boot.browser import PASSWORD, free_port, wait_served
from tests.boot.test_app import boot, send_frame, shutdown
from tests.fakes import CapturingAdapter, FakeProvider, Turn, text_turn, tool_turn
from tests.mcpclient.test_swap import SCRIPT


class Box:
    """One instance, its config.yaml, and the daemon running on it."""

    def __init__(self, tmp_path: Path, sock: Path) -> None:
        self.instance = tmp_path / "instance"
        self.outside = tmp_path / "outside"
        for folder in (self.instance, self.outside):
            folder.mkdir()
        self.sock = sock
        self.app: App
        self.provider = FakeProvider([])
        self._streams: Any = None

    def server(self, name: str, *tools: str, says: str = "one") -> dict[str, Any]:
        script = self.outside / f"{name}-{says}.py"
        script.write_text(SCRIPT.format(tools=tools, says=says))
        return {"command": [sys.executable, str(script)]}

    def write(self, servers: dict[str, Any], **more: Any) -> None:
        settings = {
            "models": {"default": "test-model"},
            "classifiers_dir": str(code_dir() / "core-classifiers"),
            "db_path": str(self.instance / "data/chief.db"),
            "socket_path": str(self.sock),
            "typesafe": {"screen_tools": ["nothing"]},
            "mcp_servers": servers,
            **more,
        }
        (self.instance / "config.yaml").write_text(yaml.safe_dump(settings))

    async def start(self, *script: Turn, built: bool = False) -> None:
        """Boot; ``built`` takes the provider the config builds, not the fake."""
        self.provider = FakeProvider(list(script))
        provider = None if built else self.provider
        self.app, self._streams = await boot(load_config(), provider)

    async def stop(self) -> None:
        if self._streams is not None:
            await shutdown(self.app, self._streams)

    def send(self, text: str, thread: str = "t1") -> None:
        send_frame(self._streams, text, thread)

    async def read(self, containing: str) -> str:
        """The next message that says ``containing``; others are passed over."""
        while True:
            line = await asyncio.wait_for(self._streams[0].readline(), timeout=10)
            assert line, "connection closed early"
            text = str(json.loads(line).get("text", ""))
            if containing in text:
                return text

    async def card(self) -> tuple[str, str]:
        """The next reload card, and its number."""
        text = await self.read("reload config.yaml?")
        number = re.search(r"\(#(\d+)\)", text)
        assert number is not None
        return text, number[1]

    async def reload(self) -> str:
        """``/reload``, approved; returns what it then says."""
        self.send("/reload")
        self.send(f"yes {(await self.card())[1]}")
        return await self.read("[chief] Reload:")

    def tools(self) -> set[str]:
        specs = self.app.mcp_manager._registry.specs()
        names = {s.name for s in specs if s.name.startswith("mcp_")}
        return {name for name in names if not name.endswith("_slow")}

    async def call(self, tool: str) -> str:
        return await self.app.mcp_manager._registry.dispatch(ToolCall("1", tool, {}))


@pytest.fixture
async def box(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Box]:
    box = Box(tmp_path, sock_path)
    monkeypatch.chdir(box.instance)
    yield box
    await box.stop()


async def test_servers_are_added_changed_and_removed(box: Box) -> None:
    mail = box.server("mail", "read", "send")
    box.write({"mail": mail})
    await box.start()
    assert box.tools() == {"mcp_mail_read", "mcp_mail_send"}

    box.write(
        {
            "mail": box.server("mail", "read", says="two"),
            "cal": box.server("cal", "list"),
        }
    )
    box.send("/reload")
    card, number = await box.card()
    assert 'change MCP server "mail" (command)' in card
    assert 'it offers now: "mail" (3 tools: "mcp_mail_read"' in card
    assert 'add MCP server "cal"' in card and "once it connects" in card
    assert await box.call("mcp_mail_read") == "one"  # nothing before the yes
    box.send(f"yes {number}")
    said = await box.read("[chief] Reload:")
    assert "changed mail (2 tools" in said and "added cal (2 tools" in said
    assert await box.call("mcp_mail_read") == "two"
    assert box.tools() == {"mcp_mail_read", "mcp_cal_list"}

    box.write({"cal": box.server("cal", "list")})
    said = await box.reload()
    assert 'removed "mail"' in said and box.tools() == {"mcp_cal_list"}
    assert "was removed" in await box.call("mcp_mail_read")

    box.send("/reload")
    assert "Nothing to reload" in await box.read("Nothing")


async def test_a_no_changes_nothing(box: Box) -> None:
    box.write({})
    await box.start()
    box.write({"mail": box.server("mail", "read")})
    box.send("/reload")
    box.send(f"no {(await box.card())[1]}")
    assert "the owner said no" in await box.read("[chief] Reload:")
    assert box.tools() == set()
    await box.reload()  # asked again: a no is not remembered
    assert box.tools() == {"mcp_mail_read"}


async def test_one_new_server_that_fails_changes_nothing_and_says_why(
    box: Box,
) -> None:
    box.write({})
    await box.start()
    box.write(
        {
            "mail": box.server("mail", "read"),
            "bank": {"command": ["no-such-program-here"]},
        }
    )
    said = await box.reload()
    assert "nothing changed: mcp_servers.bank did not start: " in said
    assert "the daemon log says why" in said and "no-such-program-here" not in said
    assert box.tools() == set() and box.app.mcp_manager.failed == {}


async def test_a_server_that_failed_at_boot_is_tried_again_without_a_card(
    box: Box,
) -> None:
    script = box.outside / "late.py"
    box.write({"late": {"command": [sys.executable, str(script)]}})
    await box.start()
    assert "late" in box.app.mcp_manager.failed
    box.send("/reload")  # it fails again
    assert "mcp_servers.late did not start: " in await box.read("[chief] Reload:")
    script.write_text(SCRIPT.format(tools=("ping",), says="pong"))
    box.send("/reload")
    assert "up again: late" in await box.read("[chief] Reload:")
    assert await box.call("mcp_late_ping") == "pong"


async def test_the_tool_answers_now_and_the_result_wakes_the_chat(box: Box) -> None:
    box.write({})
    await box.start(
        tool_turn("reload", {}), text_turn("asked"), text_turn("it is there")
    )
    box.write({"mail": box.server("mail", "read")})
    box.send("add it")
    _, number = await box.card()
    await box.read("asked")
    box.send(f"yes {number}")
    assert await box.read("it is there")
    woken = str(box.provider.calls[-1])
    assert "[chief] Reload: Reloaded config.yaml." in woken
    assert "mcp_mail_read" in {s.name for s in box.provider.tool_specs[-1]}


async def test_one_reload_at_a_time_and_a_changed_file_is_asked_about_again(
    box: Box,
) -> None:
    box.write({})
    await box.start()
    box.write({"mail": box.server("mail", "read")})
    box.send("/reload")
    _, first = await box.card()
    box.send("/reload", thread="t2")
    assert "already under way" in await box.read("already under way")

    box.write({"cal": box.server("cal", "list")})
    box.send(f"yes {first}")
    await box.read("changed since the card")
    card, second = await box.card()
    assert '"cal"' in card and '"mail"' not in card and box.tools() == set()
    box.send(f"yes {second}")
    await box.read("[chief] Reload:")
    assert box.tools() == {"mcp_cal_list"}


async def test_a_broken_config_changes_nothing(box: Box) -> None:
    box.write({})
    await box.start()
    (box.instance / "config.yaml").write_text("mcp_servers: [")
    box.send("/reload")
    assert "config.yaml is invalid" in await box.read("error:")
    box.write({"mail": {"command": ["x"], "timeout": "soon"}})
    box.send("/reload")
    assert '"mail" can\'t be read' in await box.read("error:")


async def test_a_changed_secret_counts_as_a_changed_server(box: Box) -> None:
    (box.instance / "secrets").mkdir()
    secret = box.instance / "secrets/token"
    secret.write_text("first-value")
    entry = {"url": "http://127.0.0.1:9/mcp", "headers": {"A": "${secret:token}"}}
    box.write({"api": entry})
    await box.start()
    secret.write_text("second-value")
    box.send("/reload")
    card, number = await box.card()
    assert 'change MCP server "api" (headers)' in card
    assert "first-value" not in card and "second-value" not in card
    box.send(f"no {number}")


async def test_the_gates_lists_apply_and_other_keys_wait_for_a_restart(
    box: Box,
) -> None:
    mail = box.server("mail", "read")
    box.write({"mail": mail})
    await box.start(
        tool_turn("mcp_mail_read", {}),
        tool_turn("shell", {"command": "true"}),
        text_turn("done"),
    )
    box.write(
        {"mail": mail},
        gate={"approved": ["mcp_mail_read"], "never": ["shell"], "always_ask": ["x"]},
        hooks={"timeout_seconds": 9},
    )
    box.send("/reload")
    card, number = await box.card()
    assert 'gate.approved adds "mcp_mail_read": it runs without asking' in card
    assert 'gate.never adds "shell": it can never run' in card
    assert "needs a restart: hooks.timeout_seconds" in card
    box.send(f"yes {number}")
    said = await box.read("[chief] Reload:")
    assert "needs a restart: hooks.timeout_seconds" in said
    box.send("go")
    await box.read("done")  # the read ran with no card, and the shell was refused
    results = str(box.provider.calls[-1])
    assert "'one'" in results and "never" in results
    assert box.app.cards.approvals.open_cards() == []
    box.send("/reload")
    assert "needs a restart: hooks.timeout_seconds" in await box.read(
        "Nothing to reload"
    )


async def _save_on_the_classifiers_tab(port: int) -> None:
    """Pick a judge, and a model for one classifier, and save them as the page does."""
    base = f"http://127.0.0.1:{port}"
    await wait_served(base)
    async with httpx.AsyncClient(base_url=base) as page:
        signed = await page.post("/login", data={"password": PASSWORD})
        page.cookies.update(signed.cookies)
        state = (await page.get("/classifiers")).json()
        row = next(r for r in state["classifiers"] if r["file"] == "wake-judge.md")
        draft = {
            "config_version": state["config_version"],
            "judge": "test-model",
            "classifiers": {
                "wake-judge.md": {"version": row["version"], "model": "test-model"}
            },
        }
        asked = await page.post("/classifiers/save", json=draft)
        if asked.text:  # weaker than before, which the owner agrees to
            agreed = {**draft, "agreed": asked.text}
            asked = await page.post("/classifiers/save", json=agreed)
        assert (asked.status_code, asked.text) == (200, "")


@pytest.mark.parametrize("edited_by_hand", [False, True])
async def test_what_the_classifiers_tab_applied_needs_no_restart(
    box: Box, monkeypatch: pytest.MonkeyPatch, edited_by_hand: bool
) -> None:
    """A ``downgrade`` model the save only read along is still to be applied."""
    port = free_port()
    monkeypatch.setenv("CHIEF_WEB_PASSWORD", PASSWORD)
    box.write({}, web_port=port)
    await box.start()
    if edited_by_hand:
        path = box.instance / "config.yaml"
        settings = yaml.safe_load(path.read_text())
        settings["models"]["downgrade"] = "test-model"
        path.write_text(yaml.safe_dump(settings))
    await _save_on_the_classifiers_tab(port)
    saved = yaml.safe_load((box.instance / "config.yaml").read_text())
    assert saved["classifiers"] == {"wake-judge": {"model": "test-model"}}
    box.send("/reload")
    if edited_by_hand:
        said, _ = await box.card()
        assert 'models."downgrade": unset -> "test-model"' in said
    else:
        said = await box.read("Nothing to reload")
        assert "models" not in said
    assert "classifiers" not in said


async def test_a_call_in_flight_finishes_before_the_change(box: Box) -> None:
    mail = box.server("mail", "read")
    box.write({"mail": mail}, gate={"approved": ["*"]})
    await box.start(tool_turn("mcp_mail_slow", {}), text_turn("done"))
    box.app.restart._drain_timeout = 0.3  # type: ignore[union-attr]
    box.send("go", thread="busy")
    await box.read("mcp_mail_slow")
    box.write({}, gate={"approved": ["*"]})
    said = await box.reload()
    assert "nothing changed: a turn or a call was still running" in said
    assert box.tools() == {"mcp_mail_read"}


async def test_a_waiting_card_for_a_changed_servers_tool_is_withdrawn(
    box: Box,
) -> None:
    box.write({"mail": box.server("mail", "read")})
    await box.start(
        tool_turn("mcp_mail_read", {}), text_turn("waiting"), text_turn("told")
    )
    app = box.app
    app.dispatcher.register(CapturingAdapter("web"))
    await app.dispatcher.handle(Message("web", "owner", "web:a", "read"))
    await asyncio.wait_for(_card_open(app), 10)
    box.write({"mail": box.server("mail", "read", says="two")})
    said = await box.reload()
    assert "1 waiting card(s) withdrawn" in said
    assert app.cards.approvals.open_cards() == []


async def _card_open(app: App) -> None:
    while not app.cards.approvals.open_cards():
        await asyncio.sleep(0.05)


async def test_a_server_inside_the_instance_waits_for_a_restart(box: Box) -> None:
    box.write({})
    await box.start()
    (box.instance / "tool.py").write_text("")
    box.write(
        {
            "here": {"command": [sys.executable, "tool.py"]},
            "later": {"command": [sys.executable, "servers/not-yet.py"]},
        }
    )
    box.send("/reload")
    said = await box.read("Nothing to reload")
    assert "mcp_servers.here" in said and "mcp_servers.later" in said


async def test_a_restart_asked_meanwhile_wins(box: Box) -> None:
    box.write({})
    await box.start()
    box.write({"mail": box.server("mail", "read")})
    box.send("/reload")
    _, number = await box.card()
    restart = box.app.restart
    assert restart is not None
    with restart.outside_turn():  # keeps the restart from firing
        restart.request()
        box.send(f"yes {number}")
        assert "restarting" in await box.read("nothing changed")
        restart.close()
    assert box.tools() == set()


async def test_only_the_owner_reloads() -> None:
    handler = reload_command(cast(Reloader, None))  # refused before it is used
    said = await handler("", Message("web", "stranger", "web:x", "/reload"))
    assert "only the owner" in said


async def test_the_injection_screen_follows_the_new_list(box: Box) -> None:
    mail = box.server("mail", "read")
    box.write({"mail": mail}, gate={"approved": ["*"]})
    await box.start(
        tool_turn("mcp_mail_read", {}), text_turn("INJECTION"), text_turn("done")
    )
    box.write(
        {"mail": mail}, gate={"approved": ["*"]}, typesafe={"screen_tools": ["mcp_*"]}
    )
    assert "typesafe.screen_tools adds" in await _reload_card_then_yes(box)
    box.send("go")
    await box.read("done")
    assert "injection screen" in str(box.provider.calls[-1])


async def _reload_card_then_yes(box: Box) -> str:
    box.send("/reload")
    card, number = await box.card()
    box.send(f"yes {number}")
    await box.read("[chief] Reload:")
    return card


async def test_a_tool_that_may_no_longer_run_loses_its_waiting_card(box: Box) -> None:
    mail = box.server("mail", "read")
    box.write({"mail": mail})
    await box.start(
        tool_turn("mcp_mail_read", {}), text_turn("waiting"), text_turn("told")
    )
    box.app.dispatcher.register(CapturingAdapter("web"))
    await box.app.dispatcher.handle(Message("web", "owner", "web:a", "read"))
    await asyncio.wait_for(_card_open(box.app), 10)
    box.write({"mail": mail}, gate={"never": ["mcp_mail_read"]})
    assert "1 waiting card(s) withdrawn" in await box.reload()


async def test_new_servers_that_are_not_swapped_in_are_ended(box: Box) -> None:
    box.write({}, gate={"approved": ["*"]})
    await box.start(tool_turn("shell", {"command": "sleep 60"}), text_turn("done"))
    box.app.restart._drain_timeout = 0.3  # type: ignore[union-attr]
    box.send("go", thread="busy")
    await box.read("shell")
    box.write({"mail": box.server("mail", "read")}, gate={"approved": ["*"]})
    assert "still running" in await box.reload()
    assert box.app.mcp_manager._tasks == set()


async def test_a_card_open_at_a_shutdown_is_kept_for_the_next_start(box: Box) -> None:
    box.write({})
    await box.start()
    box.write({"mail": box.server("mail", "read")})
    box.send("/reload")
    await box.card()
    await box.stop()
    await box.start()
    assert len(await box.app.open_cards.left_open()) == 1


async def test_a_script_written_after_boot_is_not_run_by_a_retry(box: Box) -> None:
    box.write({"late": {"command": [sys.executable, "late.py"]}})
    await box.start()
    (box.instance / "late.py").write_text(SCRIPT.format(tools=("ping",), says="pong"))
    box.send("/reload")
    assert "mcp_servers.late" in await box.read("Nothing to reload")
    assert box.tools() == set()


async def test_a_server_that_moved_into_the_instance_while_asked_is_not_run(
    box: Box,
) -> None:
    link = box.instance / "link"
    link.symlink_to(box.outside)
    box.write({})
    await box.start()
    box.write({"late": {"command": [sys.executable, "link/tool.py"]}})
    box.send("/reload")
    _, number = await box.card()
    link.unlink()
    link.mkdir()
    (link / "tool.py").write_text(SCRIPT.format(tools=("ping",), says="pong"))
    box.send(f"yes {number}")
    assert "only starts with a restart" in await box.read("nothing changed")
    assert box.tools() == set()


async def test_no_reload_while_boot_is_still_connecting(box: Box) -> None:
    box.write({})
    await box.start()
    assert box.app.mcp_manager.booted
    box.app.mcp_manager.booted = False
    box.send("/reload")
    assert "still connecting" in await box.read("Nothing changed")


async def test_an_unexpected_error_is_named_and_not_quoted(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.write({})
    await box.start()

    def broken(*_: object) -> None:
        raise RuntimeError("sentinel")

    monkeypatch.setattr("chief.reload.reloader.compare", broken)
    box.send("/reload")
    said = await box.read("Nothing changed")
    assert "RuntimeError" in said
    assert "sentinel" not in said


async def test_a_config_put_back_leaves_nothing_to_apply_and_says_so(box: Box) -> None:
    box.write({})
    await box.start()
    box.write({"mail": box.server("mail", "read")})
    box.send("/reload")
    _, number = await box.card()
    box.write({})
    box.send(f"yes {number}")
    assert await box.read("nothing left to apply")


async def test_an_old_connection_that_will_not_end_holds_nothing_up(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    swap, over = McpManager.swap, asyncio.Event()

    def stuck(self: McpManager, *args: Any) -> list[asyncio.Task[Any]]:
        return [*swap(self, *args), asyncio.create_task(over.wait())]

    monkeypatch.setattr(McpManager, "swap", stuck)
    monkeypatch.setattr(reloader, "CLOSE_SECONDS", 0.1)
    box.write({})
    await box.start()
    box.write({"mail": box.server("mail", "read")})
    await box.reload()
    box.write({})
    assert 'removed "mail"' in await box.reload()
    over.set()


async def test_a_bare_module_name_is_not_loaded_from_the_instance(box: Box) -> None:
    (box.instance / "helper.py").write_text(SCRIPT.format(tools=("ping",), says="x"))
    box.write({"a": {"command": [sys.executable, "-m", "helper"]}})
    await box.start()
    assert "a" in box.app.mcp_manager.failed and box.tools() == set()


async def test_the_owner_is_warned_of_a_name_no_longer_read_from_the_instance(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[str] = []
    send = WebAdapter.send

    async def capture(self: WebAdapter, thread_key: str, text: str) -> None:
        said.append(text)
        await send(self, thread_key, text)

    monkeypatch.setattr(WebAdapter, "send", capture)
    (box.instance / "notes.db").touch()
    mail = box.server("mail", "read")
    cal = box.server("cal", "list")
    mail["command"].append("notes.db")
    cal["env"] = {"DB": "notes.db"}
    box.write({"mail": mail})
    await box.start()
    assert [t for t in said if 'MCP server "mail"' in t]
    box.write({"mail": mail, "cal": cal})
    await box.reload()
    assert [t for t in said if 'MCP server "cal"' in t]
    assert len([t for t in said if "MCP server" in t]) == 2

"""With members talk off, through the real daemon: what a member can see and do.

Only the model and the device transports are fakes. Each session's turn is picked
out by the text that started it: an isolated member's prompt names no sibling.
"""

import asyncio
from pathlib import Path
from typing import Any

from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import called
from tests.squads.test_board_daemon import (
    LEAD,
    A,
    B,
    isolate,
    provider_for,
    squad_of_three,
    turn,
)
from tests.squads.test_squad_daemon import on_web
from tests.squads.test_squad_tool import results
from tests.subagents.test_subagents_async import AGENT_MD, SUB_PROMPT, spawn


def routed(marker: str, *calls: tuple[str, dict[str, Any]]) -> FakeProvider:
    """A provider that makes these calls in the turn ``marker`` starts."""
    provider = provider_for({})
    script = [tool_turn(name, arguments) for name, arguments in calls]
    provider.route(marker, [*script, text_turn("ok")])
    return provider


async def test_a_copy_to_an_isolated_member_names_no_other_recipient(
    tmp_path: Path, sock_path: Path
) -> None:
    for sender, marker in ((LEAD, "GO-LEAD"), ("web:out", "GO-OUT")):
        provider = routed(marker, ("send_msg", {"to": [A, B], "text": "hi both"}))
        provider.route("hi both", [text_turn("ok"), text_turn("ok")])
        async with squad_of_three(tmp_path / marker, sock_path, provider) as app:
            await app.store.ensure_session(sender, "web")
            await isolate(app)
            await turn(app, sender, marker)
            transcript = str(await app.store.load(A))
            assert "hi both" in transcript
            assert B not in transcript


async def test_a_cut_off_members_shell_reads_only_its_own_chat(
    tmp_path: Path, sock_path: Path
) -> None:
    ask = {"query": "read", "chat": B}
    async with squad_of_three(tmp_path, sock_path, routed("GO")) as app:
        answer = app.shell_service.answer
        assert answer is not None
        assert "error" not in await answer(A, ask)
        await isolate(app)
        assert "only its own" in (await answer(A, ask))["error"]


async def test_a_squad_that_talks_still_names_every_recipient(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = routed("GO-LEAD", ("send_msg", {"to": [A, B], "text": "hi both"}))
    provider.route("hi both", [text_turn("ok"), text_turn("ok")])
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD, "GO-LEAD")
        assert B in str(await app.store.load(A))


async def test_a_refused_send_does_not_show_whether_the_other_session_exists(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = routed(
        "GO-A",
        ("send_msg", {"to": B, "text": "psst"}),
        ("send_msg", {"to": "web:nobody", "text": "psst"}),
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await isolate(app)
        await turn(app, A, "GO-A")
        sibling, nobody = await results(app, A)
        assert sibling == nobody
        assert "reach just the leader" in sibling
        assert await app.store.load(B) == []


async def test_an_isolated_members_session_tool_leaves_its_siblings_alone(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = routed(
        "GO-A",
        ("session", {"action": "list"}),
        ("session", {"action": "mcp", "thread_key": B}),
        ("session", {"action": "tools", "thread_key": "web:nobody", "take": ["x"]}),
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await isolate(app)
        await turn(app, A, "GO-A")
        listing, sibling, nobody = await results(app, A)
        assert A in listing and LEAD in listing and B not in listing
        assert sibling == nobody
        assert "reach just the leader" in sibling


async def test_an_isolated_squad_has_no_group_chat(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = routed("GO-A")
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await isolate(app)
        assert "members talk is off" in await on_web(app, "/squad post site hello")
        await turn(app, A, "GO-A")
        [(prompt, offered)] = [
            (call[0]["content"], {spec.name for spec in specs})
            for call, specs in zip(provider.calls, provider.tool_specs, strict=True)
            if "GO-A" in str(call)
        ]
        assert "group_chat" not in offered and "send_msg" in offered
        assert "group_chat" not in str(prompt)


async def test_an_isolated_member_learns_of_no_sibling_from_the_squad_tool(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = routed("GO-A", ("squad", {"action": "members"}))
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await isolate(app)
        await turn(app, A, "GO-A")
        [report] = await results(app, A)
        assert "- lead (leader" in report and "- a (member" in report
        assert "- b (" not in report


async def test_an_isolated_member_cannot_recreate_a_sibling(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = routed(
        "GO-A",
        ("session", {"action": "create", "thread_key": B, "policy": {"deltas": False}}),
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await isolate(app)
        before = await app.store.stream_policy(B)
        await turn(app, A, "GO-A")
        [result] = await results(app, A)
        assert "reach just the leader" in result
        assert await app.store.stream_policy(B) == before


async def test_an_isolated_members_wakes_are_its_own_alone(
    tmp_path: Path, sock_path: Path
) -> None:
    yearly = {"action": "create", "spec": "0 0 1 1 *", "prompt": "p"}
    watch = {"action": "create", "pattern": "x", "description": "d"}
    provider = routed(
        "GO-A",
        ("schedule", {"action": "list"}),
        ("schedule", {"action": "delete", "schedule_id": 1}),
        ("schedule", {"action": "retarget", "schedule_id": 1}),
        ("schedule", {**yearly, "description": "d", "target_session": B}),
        ("monitor", {"action": "list"}),
        ("monitor", {"action": "delete", "monitor_id": 1}),
        ("monitor", {**watch, "watch_channel": "web"}),
    )
    provider.route(
        "GO-LEAD",
        [
            tool_turn(
                "schedule",
                {**yearly, "description": "bs-errand", "target_session": B},
            ),
            tool_turn(
                "monitor",
                {**watch, "watch_channel": "imessage", "target_session": B},
            ),
            text_turn("ok"),
        ],
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, LEAD, "GO-LEAD")
        await isolate(app)
        await turn(app, A, "GO-A")
        got = await results(app, A)
        listed, deleted, moved, aimed, watched, unwatched, web = got
        assert listed == "no schedules" and watched == "no monitors"
        assert deleted == moved == "error: no such schedule"
        assert unwatched == "error: no such monitor"
        assert "reach just the leader" in aimed
        assert "web chats" in web


async def test_an_isolated_members_subagent_gets_no_schedules_or_monitors(
    tmp_path: Path, sock_path: Path
) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    script = [spawn("DIG-TASK"), text_turn("ok"), text_turn("ok")]
    provider = provider_for({})
    provider.route("GO-A", script)
    provider.route("DIG-TASK", [text_turn("done")])
    async with squad_of_three(tmp_path, sock_path, provider, agents_dir=agents) as app:
        await isolate(app)
        await turn(app, A, "GO-A")
        await called(provider, SUB_PROMPT)
        [offered] = [
            {spec.name for spec in specs}
            for call, specs in zip(provider.calls, provider.tool_specs, strict=True)
            if SUB_PROMPT in str(call[0])
        ]
        assert "send_msg" in offered
        assert not offered & {"schedule", "monitor"}


async def test_a_refused_send_raises_no_card_that_shows_who_exists(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = routed(
        "GO-A",
        ("send_msg", {"to": "web:nobody", "text": "psst"}),
        ("send_msg", {"to": B, "text": "psst"}),
    )
    async with squad_of_three(tmp_path, sock_path, provider, gate_approved=()) as app:
        await isolate(app)
        await turn(app, A, "GO-A")
        nobody, sibling = await results(app, A)
        assert nobody == sibling and "reach just the leader" in nobody


async def test_a_send_waits_out_a_squad_change(tmp_path: Path, sock_path: Path) -> None:
    provider = routed("GO-A", ("send_msg", {"to": B, "text": "psst"}))
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        squads = app.dispatcher._manager.squads
        async with squads.holding():
            sending = asyncio.create_task(turn(app, A, "GO-A"))
            await called(provider, "GO-A")
            await asyncio.sleep(0.2)
            assert not await app.store.messaged(A, B)  # nothing saved yet
        await sending
        assert await app.store.messaged(A, B)
        assert (await results(app, A))[0].startswith("sent ")


async def test_a_cut_off_members_word_to_a_subagent_is_still_gated(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = routed("GO-A", ("send_msg", {"to": "sub:web:a:x", "text": "more"}))
    async with squad_of_three(tmp_path, sock_path, provider, gate_approved=()) as app:
        await isolate(app)
        await turn(app, A, "GO-A")
        assert "waiting for owner approval" in (await results(app, A))[0]

"""``session action=tools`` through the whole daemon (#482): a leader takes a
tool from its member, and the member's own calls and its subagent's calls lose
it until it is given back. Only the model is faked; the dispatcher, the session
tool, the store and the tool registry are the real ones.
"""

from pathlib import Path

from chief.adapters.base import Message
from chief.provider.base import ToolSpec
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks
from tests.subagents.test_subagents_async import AGENT_MD, spawn

LEADER, MEMBER = "cli:self", "cli:member"


def names(specs: list[ToolSpec]) -> set[str]:
    return {spec.name for spec in specs}


def turn(thread: str, text: str) -> Message:
    return Message(channel="cli", sender="owner", thread_key=thread, text=text)


async def test_a_leader_takes_a_tool_from_its_member_until_it_is_given_back(
    tmp_path: Path, sock_path: Path
) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    provider = FakeProvider([])
    provider.route(
        "LEADER",
        [
            tool_turn(
                "session",
                {"action": "create", "thread_key": MEMBER, "channel": "cli"},
                "c1",
            ),
            text_turn("made"),
            tool_turn(
                "session",
                {"action": "tools", "thread_key": MEMBER, "take": ["shell"]},
                "c2",
            ),
            text_turn("took it"),
            tool_turn(
                "session",
                {"action": "tools", "thread_key": MEMBER, "give_back": ["shell"]},
                "c3",
            ),
            text_turn("gave it back"),
        ],
    )
    # Each change to the member's tools starts a member turn telling it so,
    # so the member's script has one turn for each of those notes.
    provider.route(
        "MEMBER",
        [
            text_turn("hello"),
            text_turn("noted the take"),
            spawn("SUB-TASK", wait=True),
            tool_turn("shell", {"command": "echo hi"}, "m1"),
            text_turn("done"),
            text_turn("noted the give back"),
            text_turn("again"),
        ],
    )
    provider.route("SUB-TASK", [text_turn("sub done")])
    app, streams = await boot(
        make_config(
            tmp_path,
            sock_path,
            agents_dir=agents,
            gate_approved=("spawn_agent",),
            # No screen backend in tests: screened results would be withheld,
            # so spawn and shell results stay unscreened.
            typesafe_screen_tools=("mcp_*",),
        ),
        provider,
    )
    ticks = Ticks(app)
    try:
        await app.dispatcher.handle(turn(LEADER, "LEADER make the member"))
        await ticks.wait(LEADER)
        await app.dispatcher.handle(turn(MEMBER, "MEMBER first"))
        await ticks.wait(MEMBER)
        assert "shell" in names(provider.tool_specs[-1])

        await app.dispatcher.handle(turn(LEADER, "LEADER take shell"))
        await ticks.wait(LEADER, 2)
        await ticks.wait(MEMBER, 2)  # the note that its tools changed
        mark = len(provider.tool_specs)
        await app.dispatcher.handle(turn(MEMBER, "MEMBER second"))
        await ticks.wait(MEMBER, 3)
        during = provider.tool_specs[mark:]
        assert len(during) >= 4  # the member, its subagent and the member again
        assert all("shell" not in names(specs) for specs in during)
        results = [
            str(m["content"])
            for specs_call in provider.calls[mark:]
            for m in specs_call
            if m["role"] == "tool"
        ]
        assert any("'shell' is not available here" in r for r in results)

        await app.dispatcher.handle(turn(LEADER, "LEADER give shell back"))
        await ticks.wait(LEADER, 3)
        await ticks.wait(MEMBER, 4)  # the note that its tools changed back
        await app.dispatcher.handle(turn(MEMBER, "MEMBER third"))
        await ticks.wait(MEMBER, 5)
        assert "shell" in names(provider.tool_specs[-1])
    finally:
        await shutdown(app, streams)

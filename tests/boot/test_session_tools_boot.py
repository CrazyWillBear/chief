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
    # Same as the chat: `full` would be more than a member with a tool taken, and card.
    (agents / "researcher.md").write_text(
        AGENT_MD.replace("permission_groups: [full]\n", "")
    )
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
    provider.route(
        "MEMBER",
        [
            text_turn("hello"),
            spawn("SUB-TASK", wait=True),
            tool_turn("shell", {"command": "echo hi"}, "m1"),
            text_turn("done"),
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

        # The note leaves no turn for the member: only the leader's two calls.
        before = len(provider.calls)
        await app.dispatcher.handle(turn(LEADER, "LEADER take shell"))
        await ticks.wait(LEADER, 2)
        assert len(provider.calls) == before + 2

        mark = len(provider.tool_specs)
        await app.dispatcher.handle(turn(MEMBER, "MEMBER second"))
        await ticks.wait(MEMBER, 2)
        assert any("took shell" in str(m) for m in provider.calls[mark])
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

        before = len(provider.calls)
        await app.dispatcher.handle(turn(LEADER, "LEADER give shell back"))
        await ticks.wait(LEADER, 3)
        assert len(provider.calls) == before + 2
        await app.dispatcher.handle(turn(MEMBER, "MEMBER third"))
        await ticks.wait(MEMBER, 3)
        assert "shell" in names(provider.tool_specs[-1])
    finally:
        await shutdown(app, streams)


MAKER, MADE, CHILD = "cli:maker", "cli:x", "cli:y"


def tool_results(provider: FakeProvider) -> list[str]:
    return [
        str(m["content"])
        for messages in provider.calls
        for m in messages
        if m["role"] == "tool"
    ]


async def test_a_session_cannot_give_back_a_tool_taken_from_its_maker(
    tmp_path: Path, sock_path: Path
) -> None:
    # MAKER takes shell from X, which then makes Y: Y copies the hold. X does
    # not have shell, so it must not be able to give shell back on Y.
    provider = FakeProvider([])
    provider.route(
        "MAKERTURN",
        [
            tool_turn("session", {"action": "create", "thread_key": MADE}, "a1"),
            text_turn("made"),
            tool_turn(
                "session",
                {"action": "tools", "thread_key": MADE, "take": ["shell"]},
                "a2",
            ),
            text_turn("took it"),
        ],
    )
    provider.route(
        "XSESS",
        [
            tool_turn("session", {"action": "create", "thread_key": CHILD}, "x1"),
            text_turn("made child"),
            tool_turn(
                "session",
                {"action": "tools", "thread_key": CHILD, "give_back": ["shell"]},
                "x2",
            ),
            text_turn("tried"),
        ],
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    ticks = Ticks(app)
    try:
        await app.dispatcher.handle(turn(MAKER, "MAKERTURN make X"))
        await ticks.wait(MAKER)
        await app.dispatcher.handle(turn(MAKER, "MAKERTURN take shell from X"))
        await ticks.wait(MAKER, 2)
        await app.dispatcher.handle(turn(MADE, "XSESS make the child"))
        await ticks.wait(MADE)
        await app.dispatcher.handle(turn(MADE, "XSESS give shell to the child"))
        await ticks.wait(MADE, 2)
        results = tool_results(provider)
        assert any("took shell" in r for r in results)
        assert any("not yours to give back" in r for r in results)
        assert not any("gave back" in r for r in results)
    finally:
        await shutdown(app, streams)

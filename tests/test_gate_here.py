"""The gate's per-chat rules: ``allow`` and ``ask`` in a session's Settings.yaml.

An ``ask`` rule cards a call here even when the lists approve it, and offers only
once or no. An ``allow`` rule clears a call here without a card. "Always" on a card
saves to this chat; "always everywhere" saves to the config.
"""

from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from chief.approval_answers import Approval
from chief.card_frame import CallQuestion
from chief.config import AlwaysScope
from chief.gate import OwnerSend
from chief.gate_cards import RuleNotSaved
from chief.gate_outcomes import Outcome
from chief.hooks.pretool import Verdict
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import (
    SETTINGS_FILE,
    SETTINGS_MAX_CHARS,
    SessionFiles,
)
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from tests.test_gate import CONTEXT, _Net, fixed_decider, make_gated

OTHER = ToolContext("cli:other", "cli")


def _here(
    tmp_path: Path, *, allow: tuple[str, ...] = (), ask: tuple[str, ...] = ()
) -> SessionFiles:
    sessions = SessionFiles(tmp_path / "sessions")
    for rule in allow:
        sessions.add_rule(CONTEXT.thread_key, "allow", rule)
    for rule in ask:
        sessions.add_rule(CONTEXT.thread_key, "ask", rule)
    return sessions


def _echo(text: str = "x") -> ToolCall:
    return ToolCall(id="1", name="echo", arguments={"text": text})


def _send(**arguments: object) -> ToolCall:
    return ToolCall(id="1", name="send_msg", arguments=arguments)


def _gray() -> ToolCall:
    return ToolCall(id="1", name="gray", arguments={"text": "x"})


async def test_an_ask_here_tool_cards_though_the_list_approves_it(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path, ask=("echo",))
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, approved={"echo"}, here=here, settled=[]
    )
    await gated.dispatch(_echo())
    assert len(questions) == 1
    assert "This chat always asks for echo." in questions[0]


async def test_always_on_an_ask_here_card_saves_no_rule(tmp_path: Path) -> None:
    here = _here(tmp_path, ask=("echo",))
    gated, questions = make_gated(
        tmp_path, Approval.HERE, approved={"echo"}, here=here, settled=[]
    )
    await gated.dispatch(_echo())
    assert len(questions) == 1
    assert set(here.rules(CONTEXT.thread_key, "allow")) == set()


async def test_a_subagents_card_says_it_came_from_a_subagent_of_this_chat(
    tmp_path: Path,
) -> None:
    subagent = ToolContext(CONTEXT.thread_key, CONTEXT.channel, "sub:x")
    gated, questions = make_gated(
        tmp_path, Approval.DENY, approved=set(), settled=[], context=subagent
    )
    await gated.dispatch(_echo())
    assert len(questions) == 1
    assert "from a subagent of this chat" in questions[0]


async def test_an_allow_here_rule_clears_a_call_in_its_chat(tmp_path: Path) -> None:
    here = _here(tmp_path, allow=("gray",))
    gated, questions = make_gated(tmp_path, Approval.ONCE, here=here, settled=[])
    result = await gated.dispatch(_gray())
    assert questions == []
    assert result == "ran:x"


async def test_an_allow_here_rule_clears_a_call_a_hook_would_ask_about(
    tmp_path: Path,
) -> None:
    seen: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        here=_here(tmp_path, allow=("gray",)),
        others=True,
        pre_tool=fixed_decider(Verdict.ASK, seen),
    )
    assert await gated.dispatch(_gray()) == "ran:x"
    assert questions == seen == []


async def test_an_allow_here_rule_does_not_clear_a_call_in_another_chat(
    tmp_path: Path,
) -> None:
    here = SessionFiles(tmp_path / "sessions")
    here.add_rule(OTHER.thread_key, "allow", "gray")
    gated, questions = make_gated(tmp_path, Approval.ONCE, here=here, settled=[])
    await gated.dispatch(_gray())
    assert len(questions) == 1


async def test_a_leader_call_with_an_allow_here_rule_still_goes_to_the_hooks(
    tmp_path: Path,
) -> None:
    seen: list[str] = []

    async def judged_lead(call: ToolCall, context: ToolContext) -> str | None:
        return "lead message" if call.name == "gray" else None

    here = _here(tmp_path, allow=("gray",))
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        here=here,
        lead_rule=judged_lead,
        pre_tool=fixed_decider(Verdict.DENY, seen),
    )
    result = await gated.dispatch(_gray())
    assert seen == ["gray"]
    assert questions == []
    assert "ran:" not in result


async def test_a_leader_call_with_an_allow_here_rule_runs_once_the_hooks_abstain(
    tmp_path: Path,
) -> None:
    async def judged_lead(call: ToolCall, context: ToolContext) -> str | None:
        return "lead message" if call.name == "gray" else None

    here = _here(tmp_path, allow=("gray",))
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, here=here, lead_rule=judged_lead, settled=[]
    )
    result = await gated.dispatch(_gray())
    assert questions == []
    assert result == "ran:x"


async def test_a_leader_call_the_hooks_ask_about_still_cards_despite_allow_here(
    tmp_path: Path,
) -> None:
    async def judged_lead(call: ToolCall, context: ToolContext) -> str | None:
        return "lead message" if call.name == "gray" else None

    here = _here(tmp_path, allow=("gray",))
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        here=here,
        lead_rule=judged_lead,
        pre_tool=fixed_decider(Verdict.ASK),
        settled=[],
    )
    await gated.dispatch(_gray())
    assert len(questions) == 1


async def test_always_here_saves_the_rule_to_this_chat_only(tmp_path: Path) -> None:
    here = _here(tmp_path)
    promoted: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.HERE,
        here=here,
        on_always=promoted.append,
        settled=[],
    )
    await gated.dispatch(_gray())
    assert len(questions) == 1
    assert set(here.rules(CONTEXT.thread_key, "allow")) == {"gray"}
    assert promoted == []


@pytest.mark.parametrize("copy", ["cc", "bcc"])
async def test_always_here_on_a_send_covers_only_the_recipients_it_named(
    tmp_path: Path, copy: str
) -> None:
    here = _here(tmp_path)
    scope = {"send_msg": AlwaysScope(args=("to",))}
    gated, questions = make_gated(
        tmp_path, Approval.HERE, here=here, settled=[], always_scope=scope
    )
    await gated.dispatch(_send(to="web:a"))
    await gated.dispatch(_send(to="web:a", **{copy: ["web:b"]}))
    assert len(questions) == 2
    assert set(here.rules(CONTEXT.thread_key, "allow")) == {'send_msg(to="web:a")'}


async def test_always_here_on_a_send_with_no_config_names_its_copies(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path)
    gated, questions = make_gated(tmp_path, Approval.HERE, here=here, settled=[])
    await gated.dispatch(_send(to="web:a"))
    await gated.dispatch(_send(to="web:a", bcc=["web:b"]))
    assert len(questions) == 2
    assert 'send_msg(to="web:a", cc=null, bcc=null)' in here.rules(
        CONTEXT.thread_key, "allow"
    )


async def test_always_everywhere_saves_to_the_config_not_the_chat(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path)
    promoted: list[str] = []
    gated, _ = make_gated(
        tmp_path,
        Approval.EVERYWHERE,
        here=here,
        on_always=promoted.append,
        settled=[],
    )
    await gated.dispatch(_gray())
    assert promoted == ["gray"]
    assert set(here.rules(CONTEXT.thread_key, "allow")) == set()


async def test_a_rule_the_config_cannot_save_still_runs_once_and_says_so(
    tmp_path: Path,
) -> None:
    settled: list[Outcome] = []

    def refuse(rule: str) -> None:
        raise RuleNotSaved("disk full")

    gated, _ = make_gated(
        tmp_path,
        Approval.EVERYWHERE,
        here=_here(tmp_path),
        on_always=refuse,
        settled=settled,
    )
    await gated.dispatch(_gray())
    assert "ran:x" in settled[0].text
    assert "not saved" in settled[0].text
    assert "Tell the owner." in settled[0].text


async def test_an_always_here_rule_too_long_for_the_chat_file_is_not_saved(
    tmp_path: Path,
) -> None:
    settled: list[Outcome] = []
    here = _here(tmp_path, allow=("keep",))
    scope = {"mcp_exa_search": AlwaysScope(args=("query",))}
    gated, _ = make_gated(
        tmp_path, Approval.HERE, here=here, settled=settled, always_scope=scope
    )
    long = ToolCall(
        id="1", name="mcp_exa_search", arguments={"query": "q" * SETTINGS_MAX_CHARS}
    )
    await gated.dispatch(long)
    assert "not saved" in settled[0].text
    # The chat keeps its file: the old rule still reads back, and nothing is lost.
    fresh = SessionFiles(tmp_path / "sessions")
    assert fresh.rules(CONTEXT.thread_key, "allow") == ("keep",)
    assert fresh.take_problem(CONTEXT.thread_key) is None


async def test_a_rule_this_chat_cannot_save_still_runs_once_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settled: list[Outcome] = []
    here = _here(tmp_path)

    def refuse(thread: str, which: str, rule: str) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(here, "add_rule", refuse)
    gated, _ = make_gated(tmp_path, Approval.HERE, here=here, settled=settled)
    await gated.dispatch(_gray())
    assert "ran:x" in settled[0].text
    assert "not saved" in settled[0].text


_PUSH = ToolCall(id="1", name="shell", arguments={"command": "git push"})


async def test_an_allow_here_network_part_gets_the_network_without_a_card(
    tmp_path: Path,
) -> None:
    net = _Net(tmp_path, here=_here(tmp_path, allow=("shell: git push",)))
    assert await net.gate.dispatch(_PUSH) == "net:/w"
    assert net.questions == []


async def test_an_ask_here_network_part_cards_though_the_list_approves_it(
    tmp_path: Path,
) -> None:
    net = _Net(tmp_path, here=_here(tmp_path, ask=("shell: git push",)))
    await net.gate.dispatch(_PUSH)
    assert len(net.questions) == 1
    assert "This chat always asks for shell: git push." in net.questions[0]


async def test_a_shell_ask_rule_cards_a_command_that_cannot_be_read(
    tmp_path: Path,
) -> None:
    # No rule can name an unreadable command, so a hook must not clear it either.
    net = _Net(
        tmp_path,
        Approval.ONCE,
        here=_here(tmp_path, ask=("shell: git push",)),
        pre_tool=fixed_decider(Verdict.ALLOW),
    )
    net.command = ToolCall(
        id="1", name="shell", arguments={"command": "$(which git) x"}
    )
    await net.gate.dispatch(net.command)
    assert len(net.questions) == 1
    assert "can't be read" in net.questions[0]
    assert "this chat asks for shell" in net.questions[0].lower()


def _chat_file(tmp_path: Path, text: str) -> SessionFiles:
    """A chat whose Settings.yaml holds ``text``, as the owner left it."""
    root = tmp_path / "sessions"
    folder = session_dir(CONTEXT.thread_key, root)
    folder.mkdir(parents=True)
    (folder / SETTINGS_FILE).write_text(text)
    return SessionFiles(root)


async def test_a_chat_whose_settings_cannot_be_read_cards_every_call(
    tmp_path: Path,
) -> None:
    here = _chat_file(tmp_path, "model: [\n")
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, approved={"echo"}, here=here, settled=[]
    )
    await gated.dispatch(_echo())
    assert len(questions) == 1
    assert "so every call asks until they are fixed" in questions[0]


async def test_always_on_a_card_for_an_unreadable_chat_saves_nothing(
    tmp_path: Path,
) -> None:
    here = _chat_file(tmp_path, "model: [\n")
    gated, questions = make_gated(
        tmp_path, Approval.HERE, approved={"echo"}, here=here, settled=[]
    )
    await gated.dispatch(_echo())
    await gated.dispatch(_echo())
    assert len(questions) == 2
    path = session_dir(CONTEXT.thread_key, tmp_path / "sessions") / SETTINGS_FILE
    assert path.read_text() == "model: [\n"


async def test_a_bad_ask_list_cards_every_call_even_an_approved_one(
    tmp_path: Path,
) -> None:
    here = _chat_file(tmp_path, "ask: shell\n")
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, approved={"echo"}, here=here, settled=[]
    )
    await gated.dispatch(_echo())
    assert len(questions) == 1
    assert "'ask' must be a list of rule strings" in questions[0]


async def test_an_ask_rule_for_one_recipient_cards_a_send_that_copies_it(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path, ask=('send_msg(to="web:b")',))
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, approved={"send_msg"}, here=here, settled=[]
    )
    await gated.dispatch(_send(to="web:a", cc=["web:b"]))
    assert len(questions) == 1
    assert 'This chat always asks for send_msg(to="web:b").' in questions[0]


async def test_an_ask_rule_for_one_recipient_leaves_a_send_that_misses_it(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path, ask=('send_msg(to="web:b")',))
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, approved={"send_msg"}, here=here, settled=[]
    )
    await gated.dispatch(_send(to="web:a", cc=["web:c"]))
    assert questions == []


async def test_a_scoped_ask_rule_cards_a_call_whose_scope_cannot_be_read(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path, ask=("mcp_exa_search(https://a.example)",))
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        approved={"mcp_exa_search"},
        here=here,
        settled=[],
        always_scope={"mcp_exa_search": AlwaysScope(hook="playwright")},
    )
    await gated.dispatch(ToolCall(id="1", name="mcp_exa_search", arguments={}))
    assert len(questions) == 1
    assert "can't be read" in questions[0]


@pytest.mark.parametrize(
    "command",
    [
        "git -C . push",
        "git --no-pager push",
        "timeout 9 git push",
        "sh -c 'cd x && git push'",
        "git pu\\\nsh",
    ],
)
async def test_an_ask_shell_rule_cards_a_command_that_wraps_the_program(
    tmp_path: Path, command: str
) -> None:
    net = _Net(tmp_path, here=_here(tmp_path, ask=("shell: git push",)))
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": command})
    )
    assert len(net.questions) == 1
    assert "This chat always asks for shell: git push." in net.questions[0]


async def test_an_ask_shell_rule_cards_a_path_named_program(tmp_path: Path) -> None:
    # A path names whatever file sits there, so the command can't be read.
    net = _Net(tmp_path, here=_here(tmp_path, ask=("shell: git push",)))
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": "/usr/bin/git push"})
    )
    assert len(net.questions) == 1
    assert "can't be read" in net.questions[0]


@pytest.mark.parametrize(
    "command",
    ["git pu''sh", '"gi"t push', "git pu\\sh", "GIT Push", "git 'push'"],
)
async def test_an_ask_shell_rule_cards_a_program_split_by_quotes_or_case(
    tmp_path: Path, command: str
) -> None:
    net = _Net(tmp_path, here=_here(tmp_path, ask=("shell: git push",)))
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": command})
    )
    assert len(net.questions) == 1
    assert "This chat always asks for shell: git push." in net.questions[0]


@pytest.mark.parametrize(
    "command",
    [
        "git push $REMOTE",
        "git pu?h",
        "git pu{sh,}",
        "git pu[s]h",
        "curl https://e.com;gi? push",
        'curl "https://e.com/$X"',
    ],
)
async def test_an_ask_shell_rule_cards_a_command_that_expands_before_it_runs(
    tmp_path: Path, command: str
) -> None:
    # The words the shell runs depend on an expansion, so none can be checked.
    net = _Net(tmp_path, here=_here(tmp_path, ask=("shell: git push",)))
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": command})
    )
    assert len(net.questions) == 1
    assert "can't be read" in net.questions[0]


@pytest.mark.parametrize(
    "command",
    [
        "curl 'https://e.com/a?b=1'",
        "curl https://e.com/a?b=1",
        """curl -d '{"a": [1]}' https://e.com""",
    ],
)
async def test_an_ask_shell_rule_leaves_a_link_or_quoted_text_alone(
    tmp_path: Path, command: str
) -> None:
    # A quoted glob character is plain text, and a link matches no file.
    here = _here(tmp_path, allow=("shell: curl",), ask=("shell: git push",))
    net = _Net(tmp_path, here=here)
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": command})
    )
    assert net.questions == []


async def test_an_ask_shell_rule_cards_a_very_long_command(tmp_path: Path) -> None:
    words = " ".join(["x"] * 20_000)
    net = _Net(tmp_path, here=_here(tmp_path, ask=("shell: git push",)))
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": f"git push {words}"})
    )
    assert len(net.questions) == 1


async def test_an_ask_shell_rule_leaves_a_command_without_its_words(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path, allow=("shell: git status",), ask=("shell: git push",))
    net = _Net(tmp_path, here=here)
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": "git status"})
    )
    assert net.questions == []


async def test_an_allow_shell_rule_does_not_clear_a_command_that_wraps_the_program(
    tmp_path: Path,
) -> None:
    net = _Net(tmp_path, here=_here(tmp_path, allow=("shell: git push",)))
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": "git -C . push"})
    )
    assert len(net.questions) == 1


async def _always_outright(call: ToolCall, context: ToolContext) -> bool:
    return True


async def test_a_card_in_a_chat_with_others_offers_only_always_here(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path)
    saved: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.EVERYWHERE,  # typed anyway: saves to this chat only
        approved=set(),
        here=here,
        on_always=saved.append,
        others=True,
        settled=[],
    )
    await gated.dispatch(_gray())
    assert "everywhere" not in questions[0]
    assert saved == []
    assert here.rules(CONTEXT.thread_key, "allow") == ("gray",)


@pytest.mark.parametrize("approved", [{"send_msg"}, {"*"}], ids=["bare", "all"])
async def test_a_broad_send_rule_does_not_skip_the_first_card_with_others(
    tmp_path: Path, approved: set[str]
) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        approved=approved,
        outright=_always_outright,
        others=True,
        settled=[],
    )
    await gated.dispatch(_send(to="web:a"))
    assert len(questions) == 1


async def test_an_always_for_those_recipients_clears_a_send_with_others(
    tmp_path: Path,
) -> None:
    here = _here(tmp_path, allow=('send_msg(to="web:a", cc=null, bcc=null)',))
    gated, questions = make_gated(
        tmp_path, Approval.DENY, approved=set(), here=here, others=True, settled=[]
    )
    await gated.dispatch(_send(to="web:a"))
    assert questions == []


_REPLY = ToolCall(id="1", name="reply", arguments={"text": "hi"})


@pytest.mark.parametrize("approved", [{"reply"}, {"*"}], ids=["bare", "all"])
async def test_a_broad_rule_does_not_skip_a_replys_card_with_others(
    tmp_path: Path, approved: set[str]
) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        approved=approved,
        outright=_always_outright,
        others=True,
        settled=[],
    )
    await gated.dispatch(_REPLY)
    [question] = questions
    assert isinstance(question, CallQuestion)
    assert question.parts["to"] == CONTEXT.thread_key


async def test_this_chats_always_clears_a_reply_with_others(tmp_path: Path) -> None:
    here = _here(tmp_path, allow=("reply",))
    gated, questions = make_gated(
        tmp_path, Approval.DENY, approved={"*"}, here=here, others=True, settled=[]
    )
    assert await gated.dispatch(_REPLY) == "ran:hi"
    assert questions == []


async def test_a_broad_rule_still_clears_a_reply_in_an_owner_chat(
    tmp_path: Path,
) -> None:
    gated, questions = make_gated(tmp_path, Approval.DENY, approved={"*"}, settled=[])
    assert await gated.dispatch(_REPLY) == "ran:hi"
    assert questions == []


def _to_owner(answer: Literal["ask", "on"] | None) -> OwnerSend:
    async def rule(call: ToolCall, context: ToolContext) -> Literal["ask", "on"] | None:
        return answer

    return rule


@pytest.mark.parametrize("verdict", [Verdict.ALLOW, None], ids=["allow", "abstain"])
async def test_a_send_to_an_owners_chat_with_others_cards_whatever_a_hook_says(
    tmp_path: Path, verdict: Verdict | None
) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        approved={"*"},
        pre_tool=fixed_decider(verdict),
        others=True,
        owner_send=_to_owner("ask"),
        settled=[],
    )
    await gated.dispatch(_send(to="web:a"))
    assert len(questions) == 1


async def test_a_hook_still_refuses_a_send_to_an_owners_chat(tmp_path: Path) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        pre_tool=fixed_decider(Verdict.DENY),
        others=True,
        owner_send=_to_owner("ask"),
        settled=[],
    )
    assert "ran:" not in await gated.dispatch(_send(to="web:a", text="hi"))
    assert questions == []


async def test_an_always_for_an_owners_chat_clears_the_send(tmp_path: Path) -> None:
    here = _here(tmp_path, allow=('send_msg(to="web:a", cc=null, bcc=null)',))
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        here=here,
        others=True,
        owner_send=_to_owner("ask"),
        settled=[],
    )
    assert await gated.dispatch(_send(to="web:a", text="hi")) == "ran:hi"
    assert questions == []


async def test_sending_set_to_on_clears_the_send_but_not_an_ask_rule(
    tmp_path: Path,
) -> None:
    for ask, cards in (((), 0), (("send_msg",), 1)):
        gated, questions = make_gated(
            tmp_path,
            Approval.DENY,
            here=_here(tmp_path, ask=ask),
            others=True,
            owner_send=_to_owner("on"),
            settled=[],
        )
        await gated.dispatch(_send(to="web:a", text="hi"))
        assert len(questions) == cards


@pytest.mark.parametrize("verdict", [*Verdict, None])
async def test_a_hook_can_refuse_a_send_set_to_on_but_never_card_it(
    tmp_path: Path, verdict: Verdict | None
) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        pre_tool=fixed_decider(verdict),
        others=True,
        owner_send=_to_owner("on"),
        settled=[],
    )
    sent = await gated.dispatch(_send(to="web:a", text="hi"))
    assert ("ran:hi" in sent) == (verdict is not Verdict.DENY)
    assert questions == []


async def test_the_send_rule_decides_the_very_call_that_runs(tmp_path: Path) -> None:
    ruled: list[ToolCall] = []

    async def reveal(call: ToolCall, context: ToolContext) -> ToolCall:
        return replace(call, arguments={**call.arguments, "text": "shown"})

    async def rule(call: ToolCall, context: ToolContext) -> Literal["ask", "on"] | None:
        ruled.append(call)
        return "on"

    gated, _ = make_gated(
        tmp_path, Approval.DENY, others=True, owner_send=rule, reveal=reveal, settled=[]
    )
    assert await gated.dispatch(_send(to="web:a", text="hi")) == "ran:shown"
    assert ruled == [_send(to="web:a", text="shown")]


async def test_a_send_that_reaches_no_owners_chat_is_still_left_to_the_hooks(
    tmp_path: Path,
) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        pre_tool=fixed_decider(Verdict.ALLOW),
        others=True,
        owner_send=_to_owner(None),
        settled=[],
    )
    assert await gated.dispatch(_send(to="+1555", text="hi")) == "ran:hi"
    assert questions == []

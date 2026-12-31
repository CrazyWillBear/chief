"""How the page asks before a delete, and asks anew when the schedules changed: the
delete flows of ``buffers.js`` and ``squads.js`` under node, their dialogs and requests
stood in for. Skipped without node."""

import json
from typing import Any

import pytest

from chief.persistence.chat_schedules import SCHEDULES_CHANGED
from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node

# The schedules grow by one command at every read; a delete with older ones is refused.
_PAGE = """
const node = {addEventListener(){}, querySelectorAll: () => []};
const el = () => node, document = node;
const crew = {key: "k", name: "crew", leader: "web:lead", members: ["web:a"],
  made: ["web:lead", "web:a"]};
const state = {squads: SQUADS, sessions: [], finished: [], order: [], view: "mine",
  problems: {}};
const asked = [], sent = [], notices = [];
const notice = (text) => notices.push(text);
const sessionOf = (tk) => state.sessions.find((s) => s.thread === tk);
const finishedOf = () => null;
let reads = 0;
async function getJSON(url){
  if (!url.startsWith("/delete?")) return [];
  const ids = {};
  const threads = new URLSearchParams(url.slice(8)).getAll("thread");
  for (const tk of threads) ids[tk] = [reads];
  return {wakes: "", commands: `commands of read ${reads++}`, ids};
}
async function ask(title, body, action, schedules){
  asked.push(schedules.list); return "keep";
}
async function postJSON(url, body){
  sent.push({url, ...body});
  return sent.length === 1 ? CHANGED : null;
}
"""
_STUBS = """
fetchSessions = async () => {}; forgetChat = () => {};
threadTitle = (tk) => tk.replace("web:gone", "gone");
askSquad = async () => ({how: "delete", chats: true});
"""


def run(act: str, squads: str = "[]") -> dict[str, Any]:
    """What the page asked and sent for ``act``, its first delete being refused."""
    page = _PAGE.replace("SQUADS", squads).replace(
        "CHANGED", json.dumps(SCHEDULES_CHANGED)
    )
    parts = [f"{name}.js" for name in ("buffers_pure", "buffers", "squads")]
    parts += ["arrange_pure.js", "arrange.js"]
    script = page + "".join(read(name) for name in parts) + _STUBS
    done = "process.stdout.write(JSON.stringify({asked, sent, notices}))"
    result: dict[str, Any] = run_js(f"{script}{act}.then(() => {done});")
    return result


def test_a_refused_chat_delete_shows_the_new_schedules_and_asks_again() -> None:
    page = run('delBuf("web:x")')
    assert page["asked"] == ["commands of read 0", "commands of read 1"]
    assert [body["schedules"] for body in page["sent"]] == [
        {"web:x": [0]},
        {"web:x": [1]},
    ]
    assert all(body["keep_commands"] for body in page["sent"])
    assert page["notices"][0] == f"Not deleted: {SCHEDULES_CHANGED}."


def test_a_refused_squad_delete_shows_the_new_schedules_and_asks_again() -> None:
    page = run('deleteSquad("crew")', "[crew]")
    assert page["asked"] == ["commands of read 0", "commands of read 1"]
    assert [body["schedules"] for body in page["sent"]] == [
        {"web:lead": [0], "web:a": [0]},
        {"web:lead": [1], "web:a": [1]},
    ]


def test_a_refused_leaders_delete_asks_again_before_its_chat_goes() -> None:
    page = run('delBuf("web:lead")', "[crew]")
    # The leader's schedules and the made chats' are read apart, and asked of at once.
    assert page["asked"] == [
        "commands of read 0\ncommands of read 1",
        "commands of read 2\ncommands of read 3",
    ]
    again = {"web:lead": [2], "web:a": [3]}
    assert [(body["url"], body["schedules"]) for body in page["sent"]] == [
        ("/squads/delete", {"web:lead": [0], "web:a": [1]}),
        ("/squads/delete", again),
        ("/delete", again),
    ]


def test_a_dropped_leader_is_asked_again_when_the_schedules_changed() -> None:
    drop = {"kind": "out", "squad": "k", "session": "web:lead"}
    line = {"before": "web:x"}
    # The leader is no made chat, so it outlives the squad and goes to the line.
    act = (
        'state.sessions = [{thread: "web:lead"}, {thread: "web:x"}];'
        'crew.made = ["web:a"];'
        f"doDrop({json.dumps({**drop, 'line': line})})"
    )
    page = run(act, "[crew]")
    assert [body["url"] for body in page["sent"]] == [
        "/squads/delete",
        "/squads/delete",
        "/order",
    ]
    assert page["sent"][-1]["before"] == "web:x"


@pytest.mark.parametrize(("how", "existing"), [("promote", True), ("create", False)])
def test_a_promoted_member_is_named_as_one_that_is_there(
    how: str, existing: bool
) -> None:
    answer = {"how": how, "member": "web:a", "name": "new"}
    act = (
        f"askSquad = async () => ({json.dumps(answer)});"
        "leaderOut(crew, false, () => false)"
    )
    [body] = run(act, "[crew]")["sent"]
    assert (body["url"], body["existing"]) == ("/squads/leader", existing)


@pytest.mark.parametrize(
    "drop",
    [
        {"kind": "create", "leader": "web:gone", "member": "web:x"},
        {"kind": "create", "leader": "web:x", "member": "web:gone"},
        {"kind": "add", "squad": "crew", "session": "web:gone", "before": None},
        {"kind": "move", "key": "web:gone", "before": None},
    ],
)
def test_a_drop_naming_a_deleted_chat_says_so_and_sends_nothing(
    drop: dict[str, Any],
) -> None:
    act = f'state.sessions = [{{thread: "web:x"}}]; doDrop({json.dumps(drop)})'
    page = run(act, "[crew]")
    assert page["sent"] == []
    assert page["notices"] == ["gone is gone, so nothing was changed"]


def test_move_on_a_chat_deleted_under_its_menu_says_so() -> None:
    page = run('Promise.resolve(startMove({thread: "web:gone"}, rowOf["web:gone"]))')
    assert page["notices"] == ["gone is gone, so nothing was changed"]

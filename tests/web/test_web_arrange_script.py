"""What a drag in the sidebar would do (``arrange_pure.js``), run under node.

The list the tests drag over, top down: Main (pinned), x, the squad site (its header,
its leader lead, then a and b), y, and the squad shop (its header and its leader)."""

import json
from typing import Any

import pytest

from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node

SITE = {
    "key": "1@site",
    "name": "site",
    "leader": "web:lead",
    "members": ["web:a", "web:b"],
    "members_talk": True,
}
SHOP = {
    "key": "2@shop",
    "name": "shop",
    "leader": "web:shop",
    "members": [],
    "members_talk": False,
}
THREADS = ("web:main", "web:x", "web:lead", "web:a", "web:b", "web:y", "web:shop")
TOP, MIDDLE, BOTTOM = 0.1, 0.5, 0.9


def view(**changes: Any) -> dict[str, Any]:
    sessions = [
        {"thread": t, "last": "2026-01-01", "pinned": t == "web:main"} for t in THREADS
    ]
    return {
        "sessions": sessions,
        "squads": [SITE, SHOP],
        "order": [],
        "mine": True,
        "problems": {},
        "folded": [],
        "proxied": [],
        "outside": [],
        **changes,
    }


def call(expr: str) -> Any:
    program = f"process.stdout.write(JSON.stringify({expr} ?? null));"
    return run_js(read("buffers_pure.js") + read("arrange_pure.js") + program)


def _key(name: str) -> dict[str, Any]:
    if name == "out":
        return {"out": True}
    if name.startswith("#"):
        keys = {squad["name"]: squad["key"] for squad in (SITE, SHOP)}
        return {"squad": name[1:], "key": keys[name[1:]]}
    return {"thread": f"web:{name}"}


def drop(source: str, target: str, at: float = MIDDLE, **changes: Any) -> Any:
    """The drop of one row on another; "#site" is a squad's header."""
    found = call(
        f"dropOn({json.dumps(view(**changes))}, {json.dumps(_key(source))}, "
        f"{json.dumps(_key(target))}, {at})"
    )
    if found is not None:
        for extra in ("words", "mark", "slot", "label", "sub"):
            found.pop(extra, None)
    return found


def move(key: str, before: str | None, **more: Any) -> dict[str, Any]:
    return {"kind": "move", "key": key, "before": before, **more}


def test_a_line_moves_a_chat_before_or_after_a_row() -> None:
    assert drop("y", "x", TOP) == move("web:y", "web:x")
    assert drop("y", "x", BOTTOM) == move("web:y", "1@site")
    assert drop("x", "#shop", TOP) == move("web:x", "2@shop")
    assert drop("x", "shop", BOTTOM) == move("web:x", None)
    assert drop("x", "b", BOTTOM) == move("web:x", "web:y")


def test_a_line_where_the_chat_already_is_does_nothing() -> None:
    assert drop("x", "x", TOP) is None
    assert drop("x", "#site", TOP) is None
    assert drop("y", "b", BOTTOM) is None


def test_a_line_across_the_pinned_edge_pins_or_unpins() -> None:
    assert drop("x", "main", BOTTOM) == move("web:x", "1@site", pinned=True)
    assert drop("main", "x", TOP) == move("web:main", "web:x", pinned=False)
    assert drop("#site", "main", TOP) == move("1@site", "web:main", pinned=True)


def test_after_a_pinned_chat_is_right_after_it_in_the_saved_order() -> None:
    """The saved order mixes pinned and unpinned: the row below is not its successor."""
    saved = ["web:x", "web:y", "web:main", "1@site", "web:lead", "2@shop"]
    assert drop("y", "main", BOTTOM, order=saved) == move(
        "web:y", "1@site", pinned=True
    )


def test_a_drag_in_latest_message_moves_only_that_chat_in_the_saved_order() -> None:
    saved = ["web:main", "2@shop", "web:shop", "web:y", "web:x", "1@site", "web:lead"]
    where: dict[str, Any] = {"order": saved, "mine": False}
    assert drop("y", "x", TOP, **where) == move("web:y", "web:x")
    assert drop("y", "x", BOTTOM, **where) == move("web:y", "1@site")


def test_the_middle_of_a_chat_makes_a_squad_it_leads() -> None:
    made = {"kind": "create", "leader": "web:y", "member": "web:x"}
    assert drop("x", "y") == made
    assert drop("x", "x") is None


@pytest.mark.parametrize(
    ("target", "before"),
    [("#site", None), ("lead", "web:a"), ("a", "web:b"), ("b", None)],
)
def test_a_box_on_a_squads_row_joins_at_that_place(
    target: str, before: str | None
) -> None:
    joined = {"kind": "add", "squad": "site", "session": "web:x", "before": before}
    assert drop("x", target) == joined


def test_only_a_squads_outer_edges_are_lines_for_a_chat_from_outside() -> None:
    for target, at in (("#site", BOTTOM), ("a", TOP), ("a", BOTTOM), ("b", TOP)):
        assert drop("y", target, at)["kind"] == "add"


def test_a_line_in_its_own_squad_reorders_a_member_below_the_leader() -> None:
    first = {"kind": "place", "squad": "1@site", "session": "web:b", "before": "web:a"}
    assert drop("b", "a", TOP) == first
    assert drop("b", "lead", BOTTOM) == first
    for member in ("a", "b"):
        assert drop(member, "lead", TOP)["problem"] == "The leader stays first"
    assert drop("a", "b", BOTTOM) == {**first, "session": "web:a", "before": None}
    assert drop("a", "b", TOP) is None
    assert drop("a", "lead", BOTTOM) is None
    assert drop("lead", "lead", BOTTOM) is None
    stays = "The leader stays first. Drag the squad's name to move the squad"
    for target in ("#site", "a", "b"):
        assert drop("lead", target, BOTTOM)["problem"] == stays


def _out(session: str, **more: Any) -> dict[str, Any]:
    return {"kind": "out", "squad": "1@site", "session": session, **more}


def test_a_line_outside_or_the_box_takes_a_member_out() -> None:
    assert drop("a", "out") == _out("web:a")
    assert drop("a", "y", BOTTOM) == _out("web:a", line={"before": "2@shop"})
    assert drop("a", "#site", TOP) == _out("web:a", line={"before": "1@site"})
    pinned = {"before": "web:main", "pinned": True}
    assert drop("a", "main", TOP) == _out("web:a", line=pinned)
    assert drop("lead", "out") == _out("web:lead")
    assert drop("x", "out") is None


def test_a_squad_goes_above_or_below_a_chat_or_another_squad() -> None:
    assert drop("#shop", "x", 0.4) == move("2@shop", "web:x")
    assert drop("#shop", "x", 0.6) is not None
    assert drop("#shop", "lead", 0.2) == move("2@shop", "1@site")
    assert drop("#site", "y", 0.6) == move("1@site", "2@shop")
    assert drop("#site", "a", 0.6) is None


def test_a_folded_squads_header_has_both_its_lines() -> None:
    folded: dict[str, Any] = {"folded": ["1@site"]}
    assert drop("y", "#site", TOP, **folded) == move("web:y", "1@site")
    assert drop("x", "#site", BOTTOM, **folded) == move("web:x", "web:y")
    assert drop("x", "#site", MIDDLE, **folded)["kind"] == "add"


def test_a_refused_drop_carries_the_servers_reason() -> None:
    problems = {
        "web:x": {"join": "x can't join"},
        "web:y": {"lead": "y can't lead"},
        "web:a": {"join": "a is taken", "join_closed": "a is taken"},
    }
    assert drop("x", "y", problems=problems)["problem"] == "y can't lead"
    assert drop("x", "a", problems=problems)["problem"] == "x can't join"
    assert "problem" not in drop("x", "#shop", problems=problems)  # its talk is off
    assert drop("a", "x", problems=problems)["problem"] == "a is taken"
    assert drop("a", "#shop", problems=problems)["problem"] == "a is taken"


def test_a_draft_is_no_target() -> None:
    draft = {"thread": "web:(new chat)", "draft": True}
    sessions = [draft, *view()["sessions"]]
    for at in (TOP, MIDDLE, BOTTOM):
        assert drop("x", "(new chat)", at, sessions=sessions) is None


def words(source: str, **changes: Any) -> list[str]:
    said: list[str] = call(
        f"placesFor({json.dumps(view(**changes))}, {json.dumps(_key(source))})"
        ".map((d) => d.words)"
    )
    return said


def test_the_keyboard_goes_through_every_place_once_from_the_top() -> None:
    assert words("y") == [
        "Move above Main and pin",
        "Make a squad with Main",
        "Move below Main and pin",
        "Move above x",
        "Make a squad with x",
        "Move below x",
        "Add to site, last",
        "Add to site, first",
        "Add to site, after a",
        "Add to shop, last",
        "Move below shop",
    ]


def test_a_members_places_are_in_its_squad_then_outside_and_the_box() -> None:
    said = words("a", problems={"web:a": {"join": "taken", "join_closed": "taken"}})
    assert said == [
        "Take out of site, above Main and pin",
        "Take out of site, below Main and pin",
        "Take out of site, above x",
        "Take out of site, below x",
        "Place last in site",
        "Take out of site, above y",
        "Take out of site, below y",
        "Take out of site, below shop",
        "Take out of site",
    ]


def test_the_server_is_shown_a_squads_key_and_then_its_leaders() -> None:
    assert call(f"shownKeys({json.dumps(view())})") == [
        *("web:main", "web:x", "1@site", "web:lead", "web:y", "2@shop", "web:shop")
    ]


def test_a_dragged_row_deleted_meanwhile_goes_nowhere() -> None:
    left = [s for s in view()["sessions"] if s["thread"] != "web:y"]
    for target in ("x", "main", "#site", "a", "shop"):
        for at in (TOP, MIDDLE, BOTTOM):
            assert drop("y", target, at, sessions=left) is None
            assert drop("#shop", target, at, squads=[SITE]) is None


def test_a_dragged_squad_is_known_by_its_key_through_a_rename() -> None:
    renamed = {**SHOP, "name": "store"}
    moved = drop("#shop", "x", 0.4, squads=[SITE, renamed])
    assert moved == move("2@shop", "web:x")


def test_in_latest_message_a_member_is_promised_no_place_and_no_pin() -> None:
    """Leaving is all a drop does there: no order is saved and no pin changed."""
    taken = {"web:a": {"join": "taken", "join_closed": "taken"}}
    said = words("a", mine=False, problems=taken)
    assert said == ["Take out of site", "Place last in site"]
    assert drop("a", "main", TOP, mine=False) == _out("web:a")


def shown(source: str, target: str, at: float = MIDDLE, **changes: Any) -> Any:
    """What the label says of a drop: its words, and the warning under them."""
    return call(
        f"(({{label, words, sub}}) => [label ?? words, sub ?? ''])"
        f"(dropOn({json.dumps(view(**changes))}, {json.dumps(_key(source))}, "
        f"{json.dumps(_key(target))}, {at}))"
    )


def test_a_line_says_move_here_and_what_crossing_the_pinned_edge_does() -> None:
    assert shown("y", "x", TOP) == ["Move here", ""]
    assert shown("x", "main", BOTTOM) == ["Pin and move here", ""]
    assert shown("main", "x", TOP) == ["Unpin and move here", ""]
    assert shown("#shop", "x", TOP) == ["Move squad shop here", ""]
    assert shown("b", "a", TOP) == ["Move here", "in site"]
    assert shown("a", "y", BOTTOM) == ["Take out of site", ""]


def test_a_line_in_latest_message_says_it_switches_to_my_order() -> None:
    assert shown("y", "x", TOP, mine=False) == ["Move here", "Switches to My order"]
    assert shown("a", "y", BOTTOM, mine=False) == ["Take out of site", ""]


def test_a_box_warns_of_a_lost_proxy_before_the_drop() -> None:
    assert shown("x", "y") == ["Make a squad with y", "y leads it"]
    lost = ["Make a squad with y", "y leads it. x loses its proxy"]
    assert shown("x", "y", proxied=["web:x"]) == lost
    joined = shown("x", "#site", proxied=["web:x"])
    assert joined == ["Add to site", "x loses its proxy"]


def test_a_box_warns_that_others_could_learn_the_squads_instructions() -> None:
    squads = [{**SITE, "instructions": True}, SHOP]
    learn = "People in this chat could learn site's instructions"
    assert shown("x", "#site", squads=squads, outside=["web:x"])[1] == learn
    both = shown("x", "#site", squads=squads, outside=["web:x"], proxied=["web:x"])
    assert both[1] == f"{learn}. x loses its proxy"
    assert shown("x", "#site", squads=squads)[1] == ""
    assert shown("x", "#site", outside=["web:x"])[1] == ""


def test_taking_out_the_last_member_warns_that_the_squad_goes() -> None:
    squads = [{**SITE, "members": ["web:a"]}, SHOP]
    warned = shown("a", "out", squads=squads)
    assert warned == [
        "Take out of site",
        "Last member: this deletes the squad (asks first)",
    ]
    assert shown("a", "out") == ["Take out of site", ""]


def test_a_refusal_names_a_chat_as_its_row_does() -> None:
    handle = "+15550000000"
    sessions = [*view()["sessions"], {"thread": handle, "last": "2026-01-01"}]
    problems = {handle: {"join": f"{handle} has other people in it."}}
    said = call(
        f"(chatNames.set({json.dumps(handle)}, 'Marta'), dropOn("
        f"{json.dumps(view(sessions=sessions, problems=problems))}, "
        f"{json.dumps({'thread': handle})}, {json.dumps(_key('y'))}, .5).problem)"
    )
    assert said == "Marta has other people in it."

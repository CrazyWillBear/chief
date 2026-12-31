"""The squad page's pure helpers (``squad_page_pure.js``) run under node: which
``#N`` in a post links to a task, which fields a task edit changes, and whom an ``@``
offers and wakes. Skipped without node."""

import json
from typing import Any

import pytest

from chief.persistence.squads import Squad
from chief.squads.mentions import mentioned
from chief.squads.text import SquadError
from chief.web.assets import read
from tests.node_js import needs_node, run_js

pytestmark = needs_node


def call(expr: str) -> Any:
    return run_js(
        read("squad_page_pure.js") + f"process.stdout.write(JSON.stringify({expr}));"
    )


def link(number: int) -> dict[str, Any]:
    return {"number": number, "text": f"#{number}"}


def test_a_number_naming_an_existing_task_becomes_a_link() -> None:
    assert call('taskRefs("see #12 now", [12])') == ["see ", link(12), " now"]


def test_a_number_naming_no_task_stays_text() -> None:
    assert call('taskRefs("#3 and #12", [12])') == ["#3 and ", link(12)]


def test_a_number_glued_to_a_word_is_not_a_task_reference() -> None:
    assert call('taskRefs("a#12", [12])') == ["a#12"]
    assert call('taskRefs("#12abc", [12])') == ["#12abc"]


def test_an_html_entity_is_not_a_task_reference() -> None:
    assert call('taskRefs("&#12;", [12])') == ["&#12;"]


def test_punctuation_after_a_task_reference_still_links() -> None:
    assert call('taskRefs("(#12); done", [12])') == ["(", link(12), "); done"]


def test_a_number_with_a_leading_zero_is_not_a_task_reference() -> None:
    assert call('taskRefs("#012", [12])') == ["#012"]


def test_text_with_no_references_is_one_piece() -> None:
    assert call('taskRefs("plain", [1])') == ["plain"]
    assert call('taskRefs("", [1])') == []


def test_a_task_edit_names_only_the_fields_that_changed() -> None:
    before = '{name: "a", status: "todo", depends_on: [1], assignees: ["x"]}'
    after = '{name: "a", status: "done", depends_on: [1], assignees: ["x"]}'
    assert call(f"taskChange({before}, {after})") == {"status": "done"}


def test_a_list_changes_only_when_its_items_do() -> None:
    before = '{depends_on: [1, 2], assignees: ["x", "y"]}'
    reordered = '{depends_on: [2, 1], assignees: ["y", "x"]}'
    assert call(f"taskChange({before}, {reordered})") == {}
    grown = '{depends_on: [1, 2, 3], assignees: ["y", "x"]}'
    assert call(f"taskChange({before}, {grown})") == {"depends_on": [1, 2, 3]}


def test_an_unchanged_task_has_no_change() -> None:
    task = '{name: "a", description: "", status: "todo", note: ""}'
    assert call(f"taskChange({task}, {task})") == {}


def test_a_typed_note_is_sent_and_a_result_never_is() -> None:
    before = '{status: "done", note: "", result: "old"}'
    after = '{status: "done", note: "tell sales", result: "new"}'
    assert call(f"taskChange({before}, {after})") == {"note": "tell sales"}
    for part in ("chat.html", "squad_page_tasks.js"):
        assert 'name="result"' not in read(part)
        assert 'taskField("result")' not in read(part)


SQUAD = json.dumps(
    [
        {"thread": "web:beta", "name": "beta", "role": "leader"},
        {"thread": "web:alpha", "name": "alpha", "role": "member"},
        {"thread": "web:alpha two", "name": "alpha two", "role": "member"},
        {"thread": "web:owner", "name": "owner", "role": "member"},
    ]
)


def offers(before_caret: str) -> Any:
    found = call(f"mentionOffers({json.dumps(before_caret)}, {SQUAD})")
    return found and found["names"]


def test_an_at_sign_offers_the_squad_and_everyone_but_never_the_owner() -> None:
    assert offers("@") == ["beta", "alpha", "alpha two", "everyone"]
    assert offers("hi\n(@") == ["beta", "alpha", "alpha two", "everyone"]


def test_typing_a_name_narrows_what_is_offered() -> None:
    assert offers("ask @AL") == ["alpha", "alpha two"]
    assert offers("ask @alpha t") == ["alpha two"]  # a name may have a space
    assert offers("@beta and @ev") == ["everyone"]
    assert offers("@nobody") == []
    assert offers("@beta hello") == []


def test_nothing_is_offered_outside_a_name() -> None:
    assert offers("no names") is None
    assert offers("mail me@") is None
    assert offers("") is None


def test_an_offer_says_where_the_name_being_typed_starts() -> None:
    found = call(f'mentionOffers("ask @al", {SQUAD})')
    assert (found["at"], found["typed"]) == (4, "al")


def wakes(text: str) -> tuple[list[str], str | None]:
    """Who the owner's message wakes, by name, and its first ``@`` that names no one."""
    found = call(f"wakesOf({json.dumps(text)}, {SQUAD})")
    return [member["name"] for member in found["woken"]], found.get("stray")


def test_a_message_wakes_whom_it_names_or_else_the_leader() -> None:
    assert wakes("hello") == (["beta"], None)
    assert wakes("@alpha go") == (["alpha"], None)
    assert wakes("@everyone go") == (["beta", "alpha", "alpha two", "owner"], None)


@pytest.mark.parametrize(
    "text",
    [
        "hello",
        "@alpha @beta",
        "@alpha two, and @alpha.",
        "@alphabet",
        "@web:alpha go",
        "@all",
        "@everyone!",
        "@owner",
        "me@alpha.com",
        "(@alpha)",
        "@alpha.py",
        "@alpha-one",
        "`@nobody` and @alpha",
        "```\n@nobody\n``` @beta",
        "```\n@alpha",
        "@nobody: @alpha",
        "@\u00e9lan",
        "\u00e9@alpha",
        "@Alpha",
    ],
)
def test_the_page_reads_a_posts_names_as_the_server_does(text: str) -> None:
    members = json.loads(SQUAD)
    leader, *rest = [member["thread"] for member in members]
    squad = Squad(1, "crew", leader, False, "k", members=dict.fromkeys(rest, False))
    found = call(f"wakesOf({json.dumps(text)}, {SQUAD})")
    try:
        named = mentioned(text, squad, from_owner=True) or [leader]
    except SquadError as refused:
        assert str(refused).startswith(f"@{found['stray']} is not in squad")
    else:
        assert "stray" not in found
        assert sorted(m["thread"] for m in found["woken"]) == sorted(named)


def test_the_box_says_who_a_message_will_wake() -> None:
    def hint(text: str) -> Any:
        return call(f"wakeHint({json.dumps(text)}, {SQUAD})")

    assert hint("") == "This will wake beta (the leader)."
    assert hint("@alpha go") == "This will wake alpha."
    assert hint("@alpha @beta") == "This will wake beta (the leader) and alpha."
    assert (
        hint("@bob: hi") == "@bob is not in this squad, so this can\u2019t be posted."
    )


def test_the_box_names_a_member_by_the_label_it_is_given() -> None:
    shown = '(m) => (m.thread === "web:alpha" ? "Ana" : m.name)'
    assert (
        call(f'wakeHint("@alpha @beta", {SQUAD}, {shown})')
        == "This will wake beta (the leader) and Ana."
    )


def test_the_names_in_a_post_are_told_apart_from_its_text() -> None:
    pieces = call(f'mentionRefs("hi @alpha, not me@beta or @bob", {SQUAD})')
    marked = [p["text"] for p in pieces if isinstance(p, dict) and "threads" in p]
    assert marked == ["@alpha"]
    assert "".join(p if isinstance(p, str) else p["text"] for p in pieces) == (
        "hi @alpha, not me@beta or @bob"
    )


def test_the_page_shows_members_posts_and_answers_by_their_labels() -> None:
    # The page's wiring runs in a browser, so these are pinned as text.
    assert "chatNames.get(thread) ?? name" in read("squad_page.js")
    assert "chatNames.has(m.thread)" in read("squad_page.js")
    assert "shownAs(p.author)" in read("squad_page_board.js")
    assert "names.map(shownAs)" in read("squad_page_board.js")
    assert "chatNames.get(m.thread) ?? m.name" in read("squad_mentions.js")

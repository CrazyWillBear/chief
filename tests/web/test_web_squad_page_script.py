"""The squad page's pure helpers (``squad_page_pure.js``) run under node: which
``#N`` in a post links to a task, and which fields a task edit changes. Skipped
without node."""

from typing import Any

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

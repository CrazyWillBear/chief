"""How schedules read to the owner: one line each, and a block that caps them."""

from chief.persistence.models import ScheduleRow
from chief.schedule_text import ended_note, schedule_line, schedules_block


def schedule(schedule_id: int, command: str | None = None) -> ScheduleRow:
    return ScheduleRow(
        id=schedule_id,
        description=f"job {schedule_id}",
        spec="0 9 * * *",
        wake_channel="web",
        wake_thread="web:chat",
        prompt="" if command else "say hi",
        command=command,
        fresh=False,
    )


def test_block_lists_every_row_when_there_are_few() -> None:
    rows = [schedule(1), schedule(2)]

    block = schedules_block("chat's schedules end with it:", rows)

    lines = block.splitlines()
    assert lines[0] == "chat's schedules end with it:"
    assert [line.split(" -> ")[0] for line in lines[1:]] == [
        "#1 [0 9 * * *] job 1",
        "#2 [0 9 * * *] job 2",
    ]
    assert "more" not in block


def test_block_caps_at_three_then_counts_the_rest() -> None:
    rows = [schedule(i) for i in range(1, 6)]

    lines = schedules_block("header", rows).splitlines()

    assert len(lines) == 5
    assert lines[1].startswith("#1 ") and lines[3].startswith("#3 ")
    assert lines[-1] == "and 2 more"


def test_block_with_no_limit_lists_all() -> None:
    rows = [schedule(i) for i in range(1, 6)]

    lines = schedules_block("header", rows, None).splitlines()

    assert len(lines) == 6
    assert all("more" not in line for line in lines)


def test_multiline_command_stays_on_one_line() -> None:
    rows = [schedule(7, command="echo one\necho two")]

    lines = schedules_block("header", rows).splitlines()

    assert len(lines) == 2
    assert lines[1] == "#7 [0 9 * * *] job 7 -> runs `echo one echo two`"


def test_line_names_what_a_schedule_does() -> None:
    fresh = ScheduleRow(
        id=3,
        description="brief",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:other",
        prompt="hi",
        command=None,
        fresh=True,
    )

    assert schedule_line(fresh) == "#3 [@every 60] brief -> wakes web:other (fresh)"


def test_an_ended_note_names_what_ended_and_is_empty_for_none() -> None:
    assert ended_note("web:a", []) == ""
    assert ended_note("web:a", [schedule(7)]) == (
        "web:a's schedules that ended:\n#7 [0 9 * * *] job 7 -> wakes web:chat"
    )


def test_an_ended_note_lists_an_empty_command_as_a_wake() -> None:
    assert ended_note("web:a", [schedule(7, command="")]) == (
        "web:a's schedules that ended:\n#7 [0 9 * * *] job 7 -> wakes web:chat"
    )


def test_an_ended_note_caps_wakes_and_commands_apart() -> None:
    wakes = [schedule(i) for i in range(1, 5)]
    commands = [schedule(i, command="ls") for i in range(5, 8)]

    assert ended_note("web:a", wakes + commands).splitlines() == [
        "web:a's schedules that ended:",
        "#1 [0 9 * * *] job 1 -> wakes web:chat",
        "#2 [0 9 * * *] job 2 -> wakes web:chat",
        "#3 [0 9 * * *] job 3 -> wakes web:chat",
        "and 1 more",
        "web:a's scheduled commands that ended:",
        "#5 [0 9 * * *] job 5 -> runs `ls`",
        "#6 [0 9 * * *] job 6 -> runs `ls`",
        "#7 [0 9 * * *] job 7 -> runs `ls`",
    ]

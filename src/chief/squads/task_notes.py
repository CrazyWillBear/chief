"""Notes on tasks: what a task keeps of them, and what a finish writes."""

from dataclasses import replace

from chief.persistence.tasks import SquadTask, TaskNote
from chief.squads.text import SquadError, limited

NOTE_CHARS = 300
RESULT_CHARS = 2_000  # a completion note, which dependent tasks receive
KEPT_NOTES = 100  # per task; the oldest go first


def with_note(before: SquadTask, after: SquadTask, note: TaskNote) -> SquadTask:
    """Add a change's note to the task it changed.

    Args:
        before: The task before the change.
        after: The task as the change leaves it.
        note: The note, stripped; a blank one is no note.

    Returns:
        The changed task, with the note as its completion note if it became done.

    Raises:
        SquadError: If the note is too long, or anyone but the owner finishes the
            task without one.
    """
    if after.status == "done" and before.status != "done":
        if not note.text and note.author is not None:
            raise SquadError("finish the task with a `note` saying what it ended with")
        limited(note.text, RESULT_CHARS, "completion note")
        return finished(after, note)
    limited(note.text, NOTE_CHARS, "note")
    return _noted(after, note) if note.text else after


def finished(task: SquadTask, note: TaskNote) -> SquadTask:
    """Mark a task done with its completion note, which is also its result.

    Args:
        task: The task.
        note: The completion note; a blank one leaves the task with no result.
    """
    done = replace(task, status="done", result=note.text)
    return _noted(done, note) if note.text else done


def _noted(task: SquadTask, note: TaskNote) -> SquadTask:
    return replace(task, notes=(*task.notes, note)[-KEPT_NOTES:])

"""Build a monitor's match predicate from the tool's three creation forms.

Kept separate from the tool dispatch so ``tools.py`` stays about actions and
this stays about the pattern/instruction/classifier shapes and their validation.
"""

import re
from collections.abc import Callable
from typing import Any

from chief.classifiers import ClassifierDef

# The `message.inbound` payload keys a `pattern` monitor can match on — see
# Dispatcher._publish_inbound. A pattern searches exactly ONE of these, so a
# field outside the set would match "" forever and never fire (#235).
MATCHABLE_FIELDS = ("text", "sender", "thread_key")


def scope_values(scope: Any) -> dict[str, str]:
    """Extract the usable scope entries: non-empty ``sender``/``thread_key`` only.

    Args:
        scope: A predicate's raw ``scope`` value; anything but a dict is empty.

    Returns:
        The usable entries by field name.
    """
    # One source of truth for "does this row have a scope", so the boot sweep
    # and the runtime check can't disagree about an empty or malformed one.
    if not isinstance(scope, dict):
        return {}
    return {f: str(scope[f]) for f in ("sender", "thread_key") if scope.get(f)}


def is_unscoped_classifier(predicate: dict[str, Any]) -> bool:
    """Report whether a predicate is a classifier with no usable scope.

    Args:
        predicate: The monitor's predicate.

    Returns:
        True for an unscoped classifier, which would feed any sender to a model.
    """
    kind_is_classifier = predicate.get("kind") == "classifier"
    return kind_is_classifier and not scope_values(predicate.get("scope"))


def in_scope(predicate: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Report whether an event is one the monitor is allowed to read.

    A classifier predicate without a usable scope matches nothing, and a code
    predicate with no scope matches anything.

    Args:
        predicate: The monitor's predicate.
        payload: The event payload.

    Returns:
        True if the event's scoped field equals the scope value, ignoring case.
    """
    # Fail closed: a row written before the scope rule (or by any other path)
    # can't leak while it waits to be disabled at load. Two scope fields at
    # once is likewise dead: creation forbids it, so such a row was
    # hand-written and honouring either half would silently drop the other.
    wanted = scope_values(predicate.get("scope"))
    if len(wanted) != 1:
        # No scope at all is fine for a local regex, and only for that.
        return not wanted and predicate.get("kind") == "code"
    field, value = next(iter(wanted.items()))
    return str(payload.get(field, "")).lower() == value.lower()


def chat_predicate(thread_key: str) -> dict[str, Any]:
    """Build the predicate that matches every message in one chat, and no other.

    Args:
        thread_key: The chat's thread. Not its sender: in a group that is whoever
            spoke, and one person can speak in several chats.
    """
    pattern = f"^{re.escape(thread_key)}$"
    return {"kind": "code", "field": "thread_key", "pattern": pattern}


def watches_only(predicate: dict[str, Any], thread_key: str) -> bool:
    """Report whether a monitor is for one chat alone.

    One on that person as the sender counts too, though it also fires on what they
    say in a group; one that names several people does not.

    Args:
        predicate: The monitor's predicate.
        thread_key: The chat's thread.
    """
    if predicate.get("kind") == "classifier":
        scope = scope_values(predicate.get("scope"))
        return [v.lower() for v in scope.values()] == [thread_key.lower()]
    if predicate.get("field") not in ("sender", "thread_key"):
        return False
    pattern = str(predicate.get("pattern", ""))
    # Undoes ``re.escape``; a pattern with any real regex in it stays unequal.
    literal = re.sub(r"\\(\W)", r"\1", pattern).lower()
    # ``a+b`` unescaped reads the same but never matches it, so it must match too.
    return literal == f"^{thread_key.lower()}$" and bool(
        re.search(pattern, thread_key, re.I)
    )


def build_predicate(
    pattern: str | None,
    instruction: str | None,
    classifier: str | None,
    fire_label: str | None,
    field: str | None,
    classifier_def: Callable[[str], ClassifierDef | None],
    scope_sender: str | None = None,
    scope_thread: str | None = None,
) -> dict[str, Any] | str:
    """Build a monitor's predicate from the tool's creation forms.

    Exactly one of pattern/instruction/classifier must be given; ``field`` only
    applies to the pattern form and ``fire_label`` only to the classifier one;
    a named classifier needs a declared fire_label,
    or none when it names its yes label (``counts_as_yes``) and that is the one.
    A classifier form must also be scoped to one sender or one thread; a pattern
    takes no scope.

    Args:
        pattern: Regex to search ``field`` for.
        instruction: Yes/no judgment for the built-in wake-judge classifier.
        classifier: Name of a categorical classifier.
        fire_label: The classifier label that fires the monitor.
        field: Event field ``pattern`` matches; defaults to ``text``.
        classifier_def: Looks a classifier up by name.
        scope_sender: The one sender a classifier monitor may read.
        scope_thread: The one thread_key a classifier monitor may read.

    Returns:
        The predicate dict, or an ``error: ...`` string if the forms are invalid.
    """
    # A classifier sends the event payload to a model, so an unscoped one would
    # feed every stranger's words to the judge. A pattern is local regex over
    # one field — nothing leaves the machine — so it needs no scope.
    forms = [pattern, instruction, classifier]
    if sum(form is not None for form in forms) != 1:
        return "error: give exactly one of pattern, instruction, or classifier"
    if field is not None and pattern is None:
        return "error: field only applies to the pattern form"
    if fire_label is not None and classifier is None:
        return "error: fire_label only applies to the classifier form"
    if field is not None and field not in MATCHABLE_FIELDS:
        return (
            f"error: '{field}' is not a matchable event field "
            f"({', '.join(MATCHABLE_FIELDS)})"
        )
    # Whitespace-only is no scope at all: it would build a monitor that reports
    # success and can never match, which is a dead security control.
    scope_sender = (scope_sender or "").strip() or None
    scope_thread = (scope_thread or "").strip() or None
    if scope_sender and scope_thread:
        return "error: give one of scope_sender or scope_thread, not both"
    scope = (
        {"sender": scope_sender}
        if scope_sender
        else {"thread_key": scope_thread}
        if scope_thread
        else None
    )
    if pattern is not None:
        if scope is not None:
            return (
                "error: scope only applies to the instruction and classifier "
                "forms; a pattern matches a contact with field=sender"
            )
        try:
            re.compile(pattern)
        except re.error as exc:
            return f"error: pattern is not a valid regex ({exc})"
        return {"kind": "code", "field": field or "text", "pattern": pattern}
    if classifier is not None:
        definition = classifier_def(classifier)
        if definition is None:
            return f"error: unknown classifier '{classifier}'"
        yes = definition.counts_as_yes
        if yes and fire_label and fire_label != yes:
            return (
                f"error: '{classifier}' counts {yes} as yes, so fire_label must be "
                f"{yes} or left out"
            )
        fire_label = fire_label or yes
        if not fire_label:
            return "error: classifier needs a fire_label"
        if fire_label not in definition.labels:
            return (
                f"error: fire_label '{fire_label}' is not a declared label "
                f"of '{classifier}' ({', '.join(definition.labels)})"
            )
    if scope is None:
        return (
            "error: a classifier monitor must be scoped to whose messages it "
            "may read — give scope_sender (one contact's handle, number, or "
            "email) or scope_thread (one thread_key, e.g. a group chat). The "
            "value must equal the event field exactly (+16505551212, not "
            "650-555-1212). Ask the owner which contact or group; don't guess."
        )
    if instruction is not None:
        return {
            "kind": "classifier",
            "classifier": "wake-judge",
            "fire_label": "YES",
            "instruction": instruction,
            "scope": scope,
        }
    return {
        "kind": "classifier",
        "classifier": classifier,
        "fire_label": fire_label,
        "scope": scope,
    }

"""Which monitors watch one chat and nothing else."""

import pytest

from chief.monitors.predicate import chat_predicate, watches_only

PERSON = "+15550001111"
EMAIL = "a.b+c@example.com"
GROUP = "0123456789abcdef0123456789abcdef"


def code(field: str, pattern: str) -> dict[str, object]:
    return {"kind": "code", "field": field, "pattern": pattern}


def judged(**scope: str) -> dict[str, object]:
    return {"kind": "classifier", "classifier": "wake-judge", "scope": scope}


@pytest.mark.parametrize("thread", [PERSON, EMAIL, GROUP])
def test_a_chats_own_predicate_watches_only_it(thread: str) -> None:
    assert watches_only(chat_predicate(thread), thread)
    assert not watches_only(chat_predicate(thread), "+15550002222")


@pytest.mark.parametrize(
    ("predicate", "thread"),
    [
        (code("sender", r"^\+15550001111$"), PERSON),
        (code("thread_key", f"^{GROUP.upper()}$"), GROUP),
        (code("sender", r"^a.b\+c@example.com$"), EMAIL),
        (judged(sender=PERSON), PERSON),
        (judged(thread_key=GROUP.upper()), GROUP),
    ],
)
def test_one_chats_monitor_is_recognised(
    predicate: dict[str, object], thread: str
) -> None:
    assert watches_only(predicate, thread)


@pytest.mark.parametrize(
    "predicate",
    [
        code("sender", r"^(\+15550001111|friend@example\.com)$"),
        code("sender", r"\+15550001111"),
        code("sender", r"^\+\d+$"),
        code("text", r"^\+15550001111$"),
        judged(),
        judged(sender=PERSON, thread_key=PERSON),
        judged(sender="+15550002222"),
    ],
)
def test_a_monitor_for_more_or_other_chats_is_not(predicate: dict[str, object]) -> None:
    assert not watches_only(predicate, PERSON)


def test_an_unescaped_plus_never_matches_the_address_so_it_is_no_watch() -> None:
    assert not watches_only(code("sender", "^a.b+c@example.com$"), EMAIL)

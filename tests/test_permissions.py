"""The ``permissions`` block: reading it, adding groups up, and copying it."""

import pytest
import yaml

from chief.permissions import (
    NARROWEST,
    Permissions,
    defaults,
    kept_by_copy,
    read_permissions,
    widest,
)


@pytest.mark.parametrize(
    ("text", "found", "problem"),
    [
        ("{}", Permissions(), None),
        ("{chats: all}", Permissions(chats="all"), None),
        ("{internet: ask}", Permissions(internet="ask"), None),
        # YAML 1.1 reads these two as booleans.
        ("{internet: no}", Permissions(internet="no"), None),
        ("{internet: yes}", Permissions(internet="yes"), None),
        ("{internet: 'no', chats: own}", Permissions("own", "no"), None),
        ("{internet: maybe, chats: all}", Permissions("all", "no"), "internet must be"),
        ("{internet: [yes]}", Permissions(internet="no"), "internet must be"),
        ("{internet: 1}", Permissions(internet="no"), "internet must be"),
        ("{chats: yes, internet: yes}", Permissions("own", "yes"), "chats must be"),
        ("{files: any}", Permissions(files="any"), None),
        ("{files: all, chats: all}", Permissions("all", files="own"), "files must be"),
        ("{later: yes, internet: yes}", Permissions(internet="yes"), "unknown later"),
        ("[internet]", NARROWEST, "must be a mapping"),
        ("", NARROWEST, "must be a mapping"),
    ],
)
def test_a_bad_entry_counts_as_its_narrowest_and_leaves_the_others(
    text: str, found: Permissions, problem: str | None
) -> None:
    got, said = read_permissions(yaml.safe_load(text))
    assert got == found
    assert said is None if problem is None else problem in str(said)


def test_groups_only_give() -> None:
    guests, owners = defaults(other_people=True), defaults(other_people=False)
    assert widest([], other_people=True) == guests == Permissions("own", "ask", "own")
    assert widest([], other_people=False) == owners == Permissions("own", "ask", "any")
    narrow = Permissions("own", "no", "own")
    assert widest([narrow], other_people=True) == guests
    assert widest([narrow], other_people=False) == owners
    both = [Permissions(internet="yes", files="any"), Permissions("all", "no")]
    assert widest(both, other_people=True) == Permissions("all", "yes", "any")


@pytest.mark.parametrize(
    ("own", "copied"),
    [
        (Permissions(), {}),
        (Permissions("all", "yes"), {}),
        (Permissions("own", "no"), {"chats": "own", "internet": "no"}),
        (Permissions(files="own"), {"files": "own"}),
        # The new chat may be one with other people, where that is wider.
        (Permissions(files="any"), {}),
        # It may hold back a group of the maker's that the new chat gets too.
        (Permissions("all", "ask"), {"internet": "ask"}),
    ],
)
def test_a_made_chat_copies_what_is_no_wider_than_the_default(
    own: Permissions, copied: dict[str, str]
) -> None:
    assert kept_by_copy(own) == copied

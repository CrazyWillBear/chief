"""Resolving a name the owner or an agent types to a squad's session."""

import pytest

from chief.persistence.squads import Squad
from chief.squads.roster import free_name, key_in
from chief.squads.text import SquadError, clean_name

SITE = Squad(
    id=1,
    name="site",
    leader="web:lead",
    leader_made=False,
    key="k",
    members={"web:a": False},
)


@pytest.mark.parametrize(
    ("who", "key"),
    [
        ("a", "web:a"),
        ("web:a", "web:a"),
        ("lead", "web:lead"),
        ("web:lead", "web:lead"),
    ],
)
def test_a_short_name_or_a_thread_key_finds_the_session(who: str, key: str) -> None:
    assert key_in(SITE, who) == key


def test_a_session_outside_the_squad_is_refused() -> None:
    with pytest.raises(SquadError, match="nobody is not in squad site"):
        key_in(SITE, "nobody")


@pytest.mark.parametrize(
    "name", ["Owner", "THE  owner", "everyOne", " All ", "You", "you", "YOU"]
)
def test_a_name_chief_uses_itself_is_refused_in_any_case(name: str) -> None:
    with pytest.raises(SquadError, match="chief uses that name itself"):
        clean_name(name)
    with pytest.raises(SquadError, match="chief uses that name itself"):
        free_name([], name)


def test_a_name_that_only_holds_one_of_chiefs_is_kept() -> None:
    assert clean_name("  all  hands ") == "all hands"

"""Look squads up by name or by session, over the list the store returns."""

from collections.abc import Sequence

from chief.persistence.squads import Squad
from chief.squads.text import WEB_PREFIX, SquadError, clean_name, short_name


def squad_of(squads: Sequence[Squad], thread_key: str) -> Squad | None:
    """Find the squad a thread leads or belongs to.

    Args:
        squads: Every squad.
        thread_key: The thread.
    """
    return next(
        (s for s in squads if thread_key == s.leader or thread_key in s.members), None
    )


def squad_for(squads: Sequence[Squad], thread_key: str) -> Squad:
    """Find the squad a session leads or belongs to, or refuse.

    Args:
        squads: Every squad.
        thread_key: The session.

    Raises:
        SquadError: If the session is in no squad.
    """
    if (squad := squad_of(squads, thread_key)) is None:
        raise SquadError("this session is not in a squad")
    return squad


def made_by(squad: Squad) -> list[str]:
    """The sessions in a squad that were created for it, leader first.

    Args:
        squad: The squad.
    """
    roles = {squad.leader: squad.leader_made, **squad.members}
    return [key for key, is_made in roles.items() if is_made]


def find(squads: Sequence[Squad], name: str) -> Squad:
    """Find a squad by name, ignoring case.

    Args:
        squads: Every squad.
        name: The name asked for.

    Returns:
        The squad.

    Raises:
        SquadError: If there is none; the message lists those there are.
    """
    for squad in squads:
        if squad.name.casefold() == name.casefold():
            return squad
    known = ", ".join(squad.name for squad in squads) or "none"
    raise SquadError(f"no squad called {name!r} (squads: {known})")


def key_in(squad: Squad, who: str) -> str:
    """Find a session a squad leads or has as a member, by name or thread key.

    Args:
        squad: The squad.
        who: The session's short name, or its thread key.

    Returns:
        The session's thread key.

    Raises:
        SquadError: If the session is not in the squad.
    """
    inside = (squad.leader, *squad.members)
    key = who if who in inside else WEB_PREFIX + who
    if key not in inside:
        raise SquadError(f"{short_name(who)} is not in squad {squad.name}")
    return key


def check_free(
    squads: Sequence[Squad], thread_key: str, into: Squad | None = None
) -> None:
    """Refuse a thread that is already in a squad.

    Args:
        squads: The squads it may not be in.
        thread_key: The thread.
        into: The squad it is to join, if it is joining one.

    Raises:
        SquadError: Naming the squad it is in.
    """
    if (squad := squad_of(squads, thread_key)) is None:
        return
    name = short_name(thread_key)
    # Told to take it out of its own squad, an agent would lose it its tasks.
    if into is not None and squad.id == into.id:
        raise SquadError(f"{name} is already in {squad.name}")
    if thread_key == squad.leader:
        raise SquadError(f"{name} leads {squad.name}")
    raise SquadError(f"{name} is in {squad.name}. Take it out first")


def free_name(squads: Sequence[Squad], name: str | None) -> str:
    """Check a squad name against the others, or generate one.

    Args:
        squads: The other squads.
        name: The name asked for; None picks the first free ``squad-<n>``.

    Returns:
        The name to store.

    Raises:
        SquadError: If the name is taken or can't be used.
    """
    taken = {squad.name.casefold() for squad in squads}
    if name is None:
        n = 1
        while f"squad-{n}" in taken:
            n += 1
        return f"squad-{n}"
    name = clean_name(name)
    if name.casefold() in taken:
        raise SquadError(f"there is already a squad called {name}")
    return name

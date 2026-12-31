"""What the owner's choice for a chat's tool comes to in the chat's settings file.

The owner picks On, Ask or Off, or ``default`` for what the chat's permission groups
give. On or Ask leaves to a group what the group gives, so it goes when the group does.
"""

from chief.persistence.session_files import ToolPlace

STATES = ("off", "ask", "on")  # from narrowest to widest
DEFAULT = "default"


def widens(before: str, after: str) -> bool:
    """Tell whether a chat may do more with a tool in one state than in another.

    Args:
        before: The state it has.
        after: The state it would have.
    """
    return STATES.index(after) > STATES.index(before)


def places(want: str, base: str, *, sends: bool) -> tuple[ToolPlace, ...]:
    """Say which entries make a tool ``want`` in a chat, for ``SessionFiles.set_tools``.

    Args:
        want: The state it is to have, or ``default``.
        base: The state its groups give it.
        sends: Whether it is ``send_msg`` in a chat with other people, which asks until
            the owner lets it message their own chats.
    """
    if want == "off":
        return ("off",)
    if want in (base, DEFAULT):
        return ()
    offered: tuple[ToolPlace, ...] = ("on",) if base == "off" else ()
    if want == "ask":
        return (*offered, "ask")
    return (*offered, "unasked") if sends else offered

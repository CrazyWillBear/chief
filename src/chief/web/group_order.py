"""The order the Permission groups page shows the groups in, and its tick boxes."""

from collections.abc import Mapping, Sequence
from typing import Any

#: Where the shipped groups start, from most to least permissions.
STARTING_ORDER = ("full", "developer", "file-ops", "memory", "basic", "texting")
# How many powerful tools a group offers, then how many tools.
Weight = tuple[int, int]


def starting_place(
    order: Sequence[str], weights: Mapping[str, Weight], new: Weight
) -> int:
    """Return where a new group goes: above the first one with fewer tools.

    Powerful tools count first; between groups with as many, all tools do.

    Args:
        order: The groups from top to bottom.
        weights: Each one's (powerful tools, all tools).
        new: The new group's.
    """
    lower = (at for at, name in enumerate(order) if weights[name] < new)
    return next(lower, len(order))


def ordered(
    saved: object, names: Sequence[str], weights: Mapping[str, Weight]
) -> list[str]:
    """Return every group from top to bottom.

    Args:
        saved: The file's ``tool_list_order``, whatever it holds.
        names: The groups there are.
        weights: Each one's (powerful tools, all tools).

    Returns:
        The saved names that exist, with each group they leave out at its
        starting place.
    """
    listed = saved if isinstance(saved, list) else []
    order = list(dict.fromkeys(name for name in listed if name in names))
    for at, name in reversed([*enumerate(STARTING_ORDER)]):
        if name in names and name not in order:
            below = [n for n in STARTING_ORDER[at + 1 :] if n in order]
            order.insert(order.index(below[0]) if below else len(order), name)
    for name in names:
        if name not in order:
            order.insert(starting_place(order, weights, weights[name]), name)
    return order


def group_choices(chosen: Sequence[str], known: Sequence[str]) -> list[dict[str, Any]]:
    """Return the tick boxes for picking groups: the known ones and those chosen.

    Args:
        chosen: The groups picked now; one no longer known is marked missing.
        known: The groups that can be used.
    """
    return [
        {"name": name, "chosen": name in chosen, "missing": name not in known}
        for name in sorted({*known, *chosen})
    ]

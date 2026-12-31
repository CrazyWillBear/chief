"""What a chat's ``tools`` block in its Settings.yaml says, entry by entry."""

from collections.abc import Mapping

from chief.config.schema import FULL, TEXTING

# None when the chat has none.
Block = Mapping[str, object] | None


def set_names(block: Block, *, other_people: bool) -> list[str]:
    """Return the list names a ``tools`` block picks, or the default one.

    Args:
        block: The block.
        other_people: Whether the chat reaches anyone but the owner.
    """
    if block is None or "set" not in block:
        return [TEXTING if other_people else FULL]
    value = block["set"]
    return [str(name) for name in value] if isinstance(value, list) else [str(value)]


def added_tools(block: Block) -> list[str]:
    """Return the tool names a ``tools`` block adds to its lists.

    Args:
        block: The block.
    """
    on = (block or {}).get("on")
    return list(on) if isinstance(on, list) else []


def off_tools(block: Block) -> dict[str, str]:
    """Return the tools a ``tools`` block takes away, each with who took it.

    Args:
        block: The block.
    """
    off = (block or {}).get("off")
    return dict(off) if isinstance(off, dict) else {}

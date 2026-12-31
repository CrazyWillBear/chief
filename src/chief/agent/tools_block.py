"""Reads the ``tools`` block of a chat's Settings.yaml (``chief.agent.tool_sets``)."""

from collections.abc import Mapping

from chief.config.schema import FULL, TEXTING

#: The block, None when the chat has none.
Block = Mapping[str, object] | None


def set_names(block: Block, *, other_people: bool) -> list[str]:
    """Return the permission groups a block names, or the default one.

    Args:
        block: The block.
        other_people: Whether the chat reaches anyone but the owner.
    """
    if block is None or "set" not in block:
        return [TEXTING if other_people else FULL]
    value = block["set"]
    return [str(name) for name in value] if isinstance(value, list) else [str(value)]


def tools_named(block: Block, key: str) -> list[str]:
    """Return the tool names under one key of a block, such as ``on``.

    Args:
        block: The block.
        key: The key.
    """
    names = (block or {}).get(key)
    return list(names) if isinstance(names, list) else []


def tools_off(block: Block) -> dict[str, str]:
    """Return what a block takes away, each with who took it.

    Args:
        block: The block.
    """
    off = (block or {}).get("off")
    return dict(off) if isinstance(off, dict) else {}

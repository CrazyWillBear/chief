"""Create a session with its model and effort already chosen."""

from collections.abc import Mapping, Sequence
from typing import Any

from chief.agent.manager import SessionManager
from chief.config.schema import FULL, TEXTING
from chief.hooks.pretool import SessionMadeHook
from chief.permissions import narrower
from chief.policy import INTERNAL_PREFIXES
from chief.provider.model_names import validate_model_name
from chief.provider.sampling import DEFAULT


async def create_seeded(
    manager: SessionManager,
    aliases: frozenset[str],
    thread_key: str,
    channel: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    stream_policy: dict[str, Any] | None = None,
) -> bool:
    """Register a thread, seeding a new one's model and effort.

    Args:
        manager: Creates the session.
        aliases: Configured model aliases ``model`` may name.
        thread_key: Thread to register.
        channel: Channel the thread belongs to.
        model: The model it runs on; None follows the default.
        effort: Its reasoning effort; None or ``default`` follows the model's.
        stream_policy: See :meth:`SessionManager.create`.

    Returns:
        True when the session is new. An existing one keeps its model and effort.

    Raises:
        UnknownModelError: If ``model`` could not run; nothing is created.
    """
    name = None
    if model is not None:
        name = validate_model_name(
            model, aliases=aliases, default_model=manager.default_model
        )
    if not await manager.create(thread_key, channel, stream_policy=stream_policy):
        return False
    if name:
        await manager.set_model(thread_key, channel, name)
    if effort and effort != DEFAULT:
        await manager.set_effort(thread_key, channel, effort)
    manager.announce_created()
    return True


async def _owners_alone(manager: SessionManager, thread_key: str) -> bool:
    """Tell whether a thread's chat reaches only the owner."""
    return manager.owner_only(await manager.channel(thread_key) or "", thread_key)


async def copied_limits(
    manager: SessionManager,
    limits: dict[str, object],
    maker: str,
    thread_key: str,
    channel: str,
    groups: Sequence[str] = (),
    has: Sequence[str] = (),
    or_makers: bool = False,
) -> dict[str, object]:
    """Return what a chat ``maker`` makes gets of ``maker``'s limits.

    Args:
        manager: Tells which chats reach other people.
        limits: The maker's own, from :meth:`SessionFiles.limits_of`.
        maker: The session making the chat.
        thread_key: The chat it makes.
        channel: That chat's channel.
        groups: The permission groups it starts with, if its squad names any.
        has: The maker's own, read with ``limits``.
        or_makers: See :func:`create_made`.

    Raises:
        PermissionError: If a maker with other people in its chat makes an owner's,
            or one keyed ``web:`` or ``cli:`` on any channel, or has none of
            ``groups`` and not ``or_makers``.
    """
    block = limits.get("tools")
    tools = dict(block) if isinstance(block, dict) else {}
    owners = manager.owner_only(channel, thread_key)
    # An unknown maker has no channel, which counts as a chat with other people.
    guests = not await _owners_alone(manager, maker)
    if guests:
        if owners or thread_key.startswith(INTERNAL_PREFIXES):
            raise PermissionError(
                "this chat has other people in it, so it can't make a chat of the "
                "owner's"
            )
        # By name, since its default is in no file.
        lists = manager.tool_sets.chosen(maker, other_people=True)
        tools.setdefault("set", lists)
    elif not owners:
        # Only the owner gives other people more than this.
        tools["set"] = [TEXTING]
        tools.pop("on", None)
    elif "set" not in tools:
        # They do nothing here, but would count once the chat names a list.
        tools.pop("on", None)
    if groups:
        tools = _with_groups(manager, tools, groups, has, maker, or_makers)
    elif "set" in tools and FULL in _names(tools["set"]):
        # What was put on top of ``full`` is for that one chat.
        tools["set"] = [FULL]
        tools.pop("on", None)
    rest = {key: value for key, value in limits.items() if key != "tools"}
    # What the maker has may be in no file: its squad holds it, or no group gives it.
    held = manager.tool_sets.permissions(
        maker, other_people=guests, cut_off=manager.squads.cut_off(maker)
    )
    given = manager.tool_sets.given(tools or None, other_people=not owners)
    if less := narrower(held, given):
        copied = rest.get("permissions")
        rest["permissions"] = {**(copied if isinstance(copied, dict) else {}), **less}
    return {**rest, "tools": tools} if tools else rest


async def create_made(
    manager: SessionManager,
    aliases: frozenset[str],
    thread_key: str,
    channel: str,
    maker: str | None,
    on_made: SessionMadeHook | None,
    *,
    model: str | None = None,
    effort: str | None = None,
    stream_policy: dict[str, Any] | None = None,
    groups: Sequence[str] = (),
    or_makers: bool = False,
) -> bool:
    """Create a session a session makes, copying the maker's limits to it.

    The new session gets the maker's limits (:func:`copied_limits`), then the maker
    is recorded and the ``session_made`` hooks run. Without a maker, it is only
    created. A maker with other people in its chat makes only chats with other
    people, each held to the permission groups the maker is held to. An owner's chat
    makes one with other people on ``texting`` alone. With ``groups``, the new session
    is offered only those its maker may pass on (:func:`_with_groups`); without a maker,
    all of them. A maker on ``full`` passes on ``full`` alone (:func:`left_behind`).

    Args:
        manager: Creates the session.
        aliases: Configured model aliases ``model`` may name.
        thread_key: Thread to register.
        channel: Channel the thread belongs to.
        maker: The session making it, or None for none.
        on_made: Runs once the maker is recorded, with the new and maker keys.
        model: See :func:`create_seeded`.
        effort: See :func:`create_seeded`.
        stream_policy: See :func:`create_seeded`.
        groups: The permission group names the new session starts with; empty
            for none.
        or_makers: A maker that lacks some of ``groups`` and may pass on none that
            gives a tool gives the new session its own, or ``full`` alone if it is on
            that, rather than being refused.

    Returns:
        True when the session is new.

    Raises:
        UnknownModelError: If ``model`` could not run; nothing is created.
        OSError: If the maker's limits cannot be read or saved, or it may not make
            this chat (``PermissionError``); nothing is created.
    """
    limits: dict[str, object] = {}
    has: list[str] = []
    if maker is not None:
        guests = not await _owners_alone(manager, maker)
        # No await between, and in this order: a bad block counts as ``full`` here, and
        # ``limits_of`` then refuses it.
        has = manager.tool_sets.chosen(maker, other_people=guests)
        limits = manager.files.limits_of(maker)
    if (maker is None and not groups) or await manager.channel(thread_key) is not None:
        return await create_seeded(
            manager,
            aliases,
            thread_key,
            channel,
            model=model,
            effort=effort,
            stream_policy=stream_policy,
        )
    if maker is None:
        limits = {"tools": {"set": list(groups)}}
    else:
        limits = await copied_limits(
            manager, limits, maker, thread_key, channel, groups, has, or_makers
        )
    # The limits go in before the row, so a chat that exists always has them.
    try:
        manager.files.set_limits(thread_key, limits)
        created = await create_seeded(
            manager,
            aliases,
            thread_key,
            channel,
            model=model,
            effort=effort,
            stream_policy=stream_policy,
        )
    except Exception:
        if await manager.channel(thread_key) is None:
            manager.files.remove(thread_key)
        raise
    if not created:
        return False
    if maker is not None:
        await manager.set_made_by(thread_key, maker)
        if on_made is not None:
            await on_made(thread_key, maker)
    return True


def _names(chosen: object) -> list[object]:
    """The permission groups a ``set`` names, which may be one name alone."""
    return chosen if isinstance(chosen, list) else [chosen]


def left_behind(
    manager: SessionManager,
    limits: Mapping[str, object],
    *,
    guests: bool,
    owners: bool,
) -> list[str]:
    """Name what a chat on ``full`` has besides, which a chat it makes doesn't get.

    Args:
        manager: Tells what ``full`` leaves out now.
        limits: The chat's own, from :meth:`SessionFiles.limits_of`.
        guests: Whether it has other people in it.
        owners: Whether the chat it makes is the owner's alone.

    Returns:
        Its other permission groups, then the tools it adds. Empty when it is not on
        ``full``, or the new chat starts on ``texting`` anyway.
    """
    block = limits.get("tools")
    if not isinstance(block, dict) or not (guests or owners):
        return []
    chosen = _names(block.get("set", TEXTING if guests else FULL))
    if FULL not in chosen:
        return []
    on = [] if manager.tool_sets.full_is_everything else block.get("on") or []
    return [str(name) for name in (*chosen, *on) if name != FULL]


def _with_groups(
    manager: SessionManager,
    tools: dict[str, object],
    groups: Sequence[str],
    has: Sequence[str],
    maker: str,
    or_makers: bool,
) -> dict[str, object]:
    """Replace a made session's permission groups with those its maker may pass on.

    That is one it has, or whose every tool its own groups offer. With ``or_makers``,
    if none of those gives a tool and it lacks one of ``groups``, its own take their
    place, or ``full`` alone if it is on that.

    Its ``off`` entries stay; its ``on`` tools go, as they are not the groups'.

    Raises:
        PermissionError: If its maker has none of ``groups``, unless ``or_makers``.
    """
    sets = manager.tool_sets
    kept = [name for name in groups if sets.all_of(has, name)]
    # A group that even no group at all covers gives no tool: permissions alone.
    toolless = all(sets.all_of([], name) for name in kept)
    if or_makers and toolless and not set(groups) <= set(has):
        # What was put on top of ``full`` is for that one chat.
        kept = [FULL] if FULL in has else list(has)
    elif not kept:
        raise PermissionError(
            f"{maker} has none of the squad's starting permission groups "
            f"({', '.join(groups)})"
        )
    off = tools.get("off")
    return {"set": kept, "off": off} if off else {"set": kept}

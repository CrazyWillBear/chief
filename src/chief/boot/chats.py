"""Boot phase for setting up chats with other people: the channel and its tool."""

from collections.abc import Set

from chief.boot.monitors import contacts_roster
from chief.boot.squads import Squads
from chief.boot.wiring import Core
from chief.chats.setup import ChatSetup
from chief.chats.tool import register_chat_tool
from chief.config import Config
from chief.gate_surface import owner_notifier
from chief.hooks.pretool import SessionMadeHook
from chief.imessage_chats import IMessageChats
from chief.owner import primary_target


def build_chats(
    core: Core,
    config: Config,
    squads: Squads,
    model_aliases: Set[str],
    on_made: SessionMadeHook,
) -> ChatSetup | None:
    """Give agents ``chat_setup``, where there is a channel to set chats up on.

    Args:
        core: The core services; its registry gets the tool.
        config: Supplies the iMessage settings and the squads' member limit.
        squads: The squads a chat can join.
        model_aliases: Model aliases a made session may use.
        on_made: Runs the session-made hooks for each session the tool makes.

    Returns:
        What sets chats up; None where there is no channel.

    Raises:
        ValueError: If the core has no approval-card path, which every set-up needs.
    """
    if not config.imessage_enabled:
        return None
    if core.ask is None:
        raise ValueError("chat_setup needs the approval-card path, which is not wired")
    channel = IMessageChats(
        config.imessage_db_path,
        contacts_roster(config),
        config.imessage_owner_handles,
        config.imessage_self_handles,
        reads_owners=config.imessage_owner_db_path
        not in (None, config.imessage_db_path),
    )
    setup = ChatSetup(
        channel,
        core.manager,
        core.tool_sets,
        core.monitors,
        squads.service,
        model_aliases,
        on_made,
        config.squads_max_members,
        squads.keeps_cards,
    )
    register_chat_tool(
        core.registry,
        setup,
        ask=core.ask,
        audience=core.manager.owner_only,
        steerable=core.tool_sets.steerable,
        hooks=core.hooks,
        hooks_timeout=config.hooks_timeout_seconds,
        tell_owner=owner_notifier(core.dispatcher, primary_target(config)),
    )
    return setup

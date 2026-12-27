"""Boot phase for squads: the service, its tool, and ``/squad``."""

import logging
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from chief.approvals import ApprovalBroker
from chief.boot.wiring import Core
from chief.card_surface import Elsewhere
from chief.config import Config
from chief.home import code_dir
from chief.hooks.pretool import covered
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.persistence.worktrees import WorktreeStore
from chief.policy import owner_audience
from chief.squads.command import SquadCommand
from chief.squads.repo_git import RepoGit
from chief.squads.roster import squad_of
from chief.squads.service import SquadService
from chief.squads.text import short_name
from chief.squads.tools import register_squad_tool
from chief.squads.worktrees import Worktrees
from chief.tools.shell.service import ShellService

logger = logging.getLogger(__name__)

_SENDER = "chief"


def build_squads(
    core: Core,
    config: Config,
    factory: SessionFactory,
    router: PeerRouter,
    primary: str,
    model_aliases: frozenset[str],
    approvals: ApprovalBroker,
    root: Path,
    blocked: Sequence[Path],
    git: RepoGit,
    shells: ShellService,
) -> SquadCommand:
    """Build the squad service, attach it to the manager, and give agents the tool.

    A member's approval cards show in its leader's thread from here on, and its
    leader is told of its held calls. A member with a worktree has its shell start
    there.

    Args:
        core: The core services; its manager and cards follow the squads, and
            its registry gets the ``squad`` tool.
        config: Supplies the owner's handles and the member limit.
        factory: Opens the database the squads live in.
        router: Delivers chief's own messages to leaders.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.
        approvals: The open approval cards, which the tool's cards join.
        root: The instance dir, which holds the worktrees.
        blocked: ``shell.blocked_paths`` dirs, where no squad's repo may be.
        git: Runs the squads' git in the shell's sandbox.
        shells: The agents' shells.

    Returns:
        The ``/squad`` command over the service.

    Raises:
        ValueError: If the core has no approval-card path; the tool's risky
            steps cannot be asked without it.
    """

    async def tell(channel: str, thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), _SENDER, thread_key, text)
        await router.deliver(message, channel, render(message, _SENDER))

    if core.ask is None:
        raise ValueError(
            "the squad tool needs the approval-card path, which is not wired"
        )
    store = SquadStore(factory)

    async def place(thread_key: str) -> Elsewhere | None:
        squad = squad_of(await store.all(), thread_key)
        if squad is None or squad.leader == thread_key:
            return None
        channel = await core.manager.channel(squad.leader)
        if channel is None:  # no session to show it in: keep it answerable
            return None
        return Elsewhere(channel, squad.leader, short_name(thread_key))

    async def tell_leader(leader: str, text: str) -> None:
        # A leader deleted along with its squad leaves the owner's chat to tell.
        thread = leader if await core.manager.channel(leader) else primary
        await tell(await core.manager.channel(thread) or "", thread, text)

    worktrees = Worktrees(
        store,
        WorktreeStore(factory),
        git,
        root,
        (code_dir(), root, *blocked),
        tell_leader,
    )

    async def changed() -> None:
        await core.cards.refresh()
        try:
            await worktrees.sync()
        except Exception:
            # The squad change itself is stored; the next one tries again.
            logger.exception("failed to update the squads' worktrees")

    service = SquadService(
        store,
        core.manager,
        partial(owner_audience, owner_handles=config.imessage_owner_handles),
        primary,
        model_aliases,
        tell,
        changed,
        worktrees,
    )
    core.manager.set_squads(service)
    shells.start_dir = service.worktree
    core.cards.set_placer(place, tell)
    register_squad_tool(
        core.registry,
        service,
        core.manager,
        send=router.send,
        ask=core.ask,
        cards=core.cards,
        max_members=config.squads_max_members,
    )

    async def carded_less(thread_key: str) -> bool:
        hooks, timeout = core.hooks.covers(), config.hooks_timeout_seconds
        return await covered(hooks, thread_key, timeout, logger)

    return SquadCommand(service, carded_less)

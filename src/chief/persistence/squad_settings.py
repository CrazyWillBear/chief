"""Single-column changes to squads' rows, one commit each."""

from collections.abc import Mapping, Sequence

from sqlalchemy import update

from chief.persistence.board import skip_unread
from chief.persistence.mail import drop_between
from chief.persistence.models import SquadRow
from chief.persistence.proxies import ProxyStore


class SquadSettings(ProxyStore):
    """Sets a squad's name, repo, limit, talk, permission groups and stopped flag."""

    async def rename(self, squad_id: int, name: str) -> None:
        """Rename a squad.

        Args:
            squad_id: The squad.
            name: Its new name.
        """
        async with self._factory() as db:
            await db.execute(
                update(SquadRow).where(SquadRow.id == squad_id).values(name=name)
            )
            await db.commit()
        self._changed()

    async def set_repo(
        self, squad_id: int, repo: str | None, landing: str | None
    ) -> None:
        """Set the repo a squad works on and how its work lands.

        Args:
            squad_id: The squad.
            repo: The repository's top folder.
            landing: The note on how work lands.
        """
        async with self._factory() as db:
            await db.execute(
                update(SquadRow)
                .where(SquadRow.id == squad_id)
                .values(repo=repo, landing=landing)
            )
            await db.commit()
        self._changed()

    async def set_limit(self, squad_id: int, limit: float | None) -> None:
        """Set or clear a squad's spend limit.

        Args:
            squad_id: The squad.
            limit: The limit in dollars; None clears it.
        """
        async with self._factory() as db:
            await db.execute(
                update(SquadRow).where(SquadRow.id == squad_id).values(limit_usd=limit)
            )
            await db.commit()
        self._changed()

    async def set_members_talk(self, squad_id: int, talk: bool) -> None:
        """Let a squad's members talk to each other, or cut them off.

        Cutting them off also drops what is still on its way: every unread group
        post, and unread mail from one member to another. Neither comes back.

        Args:
            squad_id: The squad.
            talk: Whether they may talk; False closes it.
        """
        async with self._factory() as db:
            await db.execute(
                update(SquadRow)
                .where(SquadRow.id == squad_id)
                .values(members_talk=talk)
            )
            if not talk:
                await skip_unread(db, squad_id)
                await drop_between(db, squad_id)
            await db.commit()
        self._changed()

    async def set_permission_groups(self, groups: Mapping[int, Sequence[str]]) -> None:
        """Set the permission groups squads' new members start with, in one commit.

        Args:
            groups: Each squad's group names; empty follows the default. Only
                new members get them.
        """
        async with self._factory() as db:
            for squad_id, names in groups.items():
                await db.execute(
                    update(SquadRow)
                    .where(SquadRow.id == squad_id)
                    .values(permission_groups=list(names) or None)
                )
            await db.commit()
        self._changed()

    async def set_stopped(self, squad_id: int, stopped: bool) -> bool:
        """Hold a squad's members, or let them run again.

        Args:
            squad_id: The squad.
            stopped: Whether its members are held.

        Returns:
            True only when this call changed the flag, so exactly one of several
            racing calls sees True.
        """
        async with self._factory() as db:
            changed = await db.scalar(
                update(SquadRow)
                .where(
                    SquadRow.id == squad_id,
                    SquadRow.stopped.is_distinct_from(stopped),
                )
                .values(stopped=stopped)
                .returning(SquadRow.id)
            )
            await db.commit()
        if changed is None:
            return False
        self._changed()
        return True

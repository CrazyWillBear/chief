"""Single-column changes to a squad's row, one commit each."""

from sqlalchemy import update

from chief.persistence.models import SquadRow
from chief.persistence.proxies import ProxyStore


class SquadSettings(ProxyStore):
    """Sets a squad's name, repo, spend limit and stopped flag."""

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

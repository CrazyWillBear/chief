"""Stopping and resuming a squad: members held, leader told, members woken."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager
from chief.agent.squad_link import STOPPED_TEXT
from chief.budget import Budget
from chief.persistence.db import make_session_factory
from chief.persistence.squads import SquadStore
from chief.squads.service import SquadService
from chief.squads.stopping import SquadStops
from chief.squads.text import SquadError
from tests.squads.test_service import Told, Woken, manager, squads, told, woken

__all__ = ["manager", "squads", "told", "woken"]  # fixtures


@pytest.fixture
def alerts() -> list[str]:
    return []


@pytest.fixture
def budget(engine: AsyncEngine) -> Budget:
    return Budget(make_session_factory(engine), cap_usd=0)


@pytest.fixture
def stops(
    engine: AsyncEngine,
    manager: SessionManager,
    told: Told,
    woken: Woken,
    budget: Budget,
    alerts: list[str],
) -> SquadStops:
    async def tell(channel: str, thread_key: str, text: str, sender: str) -> None:
        told.append((channel, thread_key, text))

    stops = SquadStops(
        SquadStore(make_session_factory(engine)),
        manager,
        tell,
        lambda channel, thread_key: woken.append((channel, thread_key)),
        budget,
        alerts.append,
    )
    budget.set_on_squad_spend(stops.charged)
    return stops


async def _site(squads: SquadService) -> None:
    await squads.create("site", "lead")
    await squads.add("site", "a")
    await squads.add("site", "b")


async def test_stop_holds_the_squad_and_tells_its_leader(
    squads: SquadService, stops: SquadStops, told: Told
) -> None:
    await _site(squads)

    squad, changed = await stops.stop("site", "web:lead")

    assert (squad.name, changed) == ("site", True)
    assert await squads.stop_text("web:a") == STOPPED_TEXT
    assert await squads.stop_text("web:lead") is None
    assert told == [
        (
            "web",
            "web:lead",
            "Squad site was stopped. Its members' turns end at their next tool "
            "step and anything sent to them is held until /squad resume. "
            "You keep working.",
        )
    ]


async def test_stopping_a_stopped_squad_changes_nothing(
    squads: SquadService, stops: SquadStops, told: Told
) -> None:
    await _site(squads)
    await stops.stop("site", "web:lead")
    told.clear()

    _, changed = await stops.stop("site", "web:lead")

    assert changed is False
    assert told == []


async def test_no_name_means_the_squad_this_thread_is_in(
    squads: SquadService, stops: SquadStops
) -> None:
    await _site(squads)

    squad, _ = await stops.stop(None, "web:a")

    assert squad.name == "site"
    assert await squads.stop_text("web:b") == STOPPED_TEXT


async def test_no_name_from_a_thread_in_no_squad_is_refused(
    squads: SquadService, stops: SquadStops
) -> None:
    await _site(squads)

    with pytest.raises(SquadError, match="name a squad: this chat is in none"):
        await stops.stop(None, "web:other")


async def test_an_unknown_squad_is_refused(
    squads: SquadService, stops: SquadStops
) -> None:
    await _site(squads)

    with pytest.raises(SquadError, match="no squad called 'nope'"):
        await stops.stop("nope", "web:lead")


async def test_resume_releases_the_members_wakes_them_and_tells_the_leader(
    squads: SquadService, stops: SquadStops, told: Told, woken: Woken
) -> None:
    await _site(squads)
    await stops.stop("site", "web:lead")
    told.clear()

    _, changed = await stops.resume("site", "web:lead")

    assert changed is True
    assert await squads.stop_text("web:a") is None
    assert sorted(woken) == [("web", "web:a"), ("web", "web:b")]
    assert told == [
        (
            "web",
            "web:lead",
            "Squad site was resumed. Its members get what was held and carry on.",
        )
    ]


async def test_resume_of_a_running_squad_only_wakes_its_members(
    squads: SquadService, stops: SquadStops, told: Told, woken: Woken
) -> None:
    await _site(squads)
    told.clear()

    _, changed = await stops.resume("site", "web:a")

    assert changed is False
    assert told == []
    assert sorted(woken) == [("web", "web:a"), ("web", "web:b")]


async def test_leaving_a_stopped_squad_wakes_only_who_was_held(
    squads: SquadService, stops: SquadStops, woken: Woken
) -> None:
    await _site(squads)
    await squads.add("site", "made-here")
    await stops.stop("site", "web:lead")

    await squads.remove("site", "a")
    assert woken == [("web", "web:a")]

    woken.clear()
    gone = await squads.delete("site", sessions=True)
    assert gone.sessions == ["web:made-here"]
    assert woken == [("web", "web:b")]


async def test_leaving_a_running_squad_wakes_nobody(
    squads: SquadService, woken: Woken
) -> None:
    await _site(squads)

    await squads.remove("site", "a")
    await squads.delete("site")

    assert woken == []


async def test_a_thread_with_no_channel_is_neither_told_nor_woken(
    squads: SquadService,
    stops: SquadStops,
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
    told: Told,
    woken: Woken,
) -> None:
    await _site(squads)

    async def no_channel(thread_key: str) -> None:
        return None

    monkeypatch.setattr(manager, "channel", no_channel)

    _, changed = await stops.stop("site", "web:lead")
    await stops.resume("site", "web:lead")

    assert changed is True
    assert told == []
    assert woken == []


async def test_a_stopped_leaders_prompt_says_its_members_are_held(
    squads: SquadService, stops: SquadStops
) -> None:
    await _site(squads)
    assert "State:" not in await squads.block("web:lead")

    await stops.stop("site", "web:lead")

    assert "State: stopped; members are held until /squad resume" in await squads.block(
        "web:lead"
    )
    assert "State:" not in await squads.block("web:a")


STOPPED_NOTICE = (
    "Squad site was stopped. Its members' turns end at their next tool step and "
    "anything sent to them is held until /squad resume. You keep working."
)


async def test_a_charge_that_reaches_the_limit_holds_the_squad_and_tells_its_owner_once(
    squads: SquadService,
    stops: SquadStops,
    budget: Budget,
    told: Told,
    alerts: list[str],
) -> None:
    await _site(squads)
    squad, _ = await stops.set_limit("site", 1.0, "web:lead")

    await budget.record("web:a", 0.6, squad.key)
    assert await squads.stop_text("web:a") is None

    await budget.record("web:b", 0.5, squad.key)
    assert await squads.stop_text("web:a") == STOPPED_TEXT
    assert await squads.stop_text("web:lead") is None
    assert told == [("web", "web:lead", STOPPED_NOTICE)]
    assert alerts == [
        "Squad site reached its $1.00 limit at $1.10 and was stopped. Raise the "
        "limit with /squad limit site <usd|off>, then /squad resume site."
    ]

    await budget.record("web:a", 0.1, squad.key)
    assert len(alerts) == 1


async def test_resume_is_refused_while_the_squad_is_at_its_limit(
    squads: SquadService, stops: SquadStops, budget: Budget, woken: Woken
) -> None:
    await _site(squads)
    squad, _ = await stops.set_limit("site", 1.0, "web:lead")
    await budget.record("web:a", 1.0, squad.key)
    woken.clear()

    with pytest.raises(SquadError, match=r"at its \$1.00 limit"):
        await stops.resume("site", "web:lead")
    assert await squads.stop_text("web:a") == STOPPED_TEXT
    assert woken == []

    await stops.set_limit("site", None, "web:lead")
    _, changed = await stops.resume("site", "web:lead")
    assert changed is True
    assert await squads.stop_text("web:a") is None


async def test_lowering_the_limit_under_the_spend_holds_the_squad_at_once(
    squads: SquadService, stops: SquadStops, budget: Budget, alerts: list[str]
) -> None:
    await _site(squads)
    squad, _ = await stops.set_limit("site", 5.0, "web:lead")
    await budget.record("web:a", 2.0, squad.key)
    assert await squads.stop_text("web:a") is None

    _, held = await stops.set_limit("site", 1.0, "web:lead")

    assert held is True
    assert await squads.stop_text("web:a") == STOPPED_TEXT
    assert len(alerts) == 1


async def test_a_charge_to_a_squad_deleted_meanwhile_holds_nothing(
    squads: SquadService,
    stops: SquadStops,
    budget: Budget,
    alerts: list[str],
) -> None:
    await _site(squads)
    squad, _ = await stops.set_limit("site", 1.0, "web:lead")
    await squads.delete("site")

    await budget.record("web:a", 5.0, squad.key)

    assert alerts == []


async def test_the_owner_is_told_to_quote_a_squad_name_with_a_space(
    squads: SquadService, stops: SquadStops, budget: Budget, alerts: list[str]
) -> None:
    await squads.create("my site", "lead")
    await squads.add("my site", "a")
    squad, _ = await stops.set_limit("my site", 1.0, "web:lead")

    await budget.record("web:a", 1.0, squad.key)

    assert alerts == [
        "Squad my site reached its $1.00 limit at $1.00 and was stopped. Raise the "
        'limit with /squad limit "my site" <usd|off>, then /squad resume "my site".'
    ]
    with pytest.raises(SquadError) as refused:
        await stops.resume("my site", "web:lead")
    assert str(refused.value) == (
        'squad my site is at its $1.00 limit: raise it with /squad limit "my site" '
        "<usd|off> first"
    )

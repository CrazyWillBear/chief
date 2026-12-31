"""A change to what chief runs on waits for a moment with no turn and no call."""

import asyncio

import pytest

from chief.restart.controller import RestartController
from chief.restart.quiet import NotQuietError, between_turns


def controller(
    drain: float = 0.2, subagents: list[str] | None = None
) -> RestartController:
    restart = RestartController(lambda: None, drain_timeout=drain)

    async def ready(asked: bool) -> bool:
        return True

    running = [] if subagents is None else subagents
    restart.set_subagent_wait(
        lambda: ", ".join(running),
        0.2,
        answering=lambda: False,
        updating=lambda: False,
        ready=ready,
    )
    return restart


async def settle() -> None:
    await asyncio.sleep(0.1)


async def test_it_waits_for_the_running_turn_and_holds_new_ones() -> None:
    restart, order = controller(drain=5), []
    await restart.enter_turn()
    change = asyncio.create_task(between_turns(restart, lambda: order.append("change")))
    await settle()

    async def turn() -> None:
        await restart.enter_turn()
        order.append("next turn")
        restart.leave_turn()

    held = asyncio.create_task(turn())
    await settle()
    assert order == [] and restart.holds_spawns()
    restart.leave_turn()
    await asyncio.wait_for(asyncio.gather(change, held), 5)
    assert order == ["change", "next turn"] and not restart.holds_spawns()


async def test_a_turn_that_does_not_end_stops_the_change_not_the_turn() -> None:
    restart = controller()
    await restart.enter_turn()
    with pytest.raises(NotQuietError, match="still running"):
        await between_turns(restart, lambda: pytest.fail("applied"))
    await asyncio.wait_for(restart.enter_turn(), 1)  # turns are let in again
    assert restart.busy()


async def test_turns_go_on_while_it_waits_for_subagents() -> None:
    subagents = ["researcher"]
    restart = controller(drain=5, subagents=subagents)
    change = asyncio.create_task(between_turns(restart, lambda: "done"))
    await asyncio.sleep(0.05)
    assert restart.holds_spawns()
    await asyncio.wait_for(restart.enter_turn(), 1)
    restart.leave_turn()
    subagents.clear()
    assert await asyncio.wait_for(change, 5) == "done"


async def test_subagents_past_the_limit_stop_it_and_are_named() -> None:
    restart = controller(subagents=["researcher"])
    with pytest.raises(NotQuietError, match="researcher"):
        await between_turns(restart, lambda: pytest.fail("applied"))
    assert not restart.holds_spawns()


@pytest.mark.parametrize("how", ["restart", "shutdown"])
async def test_a_restart_or_shutdown_goes_first(how: str) -> None:
    restart = controller(drain=5)
    await restart.enter_turn()
    change = asyncio.create_task(between_turns(restart, lambda: pytest.fail("applied")))
    await settle()
    restart.request() if how == "restart" else restart.close()
    with pytest.raises(NotQuietError, match="restarting"):
        await asyncio.wait_for(change, 5)


async def test_an_answered_card_nobody_went_on_with_is_waited_for() -> None:
    restart, waiting = controller(drain=5), [True]
    change = asyncio.create_task(
        between_turns(restart, lambda: "done", lambda: bool(waiting))
    )
    await settle()
    assert not change.done()
    waiting.clear()
    assert await asyncio.wait_for(change, 5) == "done"


async def test_a_cards_call_is_waited_for_until_its_outcome_is_stored() -> None:
    restart = controller(drain=5)
    with restart.closing_card():
        change = asyncio.create_task(between_turns(restart, lambda: "done"))
        await settle()
        assert not change.done()
    assert await asyncio.wait_for(change, 5) == "done"

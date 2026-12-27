"""MemberSlots: a squad member's subagent turns share a pool of their own."""

import asyncio

from chief.subagents.slots import MemberSlots

MEMBERS = frozenset({"web:a", "web:b", "web:c"})


async def is_member(thread_key: str) -> bool:
    return thread_key in MEMBERS


async def settle() -> None:
    await asyncio.sleep(0.01)


async def test_a_member_runs_three_at_once_and_the_pool_six() -> None:
    slots = MemberSlots(6, 3, is_member)
    others = asyncio.Semaphore(6)
    release = asyncio.Event()
    running: list[str] = []

    async def turn(parent: str) -> None:
        async with slots.hold(parent, others):
            running.append(parent)
            await release.wait()

    member_a = [asyncio.create_task(turn("web:a")) for _ in range(6)]
    await settle()
    assert running == ["web:a"] * 3
    # Another member still runs its turns while A's queue waits on its own cap.
    member_b = [asyncio.create_task(turn("web:b")) for _ in range(3)]
    member_c = asyncio.create_task(turn("web:c"))
    await settle()
    assert running.count("web:b") == 3
    assert "web:c" not in running  # the pool of six is full
    release.set()
    await asyncio.wait_for(asyncio.gather(*member_a, *member_b, member_c), 5)


async def test_the_owners_sessions_take_the_other_semaphore() -> None:
    slots = MemberSlots(6, 3, is_member)
    others = asyncio.Semaphore(6)
    release = asyncio.Event()

    async def member_turn() -> None:
        async with slots.hold("web:a", others):
            await release.wait()

    members = [asyncio.create_task(member_turn()) for _ in range(6)]
    await settle()

    async def owner_turn() -> str:
        async with slots.hold("web:main", others):
            return "ran"

    assert await asyncio.wait_for(owner_turn(), 1) == "ran"
    release.set()
    await asyncio.wait_for(asyncio.gather(*members), 5)

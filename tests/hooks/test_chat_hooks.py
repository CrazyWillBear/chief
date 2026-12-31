"""``chat_ready`` and ``chat_card``: packages and a newly set-up chat."""

import asyncio
import logging

import pytest

from chief.hooks import (
    HookRegistry,
    PackageHookRegistrar,
    chat_card_lines,
    tell_chat_ready,
)

logger = logging.getLogger(__name__)
CHAT = ("+15550001111", "Mia", False)
MAKER = "web:main"


async def test_every_package_is_told_and_the_failed_ones_are_named() -> None:
    registry = HookRegistry()
    told: list[tuple[str, str, bool]] = []

    @PackageHookRegistrar(registry, "broken").chat_ready
    async def broken(thread_key: str, name: str, is_group: bool) -> None:
        raise RuntimeError("no")

    @PackageHookRegistrar(registry, "slow").chat_ready
    async def slow(thread_key: str, name: str, is_group: bool) -> None:
        await asyncio.Event().wait()

    @PackageHookRegistrar(registry, "works").chat_ready
    async def works(thread_key: str, name: str, is_group: bool) -> None:
        told.append((thread_key, name, is_group))

    assert await tell_chat_ready(registry, 0.01, logger, *CHAT) == ["broken", "slow"]
    assert told == [CHAT]


async def test_packages_add_one_line_each_to_the_card() -> None:
    registry = HookRegistry()

    @PackageHookRegistrar(registry, "broken").chat_card
    async def broken(
        thread_key: str, name: str, is_group: bool, maker: str | None
    ) -> str:
        raise RuntimeError("no")

    @PackageHookRegistrar(registry, "notes").chat_card
    async def notes(
        thread_key: str, name: str, is_group: bool, maker: str | None
    ) -> str:
        return f"a note\nabout {name}  ({thread_key}, {is_group}, {maker})"

    @PackageHookRegistrar(registry, "quiet").chat_card
    async def quiet(
        thread_key: str, name: str, is_group: bool, maker: str | None
    ) -> None:
        return None

    assert await chat_card_lines(registry, 0.05, logger, *CHAT, MAKER) == [
        "broken: could not say what it will do",
        "notes: a note about Mia (+15550001111, False, web:main)",
    ]


async def test_a_line_that_is_not_text_counts_as_a_failure() -> None:
    registry = HookRegistry()

    async def wrong(
        thread_key: str, name: str, is_group: bool, maker: str | None
    ) -> int:
        return 3

    registry.register_chat_card("odd", wrong)  # type: ignore[arg-type]
    assert await chat_card_lines(registry, 0.05, logger, *CHAT, MAKER) == [
        "odd: could not say what it will do"
    ]


def test_packages_name_the_tools_a_chat_gets_and_a_failed_one_gives_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = HookRegistry()

    @PackageHookRegistrar(registry, "broken").chat_tools
    def broken(thread_key: str) -> set[str]:
        raise RuntimeError("no")

    @PackageHookRegistrar(registry, "notes").chat_tools
    def notes(thread_key: str) -> set[str]:
        return {"mcp_notes_write"} if thread_key == CHAT[0] else set()

    assert registry.chat_tools(CHAT[0]) == {"mcp_notes_write"}
    assert registry.chat_tools("cli:other") == frozenset()
    assert "chat_tools hook 'broken' failed" in caplog.text

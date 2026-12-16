"""The scope hook: a package reads the value a tool's "always" rule is for."""

import asyncio
import logging

import pytest

from chief.hooks import HookRegistry, PackageHookRegistrar, scope_reader
from chief.provider.base import ToolCall
from chief.tools import ToolContext

CALL = ToolCall(id="1", name="click", arguments={})
CONTEXT = ToolContext(thread_key="cli:t", channel="cli")


async def _read(value: object, package: str = "playwright") -> str | None:
    hooks = HookRegistry()

    async def hook(call: ToolCall, context: ToolContext) -> str | None:
        if isinstance(value, Exception):
            raise value
        if value == "hang":
            await asyncio.sleep(5)
        return value  # type: ignore[return-value]

    PackageHookRegistrar(hooks, "playwright").scope(hook)
    reader = scope_reader(hooks, 0.05, logging.getLogger(__name__))
    assert reader is not None
    return await reader(package, CALL, CONTEXT)


async def test_the_hooks_value_is_returned() -> None:
    assert await _read("site=github.com") == "site=github.com"


async def test_an_unknown_package_gives_none() -> None:
    assert await _read("site=a", package="other") is None


@pytest.mark.parametrize("value", [RuntimeError("no page"), "hang", 3, "", None])
async def test_a_hook_that_gives_no_string_gives_none(value: object) -> None:
    assert await _read(value) is None


def test_no_registry_means_no_reader() -> None:
    assert scope_reader(None, 1, logging.getLogger(__name__)) is None

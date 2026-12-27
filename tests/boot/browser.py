"""Helpers for the browser e2e tests: a live daemon on localhost, driven through
Chromium. Shared by the cockpit and squad tests."""

import asyncio
import socket
from collections.abc import Callable

import httpx
from playwright.async_api import Page, expect

PASSWORD = "e2e-owner-pass"


def free_port() -> int:
    """A localhost port nothing is listening on yet."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def wait_for(pred: Callable[[], bool], timeout: float = 10.0) -> None:
    """Poll ``pred`` until it is true, or fail after ``timeout`` seconds."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


async def wait_served(base_url: str) -> None:
    """Return once the web server answers 200 on ``base_url``."""
    async with httpx.AsyncClient() as probe:
        for _ in range(300):
            try:
                if (await probe.get(base_url)).status_code == 200:
                    return
            except httpx.TransportError:
                await asyncio.sleep(0.05)
    raise AssertionError("web server never came up")


async def login(page: Page, base_url: str) -> None:
    """Sign the page in with the owner password and wait for the composer."""
    await page.goto(base_url)
    await page.fill("input[name=password]", PASSWORD)
    await page.click("button")
    await expect(page.locator("#input")).to_be_visible()

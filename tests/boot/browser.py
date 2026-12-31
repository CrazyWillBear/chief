"""Helpers for the browser e2e tests: a live daemon on localhost, driven through
Chromium."""

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from playwright.async_api import Page, expect

from chief.boot.app import App, build_app
from chief.config import Config
from tests.fakes import FakeProvider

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


def live_config(tmp_path: Path, sock_path: Path, **overrides: Any) -> Config:
    """A daemon's config: its web UI on a free localhost port, its data in tmp_path."""
    return Config(
        models={"default": "test-model"},
        db_path=tmp_path / "chief.db",
        socket_path=sock_path,
        web_password=PASSWORD,
        web_host="127.0.0.1",
        web_port=free_port(),
        **overrides,
    )


@asynccontextmanager
async def serving(
    config: Config, provider: FakeProvider
) -> AsyncIterator[tuple[App, str]]:
    """Run a daemon until the block ends. Yields (app, base_url)."""
    app = await build_app(config, provider=provider)
    await app.start()
    base_url = f"http://127.0.0.1:{config.web_port}"
    await wait_served(base_url)
    try:
        yield app, base_url
    finally:
        await app.stop()


async def login(page: Page, base_url: str) -> None:
    """Sign the page in with the owner password and wait for the composer."""
    await page.goto(base_url)
    await page.fill("input[name=password]", PASSWORD)
    await page.click("button")
    await expect(page.locator("#input")).to_be_visible()


async def open_settings(page: Page) -> None:
    """Open Settings, through the menu where the chat list is hidden, as on a phone."""
    if await page.locator("#menu").is_visible():
        await page.click("#menu")
    await page.click("#settings-open")

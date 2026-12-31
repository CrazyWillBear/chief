"""Boot writes ``data/`` relative to the working directory.

Each boot test runs in its own folder, so the checkout's ``data/`` stays clean.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

if TYPE_CHECKING:
    from playwright.async_api import Browser


@pytest.fixture(autouse=True)
def _boot_in_a_temp_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "cwd"
    folder.mkdir()
    monkeypatch.chdir(folder)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def chromium() -> "AsyncIterator[Browser]":
    """One Chromium per test file: launching it costs more than most tests do.

    Tests take the ``browser`` fixture, which closes what each one opened.
    """
    # Imported here: most boot tests drive no browser.
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        launched = await pw.chromium.launch()
        try:
            yield launched
        finally:
            await launched.close()

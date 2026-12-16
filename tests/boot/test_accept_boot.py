"""The boot is accepted before the history is packed (#375)."""

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from chief import entrypoint
from chief.daemon import App


async def test_history_is_packed_after_the_boot_is_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def pack() -> None:
        order.append("pack")

    monkeypatch.setattr(entrypoint, "mark_healthy", lambda *_: order.append("healthy"))
    app = SimpleNamespace(history=SimpleNamespace(pack=pack))
    packing = entrypoint.accept_boot(cast(App, app), tmp_path)
    assert order == ["healthy"]  # the gc never holds up the boot
    await packing
    assert order == ["healthy", "pack"]

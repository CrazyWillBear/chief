"""The chat rig as a fixture."""

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.chats.rig import ChatRig, make_rig


@pytest.fixture
async def rig(engine: AsyncEngine, tmp_path: Path) -> ChatRig:
    return await make_rig(engine, tmp_path)

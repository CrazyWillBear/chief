"""A message to a chat whose channel has no adapter here is refused at once (#257).

The send route answers 202 and then runs the turn in the background; with no
adapter for the channel the turn dies in a swallowed exception. The owner must
be told at the send, not left with a dead turn.
"""

import asyncio
from pathlib import Path

import httpx
import pytest

from tests.boot.test_owner_audience import running
from tests.fakes import FakeProvider

UNROUTABLE = "sms:+15551234567"  # a channel this daemon has no adapter for


async def test_a_chat_on_a_channel_with_no_adapter_is_refused_at_send(
    tmp_path: Path, sock_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    provider = FakeProvider([])
    async with running(tmp_path, sock_path, provider) as (app, _device, _web):
        assert app.web_server is not None
        await app.store.ensure_session(UNROUTABLE, "sms")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.web_server.app),
            base_url="http://web",
        ) as client:
            resp = await client.post("/login", data={"password": "hunter2"})
            client.cookies.update(resp.cookies)
            resp = await client.post(
                "/send", json={"thread": UNROUTABLE, "text": "hello?"}
            )
        await asyncio.sleep(0.2)  # let a dispatched turn run and fail, if it will
        assert resp.status_code == 409
        assert "can't reach" in resp.text
        assert "sms" in resp.text
        assert "KeyError" not in caplog.text
        assert provider.calls == []

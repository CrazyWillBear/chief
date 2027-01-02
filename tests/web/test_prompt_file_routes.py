"""The Settings page's Soul and global Instructions: their routes over real files."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from chief.agent.prompt import INSTRUCTIONS_PATH, SOUL_PATH
from chief.web.prompt_file_routes import build_prompt_file_routes


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> httpx.AsyncClient:
    monkeypatch.chdir(tmp_path)
    app = Starlette(routes=build_prompt_file_routes(lambda: None))
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://chief"
    )


async def save(client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await client.post("/prompt-files", json=body)


async def test_missing_and_empty_files_read_as_empty_and_a_save_creates_one(
    client: httpx.AsyncClient,
) -> None:
    INSTRUCTIONS_PATH.parent.mkdir(parents=True)
    INSTRUCTIONS_PATH.write_text("")
    empty = {"text": "", "problem": None}
    assert (await client.get("/prompt-files")).json() == {
        "soul": empty,
        "instructions": empty,
    }

    saved = await save(client, file="soul", text="Be kind.\n", before="")

    assert saved.status_code == 200
    assert SOUL_PATH.read_text() == "Be kind.\n"
    assert INSTRUCTIONS_PATH.read_text() == ""


async def test_a_save_replaces_the_file_in_place(client: httpx.AsyncClient) -> None:
    INSTRUCTIONS_PATH.parent.mkdir(parents=True)
    INSTRUCTIONS_PATH.write_text("old\r\ntwo\n")
    inode = INSTRUCTIONS_PATH.stat().st_ino
    before = (await client.get("/prompt-files")).json()["instructions"]["text"]

    saved = await save(client, file="instructions", text="new", before=before)

    assert saved.status_code == 200
    assert INSTRUCTIONS_PATH.read_text() == "new\n"
    assert INSTRUCTIONS_PATH.stat().st_ino == inode


async def test_a_file_changed_since_it_was_read_is_not_overwritten(
    client: httpx.AsyncClient,
) -> None:
    SOUL_PATH.parent.mkdir(parents=True)
    SOUL_PATH.write_text("changed by somebody else\n")

    refused = await save(client, file="soul", text="mine", before="what I opened")

    assert refused.status_code == 409
    assert "Soul.md changed since you opened it" in refused.text
    assert SOUL_PATH.read_text() == "changed by somebody else\n"


@pytest.mark.parametrize(
    ("file", "name"), [("soul", "Soul.md"), ("instructions", "Instructions.md")]
)
async def test_a_text_too_long_is_refused_by_the_files_name(
    client: httpx.AsyncClient, file: str, name: str
) -> None:
    refused = await save(client, file=file, text="x" * 8001, before="")

    assert refused.status_code == 409
    assert f"{name} is over 8000 characters" in refused.text


async def test_a_linked_file_is_reported_and_never_written_through(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    secret = tmp_path / "secret"
    secret.write_text("key")
    SOUL_PATH.parent.mkdir(parents=True)
    SOUL_PATH.symlink_to(secret)

    shown = (await client.get("/prompt-files")).json()["soul"]
    refused = await save(client, file="soul", text="mine", before="")

    assert shown["text"] == "" and shown["problem"]
    assert refused.status_code == 409
    assert secret.read_text() == "key"


@pytest.mark.parametrize(
    "body",
    [
        {"file": "config", "text": "x", "before": ""},
        {"file": ["soul"], "text": "x", "before": ""},
        {"file": "soul", "before": ""},
        {"file": "soul", "text": 1, "before": ""},
        {"file": "soul", "text": "x"},
    ],
)
async def test_a_bad_request_writes_nothing(
    client: httpx.AsyncClient, body: dict[str, Any]
) -> None:
    assert (await save(client, **body)).status_code == 400
    assert not SOUL_PATH.exists()

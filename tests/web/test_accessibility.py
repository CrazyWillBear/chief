"""The owner's accessibility settings: what is kept, served and drawn into a page."""

from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette

from chief.web.accessibility import Accessibility

DEFAULTS = {"motion": "device", "colours": "standard"}


def _client(accessibility: Accessibility) -> httpx.AsyncClient:
    app = Starlette(routes=accessibility.routes())
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://chief"
    )


def test_nothing_saved_gives_the_defaults(tmp_path: Path) -> None:
    assert Accessibility(tmp_path / "a.json").read() == DEFAULTS


async def test_a_saved_choice_is_kept_and_leaves_the_other(tmp_path: Path) -> None:
    async with _client(Accessibility(tmp_path / "a.json")) as client:
        await client.post("/accessibility", json={"motion": "reduced"})
        saved = await client.post("/accessibility", json={"colours": "none"})

        assert saved.status_code == 200
        shown = (await client.get("/accessibility")).json()

    assert shown == {"motion": "reduced", "colours": "none"}
    assert Accessibility(tmp_path / "a.json").read() == shown


@pytest.mark.parametrize(
    "body", [{"motion": "off"}, {"colours": 1}, {"theme": "dark"}, {}]
)
async def test_what_is_not_a_choice_is_refused(
    tmp_path: Path, body: dict[str, object]
) -> None:
    async with _client(Accessibility(tmp_path / "a.json")) as client:
        assert (await client.post("/accessibility", json=body)).status_code == 400
    assert not (tmp_path / "a.json").exists()


@pytest.mark.parametrize("held", ["{", "[]", '{"motion":"off","colours":[]}'])
def test_a_damaged_file_gives_the_defaults(tmp_path: Path, held: str) -> None:
    (tmp_path / "a.json").write_text(held)

    assert Accessibility(tmp_path / "a.json").read() == DEFAULTS


async def test_a_save_that_fails_says_why(tmp_path: Path) -> None:
    (tmp_path / "blocked").write_text("a file where the folder should be")
    async with _client(Accessibility(tmp_path / "blocked" / "a.json")) as client:
        refused = await client.post("/accessibility", json={"motion": "reduced"})

    assert refused.status_code == 409
    assert "not saved" in refused.text


def test_a_page_is_marked_with_the_choices(tmp_path: Path) -> None:
    accessibility = Accessibility(tmp_path / "a.json")
    accessibility.save({"motion": "reduced"})

    page = accessibility.mark('<!doctype html>\n<html lang="en"><head>')

    assert '<html lang="en" data-motion="reduced" data-colours="standard">' in page

"""The Permission groups page's routes: who may call them, and what they answer."""

import asyncio
import errno
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.config import load_raw
from chief.persistence.db import make_session_factory
from chief.persistence.session_files import SessionFiles
from chief.persistence.squads import SquadStore
from chief.policy import owner_audience
from chief.private_file import DamagedFile
from chief.squads.changes import ChangeLock
from tests.web.test_web import WebParts, build_app, login, no_squads_moved

OWNER = "+15550009999"
STRANGER = "+15559990000"
LATER = "+15557770000"
NEW = {"name": "mine", "allow": ["read_file"], "deny": [], "color": "teal"}


class Lock(ChangeLock):
    """The squad lock, telling when a request asks for it."""

    def __init__(self) -> None:
        super().__init__(no_squads_moved)
        self.asked = asyncio.Event()

    async def __aenter__(self) -> set[str]:
        self.asked.set()
        return await super().__aenter__()


@pytest.fixture
def lock() -> Lock:
    return Lock()


@pytest.fixture
async def web(engine: AsyncEngine, tmp_path: Path, lock: Lock) -> WebParts:
    parts = build_app(
        engine,
        files=SessionFiles(tmp_path / "sessions"),
        audience=partial(owner_audience, owner_handles=(OWNER,)),
        root=tmp_path,
        squad_lock=lock,
    )[1]
    (tmp_path / "config.yaml").write_text("web_port: 9000\n")
    await parts[3].ensure_session("web:a", "web")
    await parts[3].ensure_session(STRANGER, "imessage")
    await login(parts[0])
    return parts


async def _post(web: WebParts, action: str, body: object) -> httpx.Response:
    return await web[0].post(f"/permission-groups/{action}", json=body)


async def _groups(web: WebParts) -> dict[str, dict[str, Any]]:
    body = (await web[0].get("/permission-groups")).json()
    return {group["name"]: group for group in body["groups"]}


async def test_every_route_requires_sign_in(web: WebParts, tmp_path: Path) -> None:
    web[0].cookies.clear()

    assert (await web[0].get("/permission-groups")).status_code == 401
    for action in ("place", "save", "delete", "order"):
        assert (await _post(web, action, NEW)).status_code == 401
    assert load_raw(tmp_path / "config.yaml") == {"web_port": 9000}


async def test_the_page_says_which_chats_use_a_group(web: WebParts) -> None:
    groups = await _groups(web)

    assert groups["full"]["chats"] == ["web:a"]
    assert groups["texting"]["chats"] == [STRANGER]


async def test_a_group_is_placed_made_moved_and_deleted(
    web: WebParts, tmp_path: Path
) -> None:
    placed = await _post(web, "place", NEW)
    made = await _post(web, "save", NEW)
    assert (made.status_code, made.text) == (200, "")
    names = list(await _groups(web))
    assert names[names.index("mine") + 1] == placed.json()["above"]

    moved = ["mine", *(name for name in names if name != "mine")]
    assert (await _post(web, "order", {"names": moved})).status_code == 200
    assert list(await _groups(web)) == moved

    assert (await _post(web, "delete", {"name": "mine"})).status_code == 200
    assert "mine" not in await _groups(web)
    assert "tool_profiles" not in load_raw(tmp_path / "config.yaml")


async def test_a_change_that_reaches_other_people_asks_first(web: WebParts) -> None:
    await _post(web, "save", NEW)
    web[4].files.set_tools_list(STRANGER, ["mine"])
    before = {
        "allow": ["read_file"],
        "deny": [],
        "permissions": {"chats": None, "internet": None, "files": None},
    }
    change = {**NEW, "was": "mine", "before": before, "allow": ["shell"]}

    asked = await _post(web, "save", change)
    assert asked.status_code == 200 and STRANGER in asked.text
    assert (await _groups(web))["mine"]["allow"] == ["read_file"]

    assert (await _post(web, "save", {**change, "agreed": True})).status_code == 400
    again = await _post(web, "save", {**change, "agreed": "yes"})
    assert again.text == asked.text
    assert (await _post(web, "save", {**change, "agreed": asked.text})).text == ""
    assert (await _groups(web))["mine"]["allow"] == ["shell"]


@pytest.fixture
async def squads(engine: AsyncEngine, web: WebParts) -> SquadStore:
    """Two squads that start members on ``mine``, one of them on nothing else."""
    await _post(web, "save", NEW)
    store = SquadStore(make_session_factory(engine))
    crew = await store.insert("crew", "web:lead", made=False)
    site = await store.insert("site", "web:boss", made=False)
    both = {crew.id: ["mine"], site.id: ["mine", "basic"]}
    await store.set_permission_groups(both)
    return store


async def _starting(squads: SquadStore) -> dict[str, tuple[str, ...]]:
    return {squad.name: squad.permission_groups for squad in await squads.all()}


RENAME = {
    **NEW,
    "name": "yours",
    "was": "mine",
    "before": {
        "allow": ["read_file"],
        "deny": [],
        "permissions": {"chats": None, "internet": None, "files": None},
    },
}
DELETE = {"name": "mine", "replacement": "texting"}


async def test_a_rename_and_a_delete_reach_every_squad(
    web: WebParts, squads: SquadStore
) -> None:
    assert (await _groups(web))["mine"]["squads"] == ["crew", "site"]
    assert (await _post(web, "save", RENAME)).text == ""
    assert await _starting(squads) == {"crew": ("yours",), "site": ("yours", "basic")}

    refused = await _post(web, "delete", {"name": "yours"})
    assert refused.status_code == 409 and refused.text.endswith("\nsquad crew")
    await _post(web, "delete", {**DELETE, "name": "yours"})
    assert await _starting(squads) == {"crew": ("texting",), "site": ("basic",)}
    assert "yours" not in await _groups(web)


@pytest.mark.parametrize(("action", "body"), [("save", RENAME), ("delete", DELETE)])
async def test_a_failed_file_write_puts_the_squads_back(
    web: WebParts, squads: SquadStore, tmp_path: Path, action: str, body: object
) -> None:
    before = await _starting(squads)
    web[4].files.set_tools_list("web:a", ["mine"])
    stuck = tmp_path / "agents" / "z.md"
    stuck.parent.mkdir(exist_ok=True)
    stuck.write_text("---\nname: z\ntool_profile: &g mine\nmodel: *g\n---\nhi\n")

    refused = await _post(web, action, body)

    assert refused.status_code == 409 and "z.md" in refused.text
    assert await _starting(squads) == before
    assert web[4].files.naming("mine") == {"web:a": ["mine"]}


@pytest.mark.parametrize(("action", "body"), [("save", RENAME), ("delete", DELETE)])
async def test_nothing_changes_when_the_squads_cannot_be_written(
    web: WebParts,
    squads: SquadStore,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    body: object,
) -> None:
    async def full(store: SquadStore, groups: object) -> None:
        raise OperationalError("UPDATE squads", {}, Exception("disk is full"))

    before = await _starting(squads)
    web[4].files.set_tools_list("web:a", ["mine"])
    monkeypatch.setattr(SquadStore, "set_permission_groups", full)

    refused = await _post(web, action, body)

    assert refused.status_code == 409 and "Nothing was changed" in refused.text
    assert await _starting(squads) == before
    assert web[4].files.naming("mine") == {"web:a": ["mine"]}
    assert "mine" in await _groups(web)


async def test_a_damaged_config_is_not_said_to_be_unchanged(
    web: WebParts, squads: SquadStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def damage(*args: object, **kwargs: object) -> None:
        raise DamagedFile(errno.EIO, "the file may be damaged", "config.yaml")

    monkeypatch.setattr("chief.web.permission_groups.edit_tool_profiles", damage)

    refused = await _post(web, "delete", DELETE)

    assert refused.status_code == 409 and "may be damaged" in refused.text
    assert "Nothing was changed" not in refused.text


def _fail_the_undo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the squads be moved, then fail to put them back."""
    save = SquadStore.set_permission_groups
    saved = False

    async def once(store: SquadStore, groups: Mapping[int, Sequence[str]]) -> None:
        nonlocal saved
        if saved:
            raise OperationalError("UPDATE squads", {}, Exception("disk is full"))
        saved = True
        await save(store, groups)

    monkeypatch.setattr(SquadStore, "set_permission_groups", once)


@pytest.mark.parametrize(("action", "body"), [("save", RENAME), ("delete", DELETE)])
async def test_squads_that_cannot_be_put_back_are_not_said_to_be_unchanged(
    web: WebParts,
    squads: SquadStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    body: object,
) -> None:
    web[4].files.set_tools_list("web:a", ["mine"])
    stuck = tmp_path / "agents" / "z.md"
    stuck.parent.mkdir(exist_ok=True)
    stuck.write_text("---\nname: z\ntool_profile: &g mine\nmodel: *g\n---\nhi\n")
    _fail_the_undo(monkeypatch)

    refused = await _post(web, action, body)

    assert refused.status_code == 409
    assert refused.text.startswith("Not all of it could be undone: ")
    assert "crew, site" in refused.text and "z.md" in refused.text
    assert "Nothing was changed" not in refused.text


async def test_a_question_is_not_asked_over_squads_that_cannot_be_put_back(
    web: WebParts, squads: SquadStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = await _agreed_delete(web)
    _fail_the_undo(monkeypatch)
    once = SquadStore.set_permission_groups

    async def with_later(
        store: SquadStore, groups: Mapping[int, Sequence[str]]
    ) -> None:
        await once(store, groups)
        await _make_later(web)

    monkeypatch.setattr(SquadStore, "set_permission_groups", with_later)

    refused = await _post(web, "delete", body)

    assert refused.status_code == 409
    assert refused.text.startswith("Not all of it could be undone: ")


async def test_a_question_moves_no_squad(web: WebParts, squads: SquadStore) -> None:
    web[4].files.set_tools_list(STRANGER, ["mine"])
    asked = await _post(web, "delete", {"name": "mine", "replacement": "developer"})
    assert STRANGER in asked.text
    assert (await _starting(squads))["crew"] == ("mine",)


async def _make_later(web: WebParts) -> None:
    """Make one more chat with other people on ``mine``, as an agent could."""
    await web[3].ensure_session(LATER, "imessage")
    web[4].files.set_tools_list(LATER, ["mine"])


async def _agreed_delete(web: WebParts) -> dict[str, str]:
    """A delete that gives STRANGER more, once the owner said yes to that."""
    web[4].files.set_tools_list(STRANGER, ["mine"])
    body = {"name": "mine", "replacement": "developer"}
    asked = await _post(web, "delete", body)
    assert STRANGER in asked.text
    return {**body, "agreed": asked.text}


async def test_a_chat_made_while_a_change_waits_for_the_squads_is_asked_about(
    web: WebParts, lock: Lock
) -> None:
    await _post(web, "save", NEW)
    body = await _agreed_delete(web)
    async with lock:
        lock.asked.clear()
        change = asyncio.create_task(_post(web, "delete", body))
        await lock.asked.wait()
        await _make_later(web)
    assert LATER in (await change).text
    assert web[4].files.naming("mine") == {STRANGER: ["mine"], LATER: ["mine"]}


async def test_a_chat_made_while_the_squads_are_saved_is_asked_about(
    web: WebParts, squads: SquadStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    body, before = await _agreed_delete(web), await _starting(squads)
    save = SquadStore.set_permission_groups

    async def slow(store: SquadStore, groups: Mapping[int, Sequence[str]]) -> None:
        await save(store, groups)
        await _make_later(web)

    monkeypatch.setattr(SquadStore, "set_permission_groups", slow)
    assert LATER in (await _post(web, "delete", body)).text
    assert await _starting(squads) == before
    assert "mine" in await _groups(web)


async def test_the_squads_go_back_when_the_chats_cannot_be_read_again(
    web: WebParts, squads: SquadStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _starting(squads)
    save = SquadStore.set_permission_groups

    async def broken() -> None:
        raise OperationalError("SELECT", {}, Exception("disk is gone"))

    async def then_broken(
        store: SquadStore, groups: Mapping[int, Sequence[str]]
    ) -> None:
        await save(store, groups)
        monkeypatch.setattr(web[4], "list_sessions", broken)

    monkeypatch.setattr(SquadStore, "set_permission_groups", then_broken)
    with pytest.raises(OperationalError):
        await _post(web, "delete", DELETE)
    assert await _starting(squads) == before


async def test_a_refusal_is_a_409_with_its_reason(web: WebParts) -> None:
    refused = await _post(web, "save", {**NEW, "name": "Full"})
    assert (refused.status_code, refused.text) == (
        409,
        "There is already a group named full.",
    )


@pytest.mark.parametrize(
    ("action", "body"),
    [
        ("save", [1]),
        ("save", {**NEW, "allow": "shell"}),
        ("save", {**NEW, "name": 4}),
        ("save", {**NEW, "was": "basic"}),
        ("save", {**NEW, "was": "basic", "before": {"allow": [1], "deny": []}}),
        ("order", {}),
        ("place", {"allow": []}),
    ],
)
async def test_a_malformed_body_is_a_400(
    web: WebParts, action: str, body: object
) -> None:
    assert (await _post(web, action, body)).status_code == 400


async def test_a_body_that_is_not_json_is_a_400(web: WebParts) -> None:
    headers = {"content-type": "application/json"}
    sent = await web[0].post("/permission-groups/save", content=b"{", headers=headers)
    assert sent.status_code == 400


async def test_a_groups_permissions_are_saved_through_the_page(
    web: WebParts, squads: SquadStore
) -> None:
    given = {"chats": None, "internet": None, "files": "any"}
    body = {**RENAME, "name": "mine", "permissions": given}
    assert (await _post(web, "save", body)).text == ""
    assert (await _groups(web))["mine"]["permissions"] == given
    refused = await _post(web, "save", {**body, "permissions": "all"})
    assert refused.status_code == 400


async def test_a_squads_new_members_get_the_internet_only_once_it_is_agreed(
    web: WebParts, squads: SquadStore
) -> None:
    given = {"chats": None, "internet": "yes", "files": None}
    body = {**NEW, "name": "net", "permissions": given, "agreed": ""}
    asked = (await _post(web, "save", body)).text
    assert (await _post(web, "save", {**body, "agreed": asked})).text == ""

    before = await _starting(squads)
    gone = {"name": "mine", "replacement": "net", "agreed": ""}
    asked = (await _post(web, "delete", gone)).text
    assert "\nNew members of squad crew" in asked and "squad site" not in asked
    assert await _starting(squads) == before
    assert (await _post(web, "delete", {**gone, "agreed": asked})).text == ""
    assert (await _starting(squads))["crew"] == ("net",)

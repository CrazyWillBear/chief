"""The Settings page's Profiles section: its routes over a real config.yaml."""

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from chief.agent.manager import SessionManager
from chief.config import AliasSpec, ProfileSpec, load_config
from chief.model_settings import ModelSettings, apply_profiles
from chief.persistence.store import MessageStore
from chief.profile_renames import finish_renames, note_rename
from chief.subagents import AgentRegistry
from chief.web.profile_routes import build_profile_routes
from tests.test_autocompact_command import home, manager_for

__all__ = ["home"]  # fixture

CONFIG = """\
model_profiles:
  Everyday: {model: m}
  Deep: {model: big, effort: high, autocompact: 500000}  # the careful one
default_profile: Everyday
"""

AGENT = "---\nname: helper\ndescription: d\nmodel: Deep\n---\nDo it.\n"

Page = tuple[httpx.AsyncClient, SessionManager]


@pytest.fixture
def page(store: MessageStore, home: Path) -> Page:
    """The routes over a config.yaml with two profiles, and a client.

    ``m`` holds 10M, ``big`` 1M, ``small`` 200k, and ``guess`` is not known.
    """
    manager = manager_for(store, home, windows={"big": 1_000_000, "small": 200_000})
    aliases = {
        "big": AliasSpec("proxy", "x"),
        "small": AliasSpec("proxy", "y", effort="off"),
        "guess": AliasSpec("proxy", "z"),
    }
    (home / "config.yaml").write_text(CONFIG)
    apply_profiles(manager, home / "config.yaml")
    models = ModelSettings(manager, frozenset(aliases), aliases)
    routes = build_profile_routes(
        manager,
        models,
        home / "config.yaml",
        renames=home / "renames.json",
        agents=AgentRegistry(home / "agents"),
    )
    transport = httpx.ASGITransport(app=Starlette(routes=routes))
    return httpx.AsyncClient(transport=transport, base_url="http://web"), manager


async def _read(page: Page) -> dict[str, Any]:
    body: dict[str, Any] = (await page[0].get("/profiles")).json()
    return body


async def _profile(page: Page, name: str) -> dict[str, Any]:
    return next(p for p in (await _read(page))["profiles"] if p["name"] == name)


async def _save(page: Page, was: str, **changes: str) -> httpx.Response:
    """Save a profile as the page does: what it showed, with ``changes``."""
    fields = ("model", "effort", "limit")
    shown = await _profile(page, was) if was else dict.fromkeys(fields, "")
    before = {key: shown[key] for key in fields}
    body = {"was": was, "name": was, **before, "before": before, **changes}
    return await page[0].post("/profiles/save", json=body)


def _saved(home: Path) -> dict[str, ProfileSpec]:
    return load_config(home / "config.yaml").model_profiles


async def test_each_profile_shows_its_window_and_the_chats_on_it(page: Page) -> None:
    _, manager = page
    await manager.get_or_create("web:plain", "web")
    await manager.pick_profile("web:thinks", "web", "Deep")
    await manager.set_effort("web:thinks", "web", "low")

    body = await _read(page)

    assert (body["default"], body["shortens"]) == ("Everyday", True)
    assert body["models"] == ["big", "guess", "m", "small"]
    everyday, deep = body["profiles"]
    assert everyday["chats"] == [{"thread": "web:plain", "own": []}]
    assert deep["chats"] == [{"thread": "web:thinks", "own": ["effort"]}]
    assert (deep["model"], deep["effort"], deep["limit"]) == ("big", "high", "500k")
    assert deep["view"] == {
        "sent": True,
        "window": 1_000_000,
        "assumed": 1_000_000,
        "tokens": 500_000,
        "most": 950_000,
    }
    assert everyday["view"]["tokens"] == 300_000  # nothing set: what comes with chief
    assert body["draft"] == {
        "model": "m",
        "effort_now": "medium",
        "effort_source": "built-in",
        "effort_sent": True,
    }


async def test_a_check_lowers_a_limit_and_says_when_a_window_is_a_guess(
    page: Page,
) -> None:
    client, _ = page

    async def check(model: str, limit: str) -> dict[str, Any]:
        body = {"model": model, "limit": limit}
        answer: dict[str, Any] = (
            await client.post("/profiles/check", json=body)
        ).json()
        return answer

    said = await check("small", "500k")
    assert (said["tokens"], said["sent"]) == (190_000, False)
    assert said["warning"] == "small holds 200k, so this was lowered to 190k."
    said = await check("guess", "99%")
    # Nothing is known of its window, so only the cap at use applies.
    assert (said["window"], said["warning"]) == (None, "")
    assert said["tokens"] == said["most"]
    said = await check("big", "lots")
    assert said["problem"].startswith("Use an amount")


async def test_clearing_the_default_profiles_limit_previews_the_built_in_one(
    page: Page, home: Path
) -> None:
    client, _ = page
    old = "Everyday: {model: m, autocompact: 100000}"
    (home / "config.yaml").write_text(CONFIG.replace("Everyday: {model: m}", old))

    async def tokens(was: str) -> int:
        body = {"was": was, "model": "m", "limit": ""}
        said = (await client.post("/profiles/check", json=body)).json()
        return int(said["tokens"])

    assert await tokens("Everyday") == 300_000
    assert await tokens("Deep") == 100_000  # another one still takes the default's


async def test_a_new_profile_is_written_and_live(page: Page, home: Path) -> None:
    reply = await _save(
        page, "", name="Quick", model="small", effort="low", limit="900k"
    )

    assert (reply.status_code, reply.text) == (
        200,
        "small holds 200k, so this was lowered to 190k.",
    )
    assert _saved(home)["Quick"] == ProfileSpec("small", "low", 190_000)
    assert page[1].defaults.profiles["Quick"] == ProfileSpec("small", "low", 190_000)


async def test_a_smaller_model_lowers_the_limit_there_already_is(
    page: Page, home: Path
) -> None:
    reply = await _save(page, "Deep", model="small")

    assert reply.text == "small holds 200k, so this was lowered to 190k."
    assert _saved(home)["Deep"] == ProfileSpec("small", "high", 190_000)


async def test_an_assumed_window_saves_the_limit_as_typed(
    page: Page, home: Path
) -> None:
    reply = await _save(page, "Deep", model="guess", limit="20m")

    assert (reply.status_code, reply.text) == (200, "")
    assert _saved(home)["Deep"] == ProfileSpec("guess", "high", 20_000_000)


async def test_renaming_takes_its_chats_and_the_default_along(
    page: Page, home: Path
) -> None:
    _, manager = page
    await manager.pick_profile("web:thinks", "web", "Deep")
    await manager.set_effort("web:thinks", "web", "low")

    assert (await _save(page, "Deep", name="Deeper")).status_code == 200
    assert (await _save(page, "Everyday", name="Daily")).status_code == 200

    config = load_config(home / "config.yaml")
    assert list(config.model_profiles) == ["Daily", "Deeper"]
    assert config.default_profile == "Daily"
    assert manager.files.profile("web:thinks") == "Deeper"
    session = await manager.existing("web:thinks")
    assert session and (session.profile, session.effort) == ("Deeper", "low")
    assert "# the careful one" in (home / "config.yaml").read_text()


async def test_one_chat_that_cant_be_saved_does_not_stop_a_rename(
    page: Page, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, manager = page
    for thread in ("web:one", "web:two"):
        await manager.pick_profile(thread, "web", "Deep")
    save, asked = manager.files.set, []

    def first_fails(thread: str, key: str, value: object) -> None:
        asked.append(thread)
        if len(asked) == 1:
            raise OSError(f"{thread} is read only")
        save(thread, key, value)

    monkeypatch.setattr(manager.files, "set", first_fails)

    reply = await _save(page, "Deep", name="Deeper")

    failed, moved = asked
    assert f"{failed} is read only" in reply.text
    assert manager.files.profile(moved) == "Deeper"
    monkeypatch.undo()
    agents = AgentRegistry(home / "agents")
    await finish_renames(manager, home / "renames.json", agents)  # as a start does
    assert manager.files.profile(failed) == "Deeper"


@pytest.mark.parametrize("name", ["Everyday", "Daily"])
async def test_a_save_does_not_undo_a_default_chosen_meanwhile(
    page: Page, home: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    client, manager = page
    shown = await _profile(page, "Everyday")
    before = {key: shown[key] for key in ("model", "effort", "limit")}
    compactor = manager.compactor
    assert compactor
    usage = compactor.usage

    async def chosen_meanwhile(*args: Any, **kwargs: Any) -> Any:
        manager.make_default_profile("Deep")  # as /model-global does
        return await usage(*args, **kwargs)

    monkeypatch.setattr(compactor, "usage", chosen_meanwhile)
    body = {"was": "Everyday", **before, "before": before, "name": name}

    reply = await client.post("/profiles/save", json={**body, "limit": "100k"})

    assert reply.status_code == 200, reply.text
    config = load_config(home / "config.yaml")
    assert config.default_profile == "Deep"
    assert config.model_profiles[name].autocompact == 100_000


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("Old", "Deep"), ("Deep", "Newest")),  # the second never reached the file
        (("Old", "Middle"), ("Middle", "Deep")),  # both did
    ],
)
async def test_a_second_rename_does_not_lose_the_first(
    page: Page,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: tuple[str, str],
    second: tuple[str, str],
) -> None:
    _, manager = page
    await manager.get_or_create("web:thinks", "web")
    manager.files.set("web:thinks", "profile", "Old")
    record, agents = home / "renames.json", AgentRegistry(home / "agents")
    note_rename(record, *first)
    note_rename(record, *second)

    def refuses(*args: object) -> None:
        raise OSError("read only")

    monkeypatch.setattr(manager.files, "set", refuses)
    failed, _ = await finish_renames(manager, record, agents)
    assert "read only" in failed
    monkeypatch.undo()
    await finish_renames(manager, record, agents)  # as the next start does

    assert manager.files.profile("web:thinks") == "Deep"
    assert not record.exists()


async def test_a_rename_and_back_of_a_profile_now_gone_is_forgotten(
    page: Page, home: Path
) -> None:
    record = home / "renames.json"
    note_rename(record, "Old", "Other")
    note_rename(record, "Other", "Old")

    await finish_renames(page[1], record, AgentRegistry(home / "agents"))

    assert not record.exists()


def _agent(home: Path) -> Path:
    (home / "agents").mkdir()
    file = home / "agents" / "helper.md"
    file.write_text(AGENT)
    return file


async def test_a_rename_asks_about_agent_files_then_updates_them(
    page: Page, home: Path
) -> None:
    file = _agent(home)

    asked = await _save(page, "Deep", name="Deeper")

    assert asked.status_code == 202
    assert "helper.md" in asked.text and "Deeper" in asked.text
    assert (home / "config.yaml").read_text() == CONFIG
    assert file.read_text() == AGENT

    done = await _save(page, "Deep", name="Deeper", agreed=asked.text)

    assert (done.status_code, done.text) == (200, "")
    assert file.read_text() == AGENT.replace("model: Deep", 'model: "Deeper"')


async def test_an_agent_file_that_cant_be_changed_is_told(
    page: Page, home: Path
) -> None:
    file = _agent(home)
    target = home / "agents" / "real"
    file.rename(target)
    file.symlink_to(target)
    asked = await _save(page, "Deep", name="Deeper")

    done = await _save(page, "Deep", name="Deeper", agreed=asked.text)

    assert done.status_code == 200 and "helper.md" in done.text
    assert "Deeper" in _saved(home) and file.read_text() == AGENT


async def test_deleting_lists_the_agent_files_that_name_the_profile(
    page: Page, home: Path
) -> None:
    _agent(home)

    asked = await page[0].post("/profiles/delete", json={"name": "Deep"})

    assert "helper.md" in asked.text and "Deep" in _saved(home)


async def test_saving_over_a_change_made_elsewhere_is_refused(
    page: Page, home: Path
) -> None:
    client, manager = page
    shown = await _profile(page, "Deep")
    before = {key: shown[key] for key in ("model", "effort", "limit")}
    assert (await _save(page, "Deep", effort="low")).status_code == 200

    reply = await client.post(
        "/profiles/save",
        json={"was": "Deep", "name": "Deep", **before, "model": "m", "before": before},
    )

    assert reply.status_code == 409
    assert "changed somewhere else" in reply.text
    assert _saved(home)["Deep"] == ProfileSpec("big", "low", 500_000)


async def test_two_saves_at_once_cannot_both_pass_the_changed_check(
    page: Page, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, manager = page
    shown = await _profile(page, "Deep")
    before = {key: shown[key] for key in ("model", "effort", "limit")}
    compactor = manager.compactor
    assert compactor
    usage = compactor.usage

    async def slow(*args: Any) -> Any:
        await asyncio.sleep(0.01)  # so each save has read before either writes
        return await usage(*args)

    monkeypatch.setattr(compactor, "usage", slow)

    async def save(effort: str) -> int:
        body = {"was": "Deep", "name": "Deep", **before, "before": before}
        reply = await client.post("/profiles/save", json={**body, "effort": effort})
        return reply.status_code

    assert sorted(await asyncio.gather(save("low"), save("max"))) == [200, 409]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"name": " "}, "Give the profile a name."),
        ({"name": "Everyday"}, "There is already a profile called Everyday."),
        ({"name": "big"}, "a profile can't have a model's name"),
        ({"name": "vendor/model"}, "a profile can't have a model's name"),
        ({"name": "x" * 61}, "A name can be 60 characters at most."),
        ({"model": "sonet"}, "unknown model 'sonet'"),
        ({"model": ""}, "model name is empty"),
        ({"effort": "very high"}, "an effort is one word"),
        ({"limit": "lots"}, "Use an amount like 100k"),
        ({"limit": "1k"}, "error: the smallest limit that works for Main is"),
    ],
)
async def test_a_refused_save_says_why_and_changes_nothing(
    page: Page, home: Path, changes: dict[str, str], reason: str
) -> None:
    reply = await _save(page, "Deep", **changes)

    assert reply.status_code == 409
    assert reason.removeprefix("error: ") in reply.text
    assert (home / "config.yaml").read_text() == CONFIG


@pytest.mark.parametrize("was", ["", "Deep"])
async def test_a_name_a_broken_entry_has_is_not_taken_over(
    page: Page, home: Path, was: str
) -> None:
    broken = CONFIG.replace(
        "default_profile:", "  Mine: {model: m, efort: low}\ndefault_profile:"
    )
    (home / "config.yaml").write_text(broken)

    reply = await _save(page, was, name="Mine", model="m")

    assert reply.status_code == 409
    assert "already a profile called Mine" in reply.text
    assert (home / "config.yaml").read_text() == broken


async def test_duplicate_skips_the_name_of_a_broken_entry(
    page: Page, home: Path
) -> None:
    entry = "  Deep copy: {model: m, efort: low}\n"
    (home / "config.yaml").write_text(
        CONFIG.replace("default_profile:", entry + "default_profile:")
    )

    copy = await page[0].post("/profiles/duplicate", json={"name": "Deep"})

    assert copy.text == "Deep copy 2"
    assert entry in (home / "config.yaml").read_text()


async def test_a_copys_name_still_fits(page: Page, home: Path) -> None:
    client, _ = page
    long = "x" * 60
    assert (await _save(page, "Deep", name=long)).status_code == 200

    copies = [
        (await client.post("/profiles/duplicate", json={"name": long})).text
        for _ in range(2)
    ]

    assert copies == ["x" * 55 + " copy", "x" * 53 + " copy 2"]
    assert (await _save(page, copies[0], effort="low")).status_code == 200


async def test_make_default_and_duplicate_act_at_once(page: Page, home: Path) -> None:
    client, manager = page

    copy = await client.post("/profiles/duplicate", json={"name": "Deep"})
    again = await client.post("/profiles/duplicate", json={"name": "Deep"})
    made = await client.post("/profiles/default", json={"name": "Deep"})

    assert (copy.text, again.text, made.status_code) == (
        "Deep copy",
        "Deep copy 2",
        200,
    )
    assert _saved(home)["Deep copy"] == _saved(home)["Deep"]
    assert load_config(home / "config.yaml").default_profile == "Deep"
    assert manager.default_model == "big"


async def test_deleting_a_profile_in_use_asks_then_moves_its_chats(
    page: Page, home: Path
) -> None:
    client, manager = page
    await manager.pick_profile("web:thinks", "web", "Deep")
    await manager.set_effort("web:thinks", "web", "low")
    await manager.set_model("web:thinks", "web", "small")

    asked = await client.post("/profiles/delete", json={"name": "Deep"})

    assert asked.status_code == 200
    assert "web:thinks" in asked.text and "Everyday" in asked.text
    assert "Deep" in _saved(home)

    done = await client.post(
        "/profiles/delete", json={"name": "Deep", "agreed": asked.text}
    )

    assert (done.status_code, done.text) == (200, "")
    assert list(_saved(home)) == ["Everyday"]
    files = manager.files
    assert (
        files.profile("web:thinks"),
        files.effort("web:thinks"),
        files.model("web:thinks"),
    ) == (None, None, None)
    session = await manager.existing("web:thinks")
    assert session and (session.profile, session.effort) == (None, None)


@pytest.mark.parametrize("action", ["delete", "default", "duplicate"])
async def test_an_action_on_a_profile_that_is_gone_is_refused(
    page: Page, action: str
) -> None:
    reply = await page[0].post(f"/profiles/{action}", json={"name": "Gone"})

    assert (reply.status_code, "no profile called Gone" in reply.text) == (409, True)


async def test_the_default_cannot_be_deleted(page: Page, home: Path) -> None:
    reply = await page[0].post("/profiles/delete", json={"name": "Everyday"})

    assert reply.status_code == 409
    assert "default profile can't be deleted" in reply.text
    assert (home / "config.yaml").read_text() == CONFIG


async def test_without_profiles_in_the_file_the_live_one_is_written(
    page: Page, home: Path
) -> None:
    (home / "config.yaml").write_text("# mine\n")

    assert (await _save(page, "Deep", effort="low")).status_code == 409  # gone
    assert (await _save(page, "Everyday", effort="low")).status_code == 200

    assert _saved(home) == {"Everyday": ProfileSpec("m", "low", 0)}

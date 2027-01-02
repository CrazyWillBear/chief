"""Model profiles in the booted daemon, with a real config.yaml and a fake model."""

import asyncio
from typing import Any

import yaml

from chief.model_settings import upgrade_profiles
from chief.profile_renames import note_rename, renames_file
from tests.boot import test_reload
from tests.boot.test_app import read_finals
from tests.boot.test_reload import Box
from tests.fakes import text_turn, tool_turn

box = test_reload.box  # the fixture
EVERYDAY = {"model": "test-model"}
DEEP = {"model": "deep-model", "effort": "high", "autocompact": 30_000}


def _write(box: Box, **profiles: Any) -> None:
    box.write(
        {},
        models={},
        model_profiles={"Everyday": EVERYDAY, **profiles},
        default_profile="Everyday",
        compaction={
            "keep_chat": 1,
            "keep_recent": 1,
            "note_max_tokens": 100,
            "default_window": 1_000_000,
        },
    )


async def _say(box: Box, text: str, thread: str = "t1") -> str:
    """Send ``text``; return the next message chief sends."""
    box.send(text, thread)
    return str((await read_finals(box._streams, 1))[0]["text"])


async def _turn(box: Box, text: str = "hi", thread: str = "t1") -> tuple[str, Any]:
    """Run a turn; return the model and effort its request asked for.

    The fake provider leaves out the "medium" that stands for no effort set.
    """
    said = await _say(box, text, thread)
    while said != "ok":  # a notice first, such as "Compacting before …"
        said = str((await read_finals(box._streams, 1))[0]["text"])
    return box.provider.models[-1], box.provider.samplings[-1].effort


async def test_the_profile_picked_decides_the_next_turn(box: Box) -> None:
    _write(box, Deep=DEEP)
    await box.start(*[text_turn("ok")] * 20)
    big = "word " * 40_000  # about 50k tokens: under 300k, over Deep's 30k
    assert await _turn(box, big) == ("test-model", None)
    assert await _turn(box, big) == ("test-model", None)
    calls = len(box.provider.models)
    assert calls == 2

    assert "profile Deep (deep-model)" in await _say(box, "/model Deep")
    assert await _turn(box) == ("deep-model", "high")
    assert len(box.provider.models) == calls + 2  # compacted, then answered
    assert "30k tokens, from the profile Deep" in await _say(box, "/autocompact")

    _write(box, Deep={"model": "new-model", "effort": "low", "autocompact": 40_000})
    await box.reload()
    assert await _turn(box) == ("new-model", "low")
    assert "40k tokens, from the profile Deep" in await _say(box, "/autocompact")


async def test_chat_values_beat_the_profile_until_another_is_picked(
    box: Box,
) -> None:
    _write(box, Deep=DEEP)
    await box.start(*[text_turn("ok")] * 10)
    await _say(box, "/model Deep")
    await _say(box, "/effort low")
    await _say(box, "/autocompact 50k")
    assert await _turn(box) == ("deep-model", "low")
    assert "50k" in await _say(box, "/autocompact")

    await _say(box, "/model Deep")

    assert await _turn(box) == ("deep-model", "high")
    assert "30k" in await _say(box, "/autocompact")


async def test_a_chat_that_picked_none_follows_the_default(
    box: Box,
) -> None:
    _write(box, Deep=DEEP)
    await box.start(*[text_turn("ok")] * 10)
    assert await _turn(box) == ("test-model", None)

    assert "default profile set to Deep" in await _say(box, "/model-global Deep")

    assert await _turn(box) == ("deep-model", "high")
    saved = yaml.safe_load((box.instance / "config.yaml").read_text())
    assert saved["default_profile"] == "Deep"


async def test_a_subagent_of_its_own_nothing_runs_on_the_default_profile(
    box: Box,
) -> None:
    agents = box.instance / "agents"
    agents.mkdir()
    (agents / "helper.md").write_text(
        "---\nname: helper\ndescription: helps\n---\nHelp.\n"
    )
    box.write(
        {},
        model_profiles={"Everyday": EVERYDAY, "Deep": DEEP},
        default_profile="Deep",
        agents_dir=str(agents),
        gate={"approved": ["spawn_agent"]},
    )
    await box.start()
    box.provider.route("Help.", [text_turn("done")])
    box.provider.route(
        "go",
        [
            tool_turn(
                "spawn_agent",
                {"name": "helper", "task": "look", "permission_groups": ["readonly"]},
            ),
            text_turn("spawned"),
            text_turn("heard"),
        ],
    )
    await _say(box, "/model Everyday")

    await _say(box, "go")

    async with asyncio.timeout(10):
        while "deep-model" not in box.provider.models:
            await asyncio.sleep(0.05)
    at = box.provider.models.index("deep-model")
    assert box.provider.samplings[at].effort == "high"


async def test_what_is_wrong_with_profiles_is_said_and_the_chat_works(
    box: Box,
) -> None:
    _write(box, Deep=DEEP)
    await box.start(*[text_turn("ok")] * 10)
    await _say(box, "/model Deep")
    box.write(
        {},
        models={},
        model_profiles={"Everyday": EVERYDAY, "Broken": {"effort": "low"}},
        default_profile="Gone",
    )

    box.send("/reload")
    card, number = await box.card()
    assert "Broken" in card and "Gone" in card
    box.send(f"yes {number}")
    await box.read("[chief] Reload:")

    assert "until the profile Deep is set up again" in await _say(box, "/model")
    assert await _turn(box) == ("test-model", None)
    # The owner is told once the reload is done.
    async with asyncio.timeout(10):
        history = ""
        while "on a model profile that is gone" not in history:
            await asyncio.sleep(0.05)
            history = str(await box.app.store.load("web:main"))
    assert "Broken" in history and "Gone" in history


def _old_config(box: Box) -> None:
    box.write(
        {},
        models={"default": "test-model", "default_effort": "high"},
        compaction={"limit": 50_000},
    )


async def _settled(box: Box) -> list[object]:
    """What each chat runs on: its request's model and effort, and its limit."""
    seen: list[object] = []
    for thread in ("plain", "model", "effort", "limit"):
        seen.append(await _turn(box, thread=thread))
        shown = await _say(box, "/autocompact", thread)
        seen.append(shown.split(",")[0])
    return seen


async def test_an_upgraded_instance_runs_every_chat_as_before(
    box: Box,
) -> None:
    _old_config(box)
    await box.start(*[text_turn("ok")] * 20)
    await _say(box, "/model own-model", "model")
    await _say(box, "/effort low", "effort")
    await _say(box, "/autocompact 60k", "limit")
    before = await _settled(box)
    path = box.instance / "config.yaml"

    upgrade_profiles(box.app.manager)

    saved = yaml.safe_load(path.read_text())
    assert saved["model_profiles"] == {
        "Everyday": {"model": "test-model", "effort": "high", "autocompact": 50_000}
    }
    assert saved["default_profile"] == "Everyday"
    # Both blocks held nothing else, so they are gone.
    assert "models" not in saved and "compaction" not in saved
    assert await _settled(box) == before

    await box.stop()
    written = path.read_text()
    await box.start(*[text_turn("ok")] * 10)
    upgrade_profiles(box.app.manager)
    assert path.read_text() == written
    assert await _settled(box) == before


async def test_model_default_says_the_chat_leaves_its_profile(box: Box) -> None:
    _write(box, Deep=DEEP)
    await box.start(*[text_turn("ok")] * 4)
    await _say(box, "/model Deep")

    assert "left the profile Deep" in await _say(box, "/model default")

    assert await _turn(box) == ("test-model", None)


async def test_a_profiles_removed_model_is_told(box: Box) -> None:
    backends = {"gone-soon": {"backend": "default", "model": "v/m"}}
    profiles = {"Everyday": EVERYDAY, "Deep": {"model": "gone-soon"}}
    box.write(
        {},
        models={},
        model_profiles=profiles,
        default_profile="Everyday",
        provider_aliases=backends,
    )
    await box.start(*[text_turn("ok")] * 10)
    await _say(box, "/model Deep")

    box.write({}, models={}, model_profiles=profiles, default_profile="Everyday")
    await box.reload()

    said = await _say(box, "/model")
    assert "until gone-soon is set up again" in said and "profile Deep" in said
    async with asyncio.timeout(10):
        history = ""
        while "gone-soon" not in history or "no longer set up" not in history:
            await asyncio.sleep(0.05)
            history = str(await box.app.store.load("web:main"))


async def test_a_rename_cut_short_by_a_crash_is_finished_at_the_next_start(
    box: Box,
) -> None:
    _write(box, Deep=DEEP)
    await box.start(text_turn("ok"))
    await _say(box, "/model Deep")
    await box.stop()
    agent = box.instance / "agents/helper.md"
    agent.parent.mkdir(exist_ok=True)
    agent.write_text("---\nname: helper\ndescription: d\nmodel: Deep\n---\nDo it.\n")
    # What a crash leaves: the name written down and in config.yaml, and nowhere else.
    record = renames_file(box.instance / "data/chief.db")
    note_rename(record, "Deep", "Deeper")
    _write(box, Deeper=DEEP)

    await box.start(text_turn("ok"))

    assert await _turn(box) == ("deep-model", "high")
    assert 'model: "Deeper"' in agent.read_text()
    assert not record.exists()

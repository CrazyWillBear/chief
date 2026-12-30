"""The owner is told once about an edited classifier the release did not update."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chief.agent.manager import SessionManager
from chief.config import Config
from chief.daemon import App
from chief.dispatch import Dispatcher
from chief.entrypoint import tell_after_resumes
from chief.persistence.session_files import SessionFiles
from chief.persistence.store import MessageStore
from chief.stale_copies import report_stale_copies, report_texting_chats
from tests.fakes import CapturingAdapter, FakeProvider
from tests.test_dispatch import make_manager

NOTICE = (
    "`classifiers/tool-approval.md` differs from the shipped copy, so this release "
    "did not update it. Compare it with the shipped copy in the package and merge "
    "by hand."
)
RETIRED = (
    "This release no longer ships `skills/swarm/SKILL.md`. Yours had been edited, "
    "so it was kept. The `squads` skill replaces it; delete yours if you no longer "
    "want it."
)


def _app(
    store: MessageStore, web: CapturingAdapter, manager: SessionManager | None = None
) -> App:
    """A daemon-shaped app over the real session manager and dispatcher."""
    dispatcher = Dispatcher(manager or make_manager(FakeProvider([]), store))
    dispatcher.register(web)
    return cast(
        App, SimpleNamespace(config=Config(), dispatcher=dispatcher, store=store)
    )


def _kept(tmp_path: Path, text: str) -> list[tuple[str, Path]]:
    shipped = tmp_path / "shipped" / "tool-approval.md"
    shipped.parent.mkdir(exist_ok=True)
    shipped.write_text(text)
    return [("classifiers/tool-approval.md", shipped)]


async def test_an_edited_classifier_is_reported_once_and_recorded(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")

    await report_stale_copies(app, tmp_path, kept)

    assert web.sent == [("web:main", NOTICE)]
    history = await store.load("web:main")
    assert [(m["role"], m["content"]) for m in history] == [("assistant", NOTICE)]


async def test_the_same_shipped_file_is_not_reported_again(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    await report_stale_copies(app, tmp_path, kept)

    await report_stale_copies(app, tmp_path, kept)

    assert len(web.sent) == 1
    assert len(await store.load("web:main")) == 1


async def test_a_changed_shipped_file_is_reported_again(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    await report_stale_copies(app, tmp_path, kept)

    kept[0][1].write_text("shipped v2\n")
    await report_stale_copies(app, tmp_path, kept)

    assert [text for _, text in web.sent] == [NOTICE, NOTICE]


async def test_a_notice_that_cannot_be_recorded_is_retried_next_time(
    tmp_path: Path, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    real_append = store.append

    async def disk_full(thread_key: str, messages: list[dict[str, Any]]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(store, "append", disk_full)
    await report_stale_copies(app, tmp_path, kept)
    assert web.sent == []

    monkeypatch.setattr(store, "append", real_append)
    await report_stale_copies(app, tmp_path, kept)
    assert len(web.sent) == 1


async def test_a_notice_waits_while_a_cached_thread_has_an_unanswered_call(
    tmp_path: Path, store: MessageStore
) -> None:
    # A turn that failed after its call was stored leaves the call unanswered in
    # a session that is already cached, so no boot-time repair ran. A notice
    # between the call and its result would break every later turn.
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "x", "arguments": "{}"},
    }
    manager = make_manager(FakeProvider([]), store)
    await manager.get_or_create("web:main", "web")
    await store.append(
        "web:main", [{"role": "assistant", "content": "", "tool_calls": [call]}]
    )
    web = CapturingAdapter("web")
    app = _app(store, web, manager)
    kept = _kept(tmp_path, "shipped v1\n")

    await report_stale_copies(app, tmp_path, kept)

    assert web.sent == []
    assert not (tmp_path / "stale-copies.json").exists()
    assert len(await store.load("web:main")) == 1

    await store.append(
        "web:main",
        [{"role": "tool", "tool_call_id": "c1", "content": "error: interrupted"}],
    )
    await report_stale_copies(app, tmp_path, kept)
    assert web.sent == []  # the turn still owes its reply

    await store.append("web:main", [{"role": "assistant", "content": "stopped"}])
    await report_stale_copies(app, tmp_path, kept)

    history = await store.load("web:main")
    assert [m["role"] for m in history] == [
        "assistant",
        "tool",
        "assistant",
        "assistant",
    ]
    assert history[-1]["content"] == NOTICE
    assert web.sent == [("web:main", NOTICE)]


async def test_a_notice_waits_for_a_running_turn(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    manager = make_manager(FakeProvider([]), store)
    session = await manager.get_or_create("web:main", "web")
    app = _app(store, web, manager)
    kept = _kept(tmp_path, "shipped v1\n")

    async with session.lock:
        telling = asyncio.create_task(report_stale_copies(app, tmp_path, kept))
        await asyncio.sleep(0.05)
        assert await store.load("web:main") == []

    await telling
    assert [m["content"] for m in await store.load("web:main")] == [NOTICE]


async def test_the_notice_follows_the_resumed_turns(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    gate = asyncio.Event()

    async def resumed_turn() -> None:
        await gate.wait()
        await store.append("web:main", [{"role": "assistant", "content": "the reply"}])

    resuming = [asyncio.create_task(resumed_turn())]
    telling = asyncio.create_task(tell_after_resumes(app, tmp_path, kept, resuming))
    await asyncio.sleep(0.05)
    assert web.sent == []
    assert await store.load("web:main") == []

    gate.set()
    await telling
    history = await store.load("web:main")
    assert [m["content"] for m in history] == ["the reply", NOTICE]


async def test_a_notice_still_waiting_at_shutdown_is_never_written(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    gate = asyncio.Event()

    async def resumed_turn() -> None:
        await gate.wait()
        await store.append("web:main", [{"role": "assistant", "content": "the reply"}])

    resuming = [asyncio.create_task(resumed_turn())]
    telling = asyncio.create_task(tell_after_resumes(app, tmp_path, kept, resuming))
    await asyncio.sleep(0.05)

    # Shutdown order: the notice first, so a cancelled resume never lets it in.
    telling.cancel()
    resuming[0].cancel()
    await asyncio.wait({telling, *resuming})

    assert web.sent == []
    assert await store.load("web:main") == []


async def test_a_retired_copy_is_reported_once_as_no_longer_shipped(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept: list[tuple[str, Path | None]] = [("skills/swarm/SKILL.md", None)]

    await report_stale_copies(app, tmp_path, kept)
    await report_stale_copies(app, tmp_path, kept)

    assert web.sent == [("web:main", RETIRED)]
    history = await store.load("web:main")
    assert [(m["role"], m["content"]) for m in history] == [("assistant", RETIRED)]


async def test_nothing_kept_touches_nothing(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")

    await report_stale_copies(_app(store, web), tmp_path, [])

    assert web.sent == []
    assert not (tmp_path / "stale-copies.json").exists()


async def _boot(app: App, data_dir: Path) -> None:
    await tell_after_resumes(app, data_dir, [], [])


async def test_a_named_imessage_chat_now_on_texting_is_told_of_once(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    for key in ("research", "taxes", "+15558888", "a@example.com", "chat1234567890"):
        await store.ensure_session(key, "imessage")
    await store.ensure_session("web:notes", "web")
    SessionFiles().set_tools_list("taxes", ["full"])

    await _boot(app, tmp_path)
    await store.ensure_session("later", "imessage")
    await _boot(_app(store, web), tmp_path)

    [(thread, text)] = web.sent
    assert thread == "web:main"
    assert "`research`" in text and "`texting`" in text
    for other in ("taxes", "+15558888", "a@example.com", "chat1234567890", "web:notes"):
        assert other not in text
    assert await store.channel("research") == "imessage"
    assert SessionFiles().tools("research") is None


async def test_no_notice_when_no_named_imessage_chat_is_on_texting(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    await store.ensure_session("+15558888", "imessage")
    await store.ensure_session("web:notes", "web")
    await _boot(_app(store, web), tmp_path)
    assert web.sent == []
    assert not (tmp_path / "stale-copies.json").exists()


async def test_the_texting_notice_is_kept_beside_the_edited_copies(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    await store.ensure_session("research", "imessage")
    for _ in range(2):
        await tell_after_resumes(app, tmp_path, kept, [])
    assert len(web.sent) == 2


async def test_a_texting_notice_that_cannot_be_recorded_is_retried(
    tmp_path: Path, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    await store.ensure_session("research", "imessage")

    async def disk_full(thread_key: str, messages: list[dict[str, Any]]) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(store, "append", disk_full)
        await report_texting_chats(app, tmp_path)
    assert web.sent == []
    await report_texting_chats(app, tmp_path)
    assert len(web.sent) == 1


def _models_app(
    store: MessageStore, web: CapturingAdapter, tmp_path: Path, **config: Any
) -> App:
    app = _app(store, web)
    app.config = Config(classifiers_dir=tmp_path / "cls", **config)
    return app


def _classifier(tmp_path: Path, name: str, model: str = "") -> None:
    root = tmp_path / "cls"
    root.mkdir(exist_ok=True)
    line = f"model: {model}\n" if model else ""
    (root / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: d\nlabels: [YES, NO]\n{line}---\nbody\n"
    )


JEV_FIRST = {"default": "m", "classifier": "jev"}


async def test_jev_without_a_key_is_told_once_and_again_when_it_changes(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "wake-judge")
    for _ in range(2):
        await _boot(_models_app(store, web, tmp_path, models=JEV_FIRST), tmp_path)
    [(_, text)] = web.sent
    assert "`models.classifier`" in text and "the backup answers" in text
    assert "Nothing can answer" not in text

    dead = {**JEV_FIRST, "classifier_backup": "jev"}
    await _boot(_models_app(store, web, tmp_path, models=dead), tmp_path)
    assert "Nothing can answer `wake-judge`" in web.sent[-1][1]

    # A key settles it; losing the key later is news again.
    keyed = _models_app(store, web, tmp_path, models=dead, typesafe_api_key="k")
    await _boot(keyed, tmp_path)
    assert len(web.sent) == 2
    await _boot(_models_app(store, web, tmp_path, models=dead), tmp_path)
    assert len(web.sent) == 3


async def test_the_files_that_take_over_from_jev_are_named(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "mine", "haiku")
    _classifier(tmp_path, "settled", "haiku")
    _classifier(tmp_path, "plain")
    _classifier(tmp_path, "same", "jev")
    app = _models_app(
        store, web, tmp_path, typesafe_api_key="k", classifiers={"settled": "jev"}
    )
    for _ in range(2):
        await _boot(app, tmp_path)
    [(_, text)] = web.sent
    assert "`mine` (haiku)" in text
    assert not any(f"`{name}`" in text for name in ("settled", "plain", "same"))


@pytest.mark.parametrize(
    "config",
    [
        {},  # no key, and nothing asks for jev
        {"typesafe_api_key": "k", "models": {"default": "m", "classifier": "sonnet"}},
    ],
)
async def test_no_classifier_notice_where_jev_was_never_expected(
    tmp_path: Path, store: MessageStore, config: dict[str, Any]
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "mine", "haiku")
    await _boot(_models_app(store, web, tmp_path, **config), tmp_path)
    assert web.sent == []

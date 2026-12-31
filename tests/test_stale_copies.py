"""The owner is told once about an edited classifier the release did not update."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chief.agent.manager import SessionManager
from chief.classifier_files import Record, save_records
from chief.config import ClassifierSettings, Config
from chief.daemon import App
from chief.dispatch import Dispatcher
from chief.entrypoint import tell_after_resumes
from chief.persistence.session_files import SessionFiles
from chief.persistence.store import MessageStore
from chief.stale_copies import report_stale_copies, report_texting_chats
from tests.fakes import CapturingAdapter, FakeProvider
from tests.test_dispatch import make_manager

NOTICE = (
    "`classifiers/tool-approval.md` has your edits, so this release kept your "
    "wording. Core's wording differs: `-` lines are yours, `+` lines are core's.\n"
    "To settle it, open Settings, then Classifiers, on the web page. **Use chief's "
    "version** puts "
    "core's wording back and keeps yours under `classifiers/kept`. **Keep mine** "
    "keeps yours and stops this notice."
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

    await report_stale_copies(app, tmp_path, kept, tmp_path)

    assert web.sent == [("web:main", NOTICE)]
    history = await store.load("web:main")
    assert [(m["role"], m["content"]) for m in history] == [("assistant", NOTICE)]


async def test_the_same_shipped_file_is_not_reported_again(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    await report_stale_copies(app, tmp_path, kept, tmp_path)

    await report_stale_copies(app, tmp_path, kept, tmp_path)

    assert len(web.sent) == 1
    assert len(await store.load("web:main")) == 1


async def test_a_changed_shipped_file_is_reported_again(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    await report_stale_copies(app, tmp_path, kept, tmp_path)

    kept[0][1].write_text("shipped v2\n")
    await report_stale_copies(app, tmp_path, kept, tmp_path)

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
    await report_stale_copies(app, tmp_path, kept, tmp_path)
    assert web.sent == []

    monkeypatch.setattr(store, "append", real_append)
    await report_stale_copies(app, tmp_path, kept, tmp_path)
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

    await report_stale_copies(app, tmp_path, kept, tmp_path)

    assert web.sent == []
    assert not (tmp_path / "stale-copies.json").exists()
    assert len(await store.load("web:main")) == 1

    await store.append(
        "web:main",
        [{"role": "tool", "tool_call_id": "c1", "content": "error: interrupted"}],
    )
    await report_stale_copies(app, tmp_path, kept, tmp_path)
    assert web.sent == []  # the turn still owes its reply

    await store.append("web:main", [{"role": "assistant", "content": "stopped"}])
    await report_stale_copies(app, tmp_path, kept, tmp_path)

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
        telling = asyncio.create_task(
            report_stale_copies(app, tmp_path, kept, tmp_path)
        )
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
    telling = asyncio.create_task(
        tell_after_resumes(app, tmp_path, kept, resuming, tmp_path)
    )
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
    telling = asyncio.create_task(
        tell_after_resumes(app, tmp_path, kept, resuming, tmp_path)
    )
    await asyncio.sleep(0.05)

    # Shutdown order: the notice first, so a cancelled resume never lets it in.
    telling.cancel()
    resuming[0].cancel()
    await asyncio.wait({telling, *resuming})

    assert web.sent == []
    assert await store.load("web:main") == []


async def test_the_notice_names_the_checks_core_added_to_the_copy(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    save_records(
        tmp_path / "classifiers",
        {"tool-approval.md": Record(digest="", added=("b",))},
    )

    await report_stale_copies(app, tmp_path, kept, tmp_path)

    [(_, text)] = web.sent
    assert "Core's new checks `b` were added to it and run." in text


async def test_a_copy_is_reported_again_when_core_adds_checks_to_it(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\n")
    await report_stale_copies(app, tmp_path, kept, tmp_path)
    save_records(
        tmp_path / "classifiers",
        {"tool-approval.md": Record(digest="", added=("b",))},
    )

    await report_stale_copies(app, tmp_path, kept, tmp_path)

    assert len(web.sent) == 2
    assert web.sent[0] == ("web:main", NOTICE)
    assert "Core's new checks `b` were added to it and run." in web.sent[1][1]


async def test_a_retired_copy_is_reported_once_as_no_longer_shipped(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept: list[tuple[str, Path | None]] = [("skills/swarm/SKILL.md", None)]

    await report_stale_copies(app, tmp_path, kept, tmp_path)
    await report_stale_copies(app, tmp_path, kept, tmp_path)

    assert web.sent == [("web:main", RETIRED)]
    history = await store.load("web:main")
    assert [(m["role"], m["content"]) for m in history] == [("assistant", RETIRED)]


async def test_nothing_kept_touches_nothing(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")

    await report_stale_copies(_app(store, web), tmp_path, [], tmp_path)

    assert web.sent == []
    assert not (tmp_path / "stale-copies.json").exists()


async def _boot(app: App, data_dir: Path) -> None:
    await tell_after_resumes(app, data_dir, [], [], data_dir)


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
        await tell_after_resumes(app, tmp_path, kept, [], tmp_path)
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


async def test_the_files_that_decide_are_named_with_the_model_they_displace(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "mine", "haiku")
    _classifier(tmp_path, "settled", "haiku")
    _classifier(tmp_path, "plain")
    _classifier(tmp_path, "same", "jev")
    app = _models_app(
        store,
        web,
        tmp_path,
        typesafe_api_key="k",
        classifiers={"settled": ClassifierSettings(model="jev")},
    )
    for _ in range(2):
        await _boot(app, tmp_path)
    [(_, text)] = web.sent
    assert "`mine` (haiku, not jev)" in text
    assert not any(f"`{name}`" in text for name in ("settled", "plain", "same"))


async def test_a_file_that_beats_the_classifier_model_is_told_with_or_without_a_key(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "mine", "haiku")
    sonnet = {"default": "m", "classifier": "sonnet"}
    keyed = _models_app(store, web, tmp_path, models=sonnet, typesafe_api_key="k")
    await _boot(keyed, tmp_path)
    await _boot(_models_app(store, web, tmp_path, models=sonnet), tmp_path)
    [(_, text)] = web.sent  # the same news either way, so told once
    assert "`mine` (haiku, not sonnet)" in text

    opus = {**sonnet, "classifier": "opus"}
    await _boot(_models_app(store, web, tmp_path, models=opus), tmp_path)
    assert "`mine` (haiku, not opus)" in web.sent[-1][1] and len(web.sent) == 2


async def test_a_configured_classifier_that_no_file_has_is_named_until_it_does(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "wake-judge")
    own = {
        "wake-judge": ClassifierSettings(model="haiku"),
        "wake-jugde": ClassifierSettings(model="haiku"),
    }
    for _ in range(2):
        await _boot(_models_app(store, web, tmp_path, classifiers=own), tmp_path)
    [(_, text)] = web.sent
    assert "`wake-jugde`" in text and "`wake-judge`" not in text
    assert "sets something for" in text

    _classifier(tmp_path, "wake-jugde")
    await _boot(_models_app(store, web, tmp_path, classifiers=own), tmp_path)
    assert len(web.sent) == 1


async def test_a_threshold_alone_names_a_classifier_with_no_file(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "wake-judge")
    own = {"wake-jugde": ClassifierSettings(thresholds={"leak": 0.2})}
    await _boot(_models_app(store, web, tmp_path, classifiers=own), tmp_path)
    [(_, text)] = web.sent
    assert "`wake-jugde`" in text


async def test_no_classifier_notice_where_the_same_model_answers_as_before(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "mine", "haiku")
    _classifier(tmp_path, "tool-approval", "haiku")
    models = {"default": "m", "approval": "sonnet"}
    await _boot(_models_app(store, web, tmp_path, models=models), tmp_path)
    assert web.sent == []


async def test_an_edited_classifier_notice_shows_the_diff_and_both_choices(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    app = _app(store, web)
    kept = _kept(tmp_path, "shipped v1\nnew line\n")
    home = tmp_path / "home"
    (home / "classifiers").mkdir(parents=True)
    (home / "classifiers" / "tool-approval.md").write_text("mine\nnew line\n")

    await report_stale_copies(app, tmp_path, kept, home)

    [(_, text)] = web.sent
    assert "-mine" in text and "+shipped v1" in text
    assert "Use chief's version" in text and "Keep mine" in text
    assert "merge by hand" not in text


def _copy_of(tmp_path: Path, file: str, name: str) -> None:
    """An owner's classifier file, under ``file``, declaring the classifier ``name``."""
    root = tmp_path / "cls"
    root.mkdir(exist_ok=True)
    (root / file).write_text(
        f"---\nname: {name}\ndescription: d\nlabels: [YES, NO]\n---\nbody\n"
    )


def _unused(file: str) -> str:
    return (
        f"`classifiers/{file}` is not used: another file has this name. "
        "`classifiers/wake-judge.md` has the name `wake-judge`. Settings, then "
        "Classifiers, on the web page lists both; to use this one ask me to give it "
        "another name, or delete it."
    )


async def test_each_unused_classifier_file_is_told_once(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "wake-judge")
    _copy_of(tmp_path, "a-copy.md", "wake-judge")
    _copy_of(tmp_path, "b-copy.md", "wake-judge")
    for _ in range(2):
        await _boot(_models_app(store, web, tmp_path), tmp_path)
    assert [text for _, text in web.sent] == [
        _unused("a-copy.md"),
        _unused("b-copy.md"),
    ]


async def test_an_unused_classifier_file_is_told_again_once_its_clash_returns(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "wake-judge")
    _copy_of(tmp_path, "a-copy.md", "wake-judge")
    await _boot(_models_app(store, web, tmp_path), tmp_path)
    (tmp_path / "cls" / "a-copy.md").unlink()
    await _boot(_models_app(store, web, tmp_path), tmp_path)
    _copy_of(tmp_path, "a-copy.md", "wake-judge")
    await _boot(_models_app(store, web, tmp_path), tmp_path)
    assert [text for _, text in web.sent] == [_unused("a-copy.md")] * 2


async def test_the_unused_file_is_named_not_the_shipped_one(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    _classifier(tmp_path, "wake-judge")
    _copy_of(tmp_path, "a-copy.md", "wake-judge")
    await _boot(_models_app(store, web, tmp_path), tmp_path)
    [(_, text)] = web.sent
    assert text == _unused("a-copy.md")

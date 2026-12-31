"""The classifier and the tool screen follow a live change to the default model,
unless the config names another model for them."""

import asyncio
import json
import shutil
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.audit import AuditLog
from chief.boot.hooks import build_hooks
from chief.budget import Budget
from chief.classifiers import ClassifierRegistry
from chief.config import ClassifierSettings, Config
from chief.home import code_dir
from chief.persistence.db import make_session_factory
from chief.provider.base import Completion, ProviderEvent, ToolCall
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import FakeProvider, text_turn


@pytest.mark.parametrize(
    ("models", "classifier_model", "screen_model"),
    [
        pytest.param({}, "live", "live", id="unpinned"),
        pytest.param(
            {"default_classifier": "cheap"}, "cheap", "cheap", id="classifier-pinned"
        ),
        pytest.param(
            {"screen_fallback": "screen"}, "live", "screen", id="screen-pinned"
        ),
        pytest.param({"classifier": "first"}, "first", "own", id="classifier"),
        pytest.param({"classifier_backup": "b"}, "b", "b", id="backup-without-a-key"),
    ],
)
async def test_build_hooks_reads_the_live_default_unless_pinned(
    tmp_path: Path,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    models: dict[str, str],
    classifier_model: str,
    screen_model: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    config = Config(
        models={"default": "boot", **models},
        classifiers=(
            {"injection-screen": ClassifierSettings(model="own")}
            if "classifier" in models
            else {}
        ),
        classifiers_dir=code_dir() / "core-classifiers",
        db_path=tmp_path / "chief.db",
    )
    live = ["boot"]
    provider = FakeProvider([text_turn("YES"), text_turn("CLEAN")])
    _, classifier, screen = build_hooks(
        config,
        provider,
        Budget(make_session_factory(engine), cap_usd=0),
        default_model=lambda: live[0],
    )
    live[0] = "live"
    await classifier.classify("wake-judge", "x")
    await screen.check("hello", spend_key="t")
    assert provider.models == [classifier_model, screen_model]


class _StallingProvider:
    """``slow`` never answers; any other model finds the text clean."""

    async def stream(self, *, model: str, **_: object) -> AsyncIterator[ProviderEvent]:
        if model == "slow":
            await asyncio.Event().wait()
        yield Completion(text="CLEAN")


async def test_a_stalled_first_model_leaves_the_booted_screen_its_backup(
    tmp_path: Path, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    config = Config(
        models={"default": "m", "classifier": "slow", "classifier_backup": "fast"},
        classifiers_dir=code_dir() / "core-classifiers",
        db_path=tmp_path / "chief.db",
        hooks_timeout_seconds=1.0,
    )
    log = tmp_path / "audit.jsonl"
    hooks, _, _ = build_hooks(
        config,
        _StallingProvider(),
        Budget(make_session_factory(engine), cap_usd=0),
        AuditLog(log),
        default_model=lambda: "m",
    )
    [(_, screen)] = hooks.post_tool()
    call = ToolCall(id="1", name="shell", arguments={})
    assert await screen(call, "some output") is None  # else it would be withheld
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [
        (r["classifier"], r["model"], r["backup"])
        for r in rows
        if r["kind"] == "classifier"
    ] == [("injection-screen", "fast", True)]


@pytest.mark.parametrize(
    ("models", "expected"),
    [
        pytest.param({}, "big/model", id="unpinned"),
        pytest.param({"default_classifier": "cheap"}, "cheap", id="pinned"),
    ],
)
async def test_a_global_change_reaches_the_booted_classifier_unless_pinned(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    models: dict[str, str],
    expected: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    config = replace(
        make_config(tmp_path, sock_path), models={"default": "test-model", **models}
    )
    provider = FakeProvider([text_turn("YES")])
    app, streams = await boot(config, provider)
    try:
        await app.dispatcher.handle(
            Message(
                channel="cli",
                sender="owner",
                thread_key="cli:a",
                text="/model-global big/model",
            )
        )
        await app.monitor_service._classifier.classify("wake-judge", "x")
        assert provider.models == [expected]
    finally:
        await shutdown(app, streams)


async def test_a_shipped_classifier_keeps_its_name_over_an_owner_file(
    tmp_path: Path, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "classifiers"
    folder.mkdir()
    shutil.copy(code_dir() / "core-classifiers" / "wake-judge.md", folder)
    (folder / "a-mine.md").write_text(
        "---\nname: wake-judge\ndescription: Mine.\nlabels: [YES, NO]\n---\nMine.\n"
    )
    config = Config(
        models={"default": "boot"}, classifiers_dir=folder, db_path=tmp_path / "c.db"
    )
    _, classifier, _ = build_hooks(
        config,
        FakeProvider([]),
        Budget(make_session_factory(engine), cap_usd=0),
        default_model=lambda: "boot",
    )
    core = ClassifierRegistry(code_dir() / "core-classifiers").get("wake-judge")
    assert core is not None
    assert classifier.definition("wake-judge") == core

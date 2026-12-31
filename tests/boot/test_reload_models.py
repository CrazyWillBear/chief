"""``/reload`` moving models, providers and keys under the booted daemon.

The provider is the one the config builds, router and sampling policy and all, over
backends that only record what reaches them.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from chief.budget import Budget
from chief.provider import factory
from chief.provider.base import (
    DEFAULT_SAMPLING,
    Completion,
    ProviderError,
    ProviderEvent,
    Sampling,
    ToolSpec,
)
from tests.boot.browser import PASSWORD, free_port
from tests.boot.test_reload import (
    Box,
    _reload_card_then_yes,
    _save_on_the_classifiers_tab,
)


@dataclass
class Sent:
    url: str
    key: str
    model: str
    temperature: float | None


class Backends:
    """Every backend the factory makes, and what each was asked."""

    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self.refuses_temperature = False
        #: Set to hold each call until it is released.
        self.hold: asyncio.Event | None = None
        self.entered = asyncio.Event()

    def openai(
        self,
        api_key: str,
        *,
        temperature: float = 0.0,
        base_url: str = "https://openrouter.ai/api/v1",
    ) -> "Backend":
        return Backend(self, api_key, base_url, temperature)

    def anthropic(self, api_key: str, *, base_url: str) -> "Backend":
        return Backend(self, api_key, base_url, None)


@dataclass
class Backend:
    all: Backends
    key: str
    url: str
    temperature: float | None

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[ProviderEvent]:
        temperature = self.temperature if sampling.temperature else None
        self.all.sent.append(Sent(self.url, self.key, model, temperature))
        self.all.entered.set()
        if self.all.hold is not None:
            await self.all.hold.wait()
        if self.all.refuses_temperature and sampling.temperature:
            raise ProviderError("OpenRouter HTTP 400: no temperature here")
        yield Completion(text=f"from {self.url} as {model}")


@pytest.fixture
def backends(monkeypatch: pytest.MonkeyPatch) -> Backends:
    made = Backends()
    monkeypatch.setattr(factory, "OpenRouterProvider", made.openai)
    monkeypatch.setattr(factory, "AnthropicProvider", made.anthropic)
    return made


@pytest.fixture
async def box(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Box]:
    for name in ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    box = Box(tmp_path, sock_path)
    monkeypatch.chdir(box.instance)
    (box.instance / "secrets").mkdir()
    secret(box, "openrouter_api_key", "sk-first")
    yield box
    await box.stop()


def secret(box: Box, name: str, value: str) -> None:
    (box.instance / "secrets" / name).write_text(value)


async def apply(box: Box, **settings: Any) -> str:
    """Write ``settings``, ``/reload``, approve; returns the card."""
    box.write({}, **settings)
    return await _reload_card_then_yes(box)


async def ask(box: Box, text: str = "hi", thread: str = "t1") -> str:
    box.send(text, thread)
    return await box.read("from ")


async def command(box: Box, text: str, reply: str, thread: str = "t1") -> str:
    box.send(text, thread)
    return await box.read(reply)


def manager(box: Box) -> Any:
    return box.app.dispatcher._manager


async def nothing_left(box: Box) -> None:
    box.send("/reload")
    assert "needs a restart" not in await box.read("Nothing to reload")


def audit(box: Box) -> str:
    return (box.instance / "data/audit.jsonl").read_text()


async def test_the_address_the_key_and_the_temperature(
    box: Box, backends: Backends
) -> None:
    box.write({}, provider_base_url="https://one/v1")
    await box.start(built=True)
    await ask(box)
    assert backends.sent[-1] == Sent("https://one/v1", "sk-first", "test-model", 0.0)
    session = manager(box).peek("cli:t1")
    assert session is not None
    secret(box, "openrouter_api_key", "sk-second")
    card = await apply(
        box,
        provider_base_url="https://two/v1",
        models={"default": "test-model", "temperature": 0.5},
    )
    assert '"https://one/v1" -> "https://two/v1": chats and the key' in card
    assert "openrouter_api_key: changed" in card
    await ask(box)
    assert backends.sent[-1] == Sent("https://two/v1", "sk-second", "test-model", 0.5)
    assert manager(box).peek("cli:t1") is session
    assert manager(box).compactor._resolver._base_url == "https://two/v1"
    assert "sk-" not in card + audit(box)
    await nothing_left(box)


async def test_a_call_running_during_the_swap_finishes_on_the_old_provider(
    box: Box, backends: Backends
) -> None:
    box.write({}, provider_base_url="https://one/v1")
    await box.start(built=True)
    provider = manager(box)._provider
    backends.hold = asyncio.Event()

    async def call() -> str:
        events = provider.stream(model="test-model", messages=[], tools=[])
        return "".join([e.text async for e in events if isinstance(e, Completion)])

    running = asyncio.create_task(call())
    await asyncio.wait_for(backends.entered.wait(), 5)
    await apply(box, provider_base_url="https://two/v1")
    backends.hold.set()
    assert await running == "from https://one/v1 as test-model"
    assert manager(box)._provider is provider
    assert await call() == "from https://two/v1 as test-model"


ALIAS = {"fast": {"backend": "near", "model": "small"}}
NEAR = {"near": {"base_url": "https://near/v1", "api_key_secret": "near"}}


async def test_backends_and_aliases_come_move_and_go(
    box: Box, backends: Backends
) -> None:
    box.write({})
    await box.start(built=True)
    await command(box, "/model fast", "unknown model")
    secret(box, "near", "sk-near")
    card = await apply(box, provider_backends=NEAR, provider_aliases=ALIAS)
    assert 'provider_aliases."fast": unset -> ' in card
    assert 'provider_backends."near": unset -> openai "https://near/v1"' in card
    assert "sk-" not in card
    await command(box, "/model fast", "model set to fast")
    await ask(box)
    assert backends.sent[-1] == Sent("https://near/v1", "sk-near", "small", 0.0)

    moved = {"near": {**NEAR["near"], "base_url": "https://far/v1"}}
    secret(box, "near", "sk-far")
    card = await apply(box, provider_backends=moved, provider_aliases=ALIAS)
    assert 'openai "https://near/v1" -> openai "https://far/v1"' in card
    assert 'provider_backends."near".api_key: changed' in card
    await ask(box)
    assert backends.sent[-1] == Sent("https://far/v1", "sk-far", "small", 0.0)
    assert "sk-" not in card + audit(box)
    await nothing_left(box)


async def test_a_removed_model_runs_on_the_default_and_the_owner_is_told_once(
    box: Box, backends: Backends
) -> None:
    aliased = {"provider_backends": NEAR, "provider_aliases": ALIAS}
    secret(box, "near", "sk-near")
    box.write({}, **aliased)
    await box.start(built=True)
    await command(box, "/model fast", "model set to fast")
    await ask(box)

    card = await apply(box, provider_backends=NEAR)
    assert 'chats on it use the default model until it is back: "cli:t1"' in card
    assert "test-model" in await ask(box)
    assert backends.sent[-1].model == "test-model"
    said = await command(box, "/model", "model:")
    assert "default, until fast is set up again" in said
    assert await _notices(box) == 1
    assert "no longer set up" not in str(await box.app.store.load("cli:t1"))

    # A restart: the same fallback, and nobody is told again.
    await box.stop()
    await box.start(built=True)
    await ask(box)
    assert backends.sent[-1].model == "test-model"
    assert await _notices(box) == 1

    await apply(box, **aliased)  # the chat's choice was kept
    await ask(box)
    assert backends.sent[-1].model == "small"
    await apply(box, provider_backends=NEAR)  # gone again: news again
    assert await _notices(box) == 2
    # Both records are kept in the walled state folder.
    for name in ("model-aliases.json", "missing-model-told.json"):
        assert (box.instance / "data/state" / name).is_file()
        assert not (box.instance / "data" / name).exists()


async def test_choosing_a_removed_alias_as_written_counts_only_in_its_chat(
    box: Box, backends: Backends
) -> None:
    async def runs_on(thread: str) -> str:
        await ask(box, thread=thread)
        return backends.sent[-1].model

    secret(box, "near", "sk-near")
    slashed: dict[str, Any] = {
        "provider_backends": NEAR,
        "provider_aliases": {"vendor/x": {"backend": "near", "model": "small"}},
    }
    box.write({}, **slashed)
    await box.start(built=True)
    for thread in ("t1", "t2"):
        await command(box, "/model vendor/x", "model set to vendor/x", thread)
    await apply(box, provider_backends=NEAR)
    await command(box, "/model vendor/x", "model set to vendor/x")
    assert await runs_on("t1") == "vendor/x"
    assert await runs_on("t2") == "test-model"

    await box.stop()
    await box.start(built=True)
    assert await runs_on("t1") == "vendor/x"
    assert await runs_on("t2") == "test-model"

    # As the default it runs everywhere it is stored, only while it is that.
    await command(box, "/model-global vendor/x", "set to vendor/x", "t3")
    assert await runs_on("t2") == "vendor/x"
    await command(box, "/model-global a/b", "set to a/b", "t3")
    assert await runs_on("t2") == "a/b"
    assert await runs_on("t1") == "vendor/x"

    await apply(box, **slashed)  # an alias again, then gone again
    await apply(box, provider_backends=NEAR)
    assert await runs_on("t1") == "test-model"


async def test_a_model_removed_while_chief_was_down_is_told_at_boot(
    box: Box, backends: Backends
) -> None:
    secret(box, "near", "sk-near")
    box.write({}, provider_backends=NEAR, provider_aliases=ALIAS)
    await box.start(built=True)
    await command(box, "/model fast", "model set to fast")
    await box.stop()
    box.write({})
    await box.start(built=True)
    await ask(box)
    assert backends.sent[-1].model == "test-model"
    assert await _notices(box) == 1


async def _notices(box: Box) -> int:
    stored = await box.app.store.load("web:main")
    return sum("no longer set up" in str(m.get("content")) for m in stored)


async def test_the_model_roles_classifiers_and_default_effort(
    box: Box, backends: Backends
) -> None:
    box.write({})
    await box.start(built=True)
    await ask(box)
    classifier = box.app.monitor_service._classifier
    card = await apply(
        box,
        models={
            "default": "new/model",
            "downgrade": "cheap/model",
            "classifier": "judge/model",
            "default_effort": "high",
        },
        classifiers={"wake-judge": {"model": "wake/model"}},
    )
    assert 'models."default": "test-model" -> "new/model"' in card
    await ask(box)
    assert backends.sent[-1].model == "new/model"
    defaults = manager(box).defaults
    assert defaults.effort == "high"
    assert defaults.over_budget_model() == "cheap/model"
    first = {
        name: classifier.order(definition)[0]
        for name in ("wake-judge", "injection-screen")
        if (definition := classifier.definition(name))
    }
    assert first == {"wake-judge": "wake/model", "injection-screen": "judge/model"}
    await nothing_left(box)


async def test_classifier_thresholds_apply_after_a_save_on_the_tab(
    box: Box, backends: Backends, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tab gives the classifiers settings of their own, which a reload replaces."""
    port = free_port()
    monkeypatch.setenv("CHIEF_WEB_PASSWORD", PASSWORD)
    box.write({}, web_port=port)
    await box.start(built=True)
    classifier = box.app.monitor_service._classifier
    await _save_on_the_classifiers_tab(port)
    saved = yaml.safe_load((box.instance / "config.yaml").read_text())
    card = await apply(
        box,
        web_port=port,
        models=saved["models"],
        classifiers={
            **saved["classifiers"],
            "injection-screen": {"threshold": 0.9},
            "tool-approval": {"thresholds": {"destructive": 0.95}},
        },
    )
    assert 'classifiers."injection-screen".threshold: unset -> 0.9: less is' in card
    assert 'classifiers."tool-approval".thresholds."destructive"' in card
    assert 'models."classifier"' not in card and '"wake-judge"' not in card
    assert classifier.settings("injection-screen").threshold == 0.9
    assert classifier.settings("tool-approval").thresholds == {"destructive": 0.95}
    assert classifier.settings("wake-judge").model == "test-model"
    assert classifier.models.roles["classifier"] == "test-model"
    await nothing_left(box)


async def test_typesafe(box: Box, backends: Backends) -> None:
    box.write({})
    await box.start(built=True)
    classifier = box.app.monitor_service._classifier
    assert classifier.typesafe is None
    secret(box, "typesafe_api_key", "ts-secret")
    card = await apply(
        box,
        typesafe={
            "screen_tools": ["nothing"],
            "base_url": "https://judge/v1",
            "model": "jev-9",
            "usd_per_mtok": 2,
            "timeout_s": 1,
        },
    )
    assert "typesafe.api_key: changed" in card
    client = classifier.typesafe
    assert client is not None
    assert (client._key, client._url) == ("ts-secret", "https://judge/v1/systemone")
    assert (client._model, client._usd_per_mtok, client._timeout) == ("jev-9", 2, 1)
    assert isinstance(client._budget, Budget)
    assert "ts-secret" not in card + audit(box)
    await nothing_left(box)


async def test_a_refused_config_shows_no_key(box: Box, backends: Backends) -> None:
    secret(box, "near", "sk-near")
    box.write({})
    await box.start(built=True)
    inline = {"fast": {"backend": "nowhere", "model": "m", "api_key": "sk-inline"}}
    said = []
    for bad in (
        {"provider_aliases": inline},
        {"provider_backends": NEAR, "provider_aliases": {"f": {"backend": "x"}}},
        {"provider_backends": {"near": "sk-inline"}},
        {"models": {"default": {"api_key": "sk-inline"}}},
        {"classifiers": {"wake-judge": {"model": {"api_key": "sk-inline"}}}},
        {"classifiers": {"wake-judge": {"threshold": "sk-inline"}}},
    ):
        box.write({}, **bad)
        said.append(await command(box, "/reload", "error:"))
    assert all("config.yaml is invalid" in text for text in said)
    assert "sk-" not in str(said)
    log = box.instance / "data/audit.jsonl"
    assert not log.exists() or "sk-" not in log.read_text()


@pytest.mark.parametrize("saved", [True, False])
async def test_a_setting_learned_off_is_neither_reported_nor_undone(
    box: Box, backends: Backends, monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    if not saved:
        monkeypatch.setattr(factory, "turn_off", lambda *args: False)
    box.write({})
    await box.start(built=True)
    backends.refuses_temperature = True
    await ask(box)
    await nothing_left(box)
    written = (box.instance / "config.yaml").read_text()
    assert ("temperature: off" in written) is saved
    if saved:
        return
    # Kept too through a reload that moves to new backends.
    box.write({}, models={"default": "test-model", "temperature": 0.5})
    assert "provider_aliases" not in await _reload_card_then_yes(box)
    sent = len(backends.sent)
    await ask(box)
    assert [s.temperature for s in backends.sent[sent:]] == [None]

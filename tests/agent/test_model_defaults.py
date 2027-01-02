"""The default effort: which chats take it, and what a refused one does."""

from pathlib import Path
from typing import Any

import pytest

from chief.agent.manager import SessionManager
from chief.agent.model_defaults import ModelDefaults
from chief.config import AliasSpec, ProfileSpec
from chief.model_settings import ModelSettings
from chief.persistence.store import MessageStore
from chief.provider.base import Provider
from chief.provider.model_names import ModelNames, UnknownModelError
from chief.provider.sampling import SamplingPolicy
from chief.tools import ToolRegistry
from tests.fakes import FakeProvider, text_turn
from tests.provider.test_sampling import Backend, refuse_effort_except


@pytest.fixture(autouse=True)
def _own_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Changing the default profile writes config.yaml.
    monkeypatch.chdir(tmp_path)


DEFAULT_MODEL = "sonnet"
REFUSED_DEFAULT = (
    "sonnet rejected xhigh; using medium\n"
    "the profile Everyday still has effort xhigh, so it is tried again "
    "after a restart; /effort-global changes it"
)


def _defaults(model: str, effort: str | None = None, **more: Any) -> ModelDefaults:
    return ModelDefaults({"one": ProfileSpec(model, effort)}, "one", **more)


def _manager(
    store: MessageStore,
    provider: Provider,
    default_effort: str | None,
) -> SessionManager:
    return SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model=DEFAULT_MODEL,
        default_effort=default_effort,
        system_prompt="s",
        max_concurrent=4,
    )


async def _noop_delta(text: str) -> None:
    pass


async def _turn(manager: SessionManager, thread: str = "cli:t") -> str | None:
    """Run one turn and return the owner's notice, if there is one."""
    session = await manager.get_or_create(thread, "cli")
    return (await session.run_turn("hi", _noop_delta, sender="owner")).notice


@pytest.mark.parametrize(
    ("own", "default", "alias", "sent"),
    [
        pytest.param("low", "high", "xhigh", "low", id="own-first"),
        pytest.param(None, "high", "xhigh", "high", id="then-default"),
        pytest.param(None, None, "xhigh", "xhigh", id="then-alias"),
        pytest.param(None, None, None, "medium", id="then-medium"),
        pytest.param(None, "off", "xhigh", None, id="default-off"),
        pytest.param("low", "high", "off", None, id="alias-off-beats-all"),
        pytest.param(None, "high", "off", None, id="alias-off-beats-default"),
    ],
)
async def test_what_a_chat_on_the_default_model_sends(
    store: MessageStore,
    own: str | None,
    default: str | None,
    alias: str | None,
    sent: str | None,
) -> None:
    backend = Backend()
    aliases = {DEFAULT_MODEL: AliasSpec("proxy", "x", effort=alias)}
    policy = SamplingPolicy(backend, aliases, lambda *_: True)
    manager = _manager(store, policy, default)
    await manager.set_effort("cli:t", "cli", own)

    await _turn(manager)

    assert [s.effort for s in backend.sent] == [sent]


@pytest.mark.parametrize(("alias", "sent"), [("low", "low"), (None, "medium")])
async def test_a_chat_on_another_model_is_not_raised_by_the_default(
    store: MessageStore, alias: str | None, sent: str
) -> None:
    backend = Backend()
    aliases = {"haiku": AliasSpec("proxy", "x", effort=alias)}
    policy = SamplingPolicy(backend, aliases, lambda *_: True)
    manager = _manager(store, policy, "high")
    await manager.set_model("cli:t", "cli", "haiku")

    await _turn(manager)

    assert [s.effort for s in backend.sent] == [sent]


async def test_a_live_change_reaches_a_chats_next_turn(store: MessageStore) -> None:
    provider = FakeProvider([text_turn("1"), text_turn("2"), text_turn("3")])
    manager = _manager(store, provider, None)
    await _turn(manager)
    manager.change_default_profile(effort="high")
    await _turn(manager)
    # The effort goes with whatever is the default.
    manager.change_default_profile(model="opus")
    await _turn(manager)

    assert [s.effort for s in provider.samplings] == [None, "high", "high"]


async def test_a_refused_default_effort_becomes_medium_and_the_owner_is_told_once(
    store: MessageStore,
) -> None:
    backend = Backend(refuse_effort_except("medium"))
    manager = _manager(store, SamplingPolicy(backend, {}, lambda *_: True), "xhigh")

    assert await _turn(manager) == REFUSED_DEFAULT
    assert await _turn(manager) is None

    assert [s.effort for s in backend.sent] == ["xhigh", "medium", "medium"]
    assert manager.defaults.effort == "xhigh"  # what is set stays as it is


async def test_a_refusal_counts_only_for_the_model_that_refused(
    store: MessageStore,
) -> None:
    refusals = refuse_effort_except("medium")
    backend = Backend(lambda sent: refusals(sent) if picky[0] else None)
    picky = [True]
    aliases = {"opus": AliasSpec("proxy", "x", effort="low")}
    policy = SamplingPolicy(backend, aliases, lambda *_: True)
    manager = _manager(store, policy, "xhigh")
    assert await _turn(manager) == REFUSED_DEFAULT

    picky[0] = False
    manager.change_default_profile(model="opus")
    assert await _turn(manager) is None
    assert backend.sent[-1].effort == "xhigh"  # not medium, which opus never needed

    manager.change_default_profile(model=DEFAULT_MODEL)
    assert await _turn(manager) is None
    assert backend.sent[-1].effort == "medium"  # still remembered


def test_setting_the_default_effort_forgets_what_was_refused() -> None:
    defaults = _defaults("sonnet", "xhigh")
    assert defaults.refused("sonnet", "xhigh")
    assert not defaults.refused("sonnet", "xhigh")  # a turn beside it said so already
    assert defaults.effort_for("sonnet") == "medium"
    defaults.set({"one": ProfileSpec("sonnet", "xhigh")}, "one")
    assert defaults.effort_for("sonnet") == "xhigh"


async def test_a_chats_own_refused_level_leaves_the_same_default_to_be_told_later(
    store: MessageStore,
) -> None:
    backend = Backend(refuse_effort_except("medium"))
    manager = _manager(store, SamplingPolicy(backend, {}, lambda *_: True), "xhigh")
    await manager.set_effort("cli:t", "cli", "xhigh")

    assert await _turn(manager) == "sonnet rejected xhigh; using medium"
    assert manager.files.effort("cli:t") is None
    assert manager.defaults.effort_for(DEFAULT_MODEL) == "xhigh"

    # The next chat to use the default is the one that drops it, and says so.
    assert await _turn(manager, "cli:next") == REFUSED_DEFAULT
    assert manager.defaults.effort_for(DEFAULT_MODEL) == "medium"
    assert await _turn(manager, "cli:next") is None
    assert await _turn(manager) is None
    tried = ["xhigh", "medium"]
    assert [s.effort for s in backend.sent] == [*tried, *tried, "medium", "medium"]


def test_a_refusal_leaves_a_default_changed_since() -> None:
    defaults = _defaults("sonnet", "high")
    # What the default was as the turn started, then another model's refusal.
    assert not defaults.refused("sonnet", "xhigh")
    assert not defaults.refused("haiku", "high")
    assert defaults.effort == "high"


def test_a_missing_stored_model_runs_on_the_default_until_it_is_back() -> None:
    names = ModelNames()
    names.update({"fast": AliasSpec("proxy", "m")})
    defaults = _defaults("sonnet", downgrade="fast", names=names)
    assert defaults.own("fast", "web:a") == "fast" == defaults.over_budget_model()
    names.update({})
    assert defaults.own("fast", "web:a") is None and defaults.own(None, "web:a") is None
    assert defaults.over_budget_model() is None
    assert defaults.own("vendor/x", "web:a") == "vendor/x"


def test_a_model_configured_now_runs_though_its_name_once_was_an_alias() -> None:
    names = ModelNames()
    spec = AliasSpec("proxy", "m")
    names.update({"vendor/x": spec, "local": spec})
    names.update({})
    defaults = _defaults("sonnet", downgrade="vendor/x", names=names)
    assert defaults.own("vendor/x", "web:a") is None  # a stored choice
    assert defaults.over_budget_model() == "vendor/x" == defaults.configured("vendor/x")
    assert defaults.configured("local") is None
    defaults.set({"one": ProfileSpec("local")}, "one")
    assert defaults.own("local", "web:a") == "local" == defaults.configured("local")


def _two_profiles() -> ModelDefaults:
    profiles = {
        "Everyday": ProfileSpec("day/model"),
        "Deep": ProfileSpec("deep/model"),
    }
    return ModelDefaults(profiles, "Everyday")


@pytest.mark.parametrize("name", ["Deep", " Deep ", "v/other", "day/model"])
def test_a_profile_or_a_model_may_be_named(name: str) -> None:
    assert _two_profiles().check_name(name, frozenset()) == name.strip()


def test_an_unknown_name_is_refused_with_the_names_there_are() -> None:
    with pytest.raises(UnknownModelError) as refused:
        _two_profiles().check_name("Deeper", frozenset({"opus"}))

    for name in ("opus", "day/model", "Everyday", "Deep"):
        assert name in str(refused.value)


def test_what_a_subagent_named_runs_on_follows_the_live_profiles() -> None:
    defaults = _two_profiles()

    assert defaults.subagent_model("Deep") == "deep/model"
    assert defaults.subagent_model("v/other") == "v/other"
    assert defaults.subagent_model(None) is None

    defaults.set({"Everyday": ProfileSpec("day/model")}, "Everyday")
    assert defaults.subagent_model("Deep") is None


def test_a_bare_model_id_a_subagent_names_is_sent_as_written() -> None:
    assert _two_profiles().subagent_model("llama3.2") == "llama3.2"


def test_a_profile_deleted_before_a_restart_is_still_known_to_be_gone() -> None:
    seen: set[str] = set()
    profiles = {"Everyday": ProfileSpec("day/model"), "Deep": ProfileSpec("d/m")}
    ModelDefaults(profiles, "Everyday", names=ModelNames(profiles=seen))

    restarted = ModelDefaults(
        {"Everyday": ProfileSpec("day/model")},
        "Everyday",
        names=ModelNames(profiles=seen),
    )

    assert restarted.subagent_model("Deep") is None


async def test_followers_counts_other_profiles_that_take_the_default_effort(
    store: MessageStore,
) -> None:
    manager = _manager(store, FakeProvider([]), None)
    manager.set_profiles(
        {
            "Everyday": ProfileSpec(DEFAULT_MODEL, "high"),
            "Bare": ProfileSpec("a/b"),
            "Fixed": ProfileSpec("a/b", "low"),
        },
        "Everyday",
    )
    await manager.get_or_create("cli:plain", "cli")
    for thread, profile in (("bare", "Bare"), ("own", "Bare"), ("fixed", "Fixed")):
        await manager.pick_profile(f"cli:{thread}", "cli", profile)
    await manager.set_model("cli:own", "cli", "c/d")

    count = await ModelSettings(manager, frozenset(), {}).followers()

    assert (count.chats, count.model, count.effort) == (4, 1, 3)

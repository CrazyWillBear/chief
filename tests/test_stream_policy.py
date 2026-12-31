"""StreamPolicy: value type, resolution, config coercion, and store round-trip."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.config import coerce
from chief.config.schema import ConfigError
from chief.persistence.db import make_session_factory
from chief.persistence.store import MessageStore
from chief.policy import (
    COARSE,
    RICH,
    StreamPolicy,
    guard_audience,
    is_address,
    owner_audience,
    partial_base,
    resolve,
)

_DEFAULTS = {"imessage": RICH, "web": RICH}
_OWNER = ("+15550009999",)


def _guard(channel: str, thread: str, override: dict[str, object] | None) -> bool:
    return guard_audience(channel, thread, override, _DEFAULTS, _OWNER)


@pytest.mark.parametrize(
    ("key", "address"),
    [
        ("+15550009999", True),
        ("(555) 000-9999", True),
        ("262966", True),  # a short code
        ("someone@example.com", True),
        ("0123456789abcdef0123456789ABCDEF", True),
        ("chat123456789", True),
        ("urn:biz:00000000-aaaa-bbbb-cccc-000000000000", True),
        ("12345", True),
        ("1234", False),
        ("365", False),
        ("2026-12-30", False),
        ("30-12-2026", False),
        ("chat2", False),
        ("chat20261230", False),
        ("AMAZON", False),  # a named SMS sender looks just like a chat name
        ("research", False),
        ("research 2", False),
        ("chat about 5", False),
        ("web:notes@home", False),
    ],
)
def test_which_keys_are_an_address(key: str, address: bool) -> None:
    assert is_address(key) is address


_CLEARED: dict[str, object] = {"send_guard": False}


@pytest.mark.parametrize(
    ("channel", "thread", "override", "guarded"),
    [
        ("web", "web:main", None, False),
        ("cli", "cli:t", None, False),
        ("imessage", "+15550009999", None, False),  # the owner's own handle
        ("imessage", "15550009999", None, False),
        ("imessage", "+15551234567", None, True),
        ("imessage", "+15551234567", _CLEARED, False),
        # A channel a package added, with no default of its own: guarded until
        # the owner says otherwise.
        ("signal", "+15551234567", None, True),
        ("signal", "+15551234567", _CLEARED, False),
    ],
)
def test_who_the_send_guard_covers(
    channel: str, thread: str, override: dict[str, object] | None, guarded: bool
) -> None:
    assert _guard(channel, thread, override) is guarded


def test_owner_audience_internal_surfaces_and_owner_handles_only() -> None:
    assert owner_audience("web", "web:x", _OWNER) is True
    assert owner_audience("cli", "cli:t", _OWNER) is True
    assert owner_audience("imessage", "15550009999", _OWNER) is True
    assert owner_audience("imessage", "+15551234567", _OWNER) is False
    assert owner_audience("imessage", "0" * 32, _OWNER) is False  # a group
    # Fails closed: an unknown channel is not an owner surface.
    assert owner_audience("signal", "+15550009999x", _OWNER) is False


@pytest.mark.parametrize("channel", ["web", "cli", "imessage", "signal"])
def test_a_key_that_names_a_person_is_the_owners_only_if_it_is_their_handle(
    channel: str,
) -> None:
    for key in ("+15551234567", "(555) 123-4567", "someone@example.com", "0" * 32):
        assert owner_audience(channel, key, _OWNER) is False
    assert owner_audience(channel, "+15550009999", _OWNER) is True


def test_from_dict_fills_what_is_missing() -> None:
    assert StreamPolicy.from_dict({"deltas": True}) == StreamPolicy(
        deltas=True, tools=False, results="off", send_guard=False
    )
    assert StreamPolicy.from_dict({"deltas": False}, base=RICH) == StreamPolicy(
        deltas=False, tools=True, results="lazy", send_guard=True
    )


def test_from_dict_refuses_an_unknown_key_naming_it() -> None:
    with pytest.raises(ValueError, match="bogus"):
        StreamPolicy.from_dict({"deltas": True, "bogus": 1})


def test_a_partial_fills_from_the_override_or_else_the_channel_default() -> None:
    assert partial_base("web", {"results": "off"}, _DEFAULTS) == StreamPolicy.from_dict(
        {"results": "off"}
    )
    assert partial_base("web", None, _DEFAULTS) == RICH
    # An unreadable override must not block the owner from saving a new one.
    assert partial_base("web", {"results": "nope"}, _DEFAULTS) == RICH


def test_resolve_prefers_override_then_channel_then_coarse() -> None:
    defaults = {"web": RICH}
    assert resolve("web", COARSE.to_dict(), defaults) == COARSE
    assert resolve("web", None, defaults) == RICH
    assert resolve("cli", None, defaults) == COARSE


def test_coerce_defaults_when_absent() -> None:
    got = coerce.stream_channel_defaults(None)
    assert got == {"imessage": RICH, "web": RICH}


def test_coerce_parses_a_yaml_shaped_map() -> None:
    got = coerce.stream_channel_defaults(
        {"cli": {"deltas": True, "tools": True, "results": "inline"}}
    )
    assert got == {"cli": StreamPolicy(deltas=True, tools=True, results="inline")}


def test_coerce_rejects_a_bad_results_mode_naming_the_channel() -> None:
    with pytest.raises(ConfigError, match="stream.channel_defaults.cli"):
        coerce.stream_channel_defaults({"cli": {"results": "nope"}})


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("on", True),
        ("true", True),
        ("yes", True),
        ("ON", True),
        ("Yes", True),
        ("off", False),
        ("false", False),
        ("no", False),
        ("NO", False),
    ],
)
def test_a_quoted_switch_word_is_read_as_on_or_off(word: str, expected: bool) -> None:
    assert StreamPolicy.from_dict({"deltas": word}).deltas is expected


def test_a_numeric_switch_keeps_reading_as_a_bool() -> None:
    assert StreamPolicy.from_dict({"deltas": 0}).deltas is False
    assert StreamPolicy.from_dict({"deltas": 1}).deltas is True


def test_a_switch_that_is_neither_on_nor_off_is_refused() -> None:
    with pytest.raises(ValueError, match="deltas must be on or off, got 'maybe'"):
        StreamPolicy.from_dict({"deltas": "maybe"})


def test_a_bare_off_results_mode_is_off() -> None:
    assert StreamPolicy.from_dict({"results": False}).results == "off"


async def test_persisted_override_survives_a_fresh_store(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """AC3: a fresh MessageStore on the same engine still reads the override."""
    await store.ensure_session("cli:t", "cli")
    await store.set_stream_policy("cli:t", RICH.to_dict())
    fresh = MessageStore(make_session_factory(engine))
    stored = await fresh.stream_policy("cli:t")
    assert stored is not None
    assert StreamPolicy.from_dict(stored) == RICH
    await fresh.ensure_session("cli:t", "cli", stream_policy=COARSE.to_dict())
    assert await store.stream_policy("cli:t") == stored  # seeds new threads only

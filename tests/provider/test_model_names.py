"""Model-name validation: a typo must not wedge a thread onto a dead model."""

import pytest

from chief.config import AliasSpec
from chief.provider.model_names import (
    ModelNames,
    UnknownModelError,
    validate_model_name,
)

ALIASES = frozenset({"opus", "sonnet"})


def check(model: str) -> str:
    return validate_model_name(model, aliases=ALIASES, default_model="qwen/q3")


def test_configured_alias_passes() -> None:
    assert check("opus") == "opus"


def test_default_model_passes() -> None:
    assert check("qwen/q3") == "qwen/q3"


def test_qualified_backend_id_passes() -> None:
    assert check("anthropic/claude-sonnet-5") == "anthropic/claude-sonnet-5"


def test_surrounding_whitespace_is_stripped() -> None:
    assert check("  opus  ") == "opus"


def test_bare_unknown_name_is_rejected() -> None:
    # The live bug: "/model sonnet" with no sonnet alias reached OpenRouter as
    # a model id and 400'd every subsequent turn in the thread.
    with pytest.raises(UnknownModelError) as excinfo:
        validate_model_name(
            "sonnet", aliases=frozenset({"opus"}), default_model="qwen/q3"
        )
    message = str(excinfo.value)
    assert "sonnet" in message
    assert "opus" in message, "the error must list the names that do work"


def test_empty_name_is_rejected() -> None:
    with pytest.raises(UnknownModelError):
        check("   ")


@pytest.mark.parametrize(
    "name", ["/model-global", "anthropic/", "/", "anthropic/claude x", "a b/c"]
)
def test_a_slash_alone_does_not_make_a_backend_id(name: str) -> None:
    # The live bug: "/model /model-global" set a thread's model to a command.
    with pytest.raises(UnknownModelError):
        check(name)


def test_a_nested_backend_id_passes() -> None:
    assert check("openrouter/qwen/q3") == "openrouter/qwen/q3"


def test_only_a_name_that_was_an_alias_and_no_longer_is_goes_missing() -> None:
    known: set[str] = set()
    names = ModelNames(known)
    live = names.aliases
    names.update(
        {
            "fast": AliasSpec("proxy", "m"),
            "vendor/own": AliasSpec("default", "vendor/own", effort="off"),
        }
    )
    assert known == {"fast"}  # an entry that only holds settings renames nothing
    assert live == {"fast", "vendor/own"} and not names.missing("fast")
    names.update({})
    assert names.aliases is live and live == set()
    assert names.missing("fast")
    assert not names.missing("vendor/own") and not names.missing("vendor/never")
    assert not names.missing("bare-never-an-alias")


def test_jev_never_goes_missing_and_an_explicit_choice_counts_in_its_chat() -> None:
    chosen: set[str] = set()
    names = ModelNames(chosen=chosen)
    spec = AliasSpec("proxy", "m")
    names.update({"jev": spec, "vendor/x": spec})
    names.choose("vendor/x", "web:a")  # still an alias: nothing to record
    names.choose("vendor/never", "web:a")
    assert chosen == set()
    names.update({})
    assert not names.missing("jev", "web:a")
    assert names.missing("vendor/x", "web:a")
    names.choose("vendor/x", "web:a")
    assert not names.missing("vendor/x", "web:a")
    assert names.missing("vendor/x", "web:b") and names.missing("vendor/x")
    # An alias again, then gone again: every chat falls back again.
    names.update({"vendor/x": spec})
    names.update({})
    assert names.missing("vendor/x", "web:a") and chosen == set()


def test_a_configured_name_is_lost_only_when_no_backend_takes_it_as_it_is() -> None:
    names = ModelNames()
    spec = AliasSpec("proxy", "m")
    names.update({"vendor/x": spec, "fast": spec})
    names.update({})
    assert names.lost("fast")
    assert not names.lost("vendor/x") and not names.lost("jev")

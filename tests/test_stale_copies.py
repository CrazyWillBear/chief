"""The owner is told once about an edited classifier the release did not update."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from chief.config import Config
from chief.daemon import App
from chief.persistence.store import MessageStore
from chief.stale_copies import report_stale_copies
from tests.fakes import CapturingAdapter

NOTICE = (
    "`classifiers/tool-approval.md` differs from the shipped copy, so this release "
    "did not update it. Compare it with the shipped copy in the package and merge "
    "by hand."
)


class _Dispatcher:
    def __init__(self, adapter: CapturingAdapter) -> None:
        self._adapter = adapter

    def adapter(self, channel: str) -> CapturingAdapter:
        assert channel == self._adapter.name
        return self._adapter


class _BrokenStore:
    async def append(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        raise OSError("disk full")


def _app(store: Any, web: CapturingAdapter) -> App:
    return cast(
        App,
        SimpleNamespace(config=Config(), store=store, dispatcher=_Dispatcher(web)),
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
    assert [m["content"] for m in await store.load("web:main")] == [NOTICE]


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
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")
    kept = _kept(tmp_path, "shipped v1\n")

    await report_stale_copies(_app(_BrokenStore(), web), tmp_path, kept)
    assert web.sent == []

    await report_stale_copies(_app(store, web), tmp_path, kept)
    assert len(web.sent) == 1


async def test_a_notice_waits_while_the_primary_thread_has_an_unanswered_call(
    tmp_path: Path, store: MessageStore
) -> None:
    # A call a crash cut off: a notice between it and its result would break
    # every later turn in the thread.
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "x", "arguments": "{}"},
    }
    await store.append(
        "web:main", [{"role": "assistant", "content": "", "tool_calls": [call]}]
    )
    web = CapturingAdapter("web")
    app = _app(store, web)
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

    history = await store.load("web:main")
    assert [m["role"] for m in history] == ["assistant", "tool", "assistant"]
    assert history[-1]["content"] == NOTICE
    assert web.sent == [("web:main", NOTICE)]


async def test_nothing_kept_touches_nothing(
    tmp_path: Path, store: MessageStore
) -> None:
    web = CapturingAdapter("web")

    await report_stale_copies(_app(store, web), tmp_path, [])

    assert web.sent == []
    assert not (tmp_path / "stale-copies.json").exists()

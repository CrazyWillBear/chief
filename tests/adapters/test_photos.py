"""Owner-only photos: stashed from chat.db, carried by path, sent as images."""

import asyncio
import base64
import json
import shutil
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.adapters.imessage import IMessageAdapter
from chief.adapters.imessage_attachments import NOT_SHOWN, PHOTO, ImageStash
from chief.agent.compaction import estimate_tokens
from chief.agent.model_call import stream_once
from chief.agent.restart_gate import TurnTicket
from chief.agent.session import Session
from chief.agent.timestamps import tool_message, user_message
from chief.bus import EventBus
from chief.monitors.imessage_history import HistoryStore, IMessageHistory
from chief.persistence.store import MessageStore
from chief.provider.anthropic_wire import to_anthropic_request
from chief.provider.base import (
    DEFAULT_SAMPLING,
    Completion,
    ProviderError,
    Sampling,
    StreamCut,
    for_model,
)
from chief.provider.images import (
    IMAGE_TOKENS,
    IMAGES_KEY,
    MAX_LOADED,
    MISSING,
    OLD_STUB,
    STUB,
    SYNTHETIC_KEY,
    loadable,
)
from chief.restart.inflight import InflightLog
from chief.tools import ToolRegistry
from tests.adapters.test_imessage import FakeStore, Harness
from tests.fakes import FakeProvider, text_turn
from tests.monitors.test_monitor_history import (
    GC,
    HENRY,
    OWNER,
    FakeHistory,
    gc_service,
    watch,
)

MARK = "￼"
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


async def _tell_nobody(text: str) -> bool:
    raise AssertionError(text)


class PhotoStore(FakeStore):
    """FakeStore plus the attachment tables a photo row joins to."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        with sqlite3.connect(path) as conn:
            conn.executescript(
                "CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY, filename TEXT,"
                " mime_type TEXT, transfer_name TEXT, total_bytes INTEGER);"
                "CREATE TABLE message_attachment_join (message_id INTEGER,"
                " attachment_id INTEGER);"
            )

    def add_photo(self, sender: str, caption: str, image: Path, **kw: Any) -> int:
        self.add_message(sender, f"{MARK}{caption}", **kw)
        with sqlite3.connect(self.path) as conn:
            rowid = int(conn.execute("SELECT MAX(ROWID) FROM message").fetchone()[0])
            att = conn.execute(
                "INSERT INTO attachment (filename, mime_type) VALUES (?, ?)",
                (str(image), "image/heic"),
            ).lastrowid
            conn.execute(
                "INSERT INTO message_attachment_join VALUES (?, ?)", (rowid, att)
            )
        return rowid


class CopyConvert:
    """Stands in for sips: copies the source, counting conversions."""

    def __init__(self) -> None:
        self.calls: list[Path] = []

    def __call__(self, src: Path, dst: Path) -> bool:
        self.calls.append(src)
        shutil.copy(src, dst)
        return True


def picture(tmp_path: Path) -> Path:
    path = tmp_path / "IMG_1.HEIC"
    path.write_bytes(JPEG)
    return path


# --- stashing --------------------------------------------------------------


def test_labels_open_nothing_and_only_the_owners_photo_is_stashed(
    tmp_path: Path,
) -> None:
    store, convert = PhotoStore(tmp_path / "chat.db"), CopyConvert()
    stash = ImageStash(tmp_path / "stash", convert, wait=0, scratch=tmp_path)
    mine = store.add_photo(OWNER, "look", picture(tmp_path))
    theirs = store.add_photo(HENRY, "look", picture(tmp_path))
    labelled = stash.label(store.path, mine, f"{MARK}look", owner=True)
    assert labelled.text == f"{PHOTO} look" and labelled.owner_photos
    other = stash.label(store.path, theirs, f"{MARK}look", owner=False)
    assert other.text == f"{NOT_SHOWN} look" and not other.owner_photos
    assert convert.calls == [], "labelling converts nothing"
    paths = stash.stash(store.path, mine)
    assert len(paths) == 1 and Path(paths[0]).read_bytes() == JPEG


def test_a_stashed_photo_is_converted_once(tmp_path: Path) -> None:
    store, convert = PhotoStore(tmp_path / "chat.db"), CopyConvert()
    stash = ImageStash(tmp_path / "stash", convert, wait=0, scratch=tmp_path)
    rowid = store.add_photo(OWNER, "", picture(tmp_path))
    assert stash.stash(store.path, rowid) == stash.stash(store.path, rowid)
    assert len(convert.calls) == 1


def test_tilde_paths_resolve_against_the_stores_home(tmp_path: Path) -> None:
    home = tmp_path / "chiefhome"
    (home / "Library/Messages").mkdir(parents=True)
    (home / "pics").mkdir()
    (home / "pics/a.jpg").write_bytes(JPEG)
    store, convert = PhotoStore(home / "Library/Messages/chat.db"), CopyConvert()
    rowid = store.add_photo(OWNER, "", Path("~/pics/a.jpg"))
    ImageStash(tmp_path / "stash", convert, wait=0, scratch=tmp_path).stash(
        store.path, rowid
    )
    assert convert.calls == [home / "pics/a.jpg"]


def test_a_failed_conversion_carries_nothing(tmp_path: Path) -> None:
    store = PhotoStore(tmp_path / "chat.db")
    rowid = store.add_photo(OWNER, "hi", picture(tmp_path))
    stash = ImageStash(tmp_path / "s", lambda s, d: False, wait=0, scratch=tmp_path)
    assert stash.stash(store.path, rowid) == ()


def test_text_without_an_attachment_passes_through(tmp_path: Path) -> None:
    stash = ImageStash(tmp_path / "s", CopyConvert(), scratch=tmp_path)
    assert stash.label(tmp_path / "none.db", 1, "plain", True).text == "plain"


# --- the poller ------------------------------------------------------------


async def test_owner_photo_reaches_the_turn_and_a_strangers_does_not(
    tmp_path: Path,
) -> None:
    store = PhotoStore(tmp_path / "chat.db")
    store.add_photo(OWNER, "what is this", picture(tmp_path), chat=OWNER)
    store.add_photo(HENRY, "", picture(tmp_path))
    delivered: list[Message] = []

    async def on_message(message: Message, ticket: TurnTicket) -> None:
        delivered.append(message)

    async def run_jxa(script: str, argv: tuple[str, ...]) -> str:
        return "sent"

    adapter = IMessageAdapter(
        on_message,
        db_path=store.path,
        cursor_path=tmp_path / "cursor",
        owner_handles=(OWNER,),
        state=tmp_path / "state",
        tell_owner=_tell_nobody,
        run_jxa=run_jxa,
        stash=ImageStash(tmp_path / "stash", CopyConvert(), wait=0, scratch=tmp_path),
    )
    await adapter.poll_once()
    await adapter.drain()
    # Threads run in parallel: the photo stash holds up only its own thread.
    owner, stranger = sorted(delivered, key=lambda m: m.sender != "owner")
    assert owner.sender == "owner" and owner.text == f"{PHOTO} what is this"
    assert len(owner.attachments) == 1
    assert stranger.text == NOT_SHOWN and stranger.attachments == ()


# --- the transcript --------------------------------------------------------


def test_only_the_model_call_loads_images(tmp_path: Path) -> None:
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    stored = [user_message("look", images=(str(path), str(tmp_path / "gone.jpg")))]
    assert stored[0][IMAGES_KEY] == [str(path), str(tmp_path / "gone.jpg")]
    sent = for_model(stored, images=True)[0]["content"]
    assert sent[0]["type"] == "text" and sent[0]["text"].endswith("look")
    assert sent[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert sent[2] == {"type": "text", "text": MISSING}
    stub = for_model(stored)[0]["content"]
    assert isinstance(stub, str) and stub.endswith(f"look {STUB} {STUB}")


def test_a_photo_costs_a_flat_estimate_not_its_base64(tmp_path: Path) -> None:
    path = tmp_path / "big.jpg"
    path.write_bytes(b"\xff" * 2_000_000)
    plain = [user_message("look")]
    with_photo = [user_message("look", images=(str(path),))]
    extra = estimate_tokens(with_photo) - estimate_tokens(plain)
    assert IMAGE_TOKENS <= extra < IMAGE_TOKENS + 10


def test_anthropic_wire_sends_image_blocks(tmp_path: Path) -> None:
    path = tmp_path / "a.png"
    path.write_bytes(b"\x89PNG")
    messages = for_model([user_message("see", images=(str(path),))], images=True)
    body = to_anthropic_request("m", messages, [], max_tokens=10)
    blocks = body["messages"][0]["content"]
    assert blocks[0]["type"] == "text"
    assert blocks[1]["type"] == "image"
    assert blocks[1]["source"]["media_type"] == "image/png"


async def test_session_persists_paths_and_sends_the_image(
    store: MessageStore, tmp_path: Path
) -> None:
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    await store.ensure_session("t", "imessage")
    provider = FakeProvider([text_turn("a cat")])
    session = Session(
        thread_key="t",
        provider=provider,
        tools=ToolRegistry(),
        store=store,
        model="m",
        system_prompt="s",
        history=[],
        turn_semaphore=asyncio.Semaphore(1),
    )
    await session.run_turn(
        "what is it", lambda _: asyncio.sleep(0), images=(str(path),), sender="owner"
    )
    persisted = await store.load("t")
    assert persisted[0][IMAGES_KEY] == [str(path)]
    assert "base64" not in json.dumps(persisted), "the row keeps the path only"
    sent = provider.calls[0][-1]["content"]
    assert any(part.get("type") == "image_url" for part in sent)


# --- wakes -----------------------------------------------------------------


async def test_wake_attaches_the_owners_photos_only(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    bus, history = EventBus(), FakeHistory()
    service, wake = gc_service(engine, bus, history, tmp_path)
    await watch(service)
    history.say(OWNER, f"{PHOTO} chief rate my fit")
    history.lines[-1] = replace(history.lines[-1], owner_photos=True)
    await bus.publish(history.say(HENRY, f"{NOT_SHOWN} chief look"))
    sent = wake.messages[0]
    assert sent.attachments == ("/stash/1.jpg",)
    assert 'Will (owner): "[photo] chief rate my fit"' in sent.text
    assert '"[photo, not shown] chief look"' in sent.text


def test_history_stashes_owner_photos_in_a_shared_chat(tmp_path: Path) -> None:
    store = PhotoStore(tmp_path / "chat.db")
    store.add_photo(OWNER, "fit check", picture(tmp_path), group=True, chat=GC)
    store.add_photo(HENRY, "", picture(tmp_path), group=True, chat=GC)
    convert = CopyConvert()
    history = IMessageHistory(
        [HistoryStore(store.path, "chief")],
        (OWNER,),
        stash=ImageStash(tmp_path / "stash", convert, wait=0, scratch=tmp_path),
    )
    source, (owner, henry) = history.recent(GC, 10)
    assert owner.text == f"{PHOTO} fit check" and owner.owner_photos
    assert henry.text == NOT_SHOWN and not henry.owner_photos
    assert convert.calls == [], "reading history stashes nothing"
    assert len(history.photos(source, owner)) == 1
    assert history.photos(source, henry) == ()


def test_a_photo_loads_on_its_arrival_turn_then_becomes_a_stub(
    tmp_path: Path,
) -> None:
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    messages = [user_message("look", images=(str(path),))]
    arrival = for_model(messages, images=True)
    assert isinstance(arrival[0]["content"], list)
    messages.append({"role": "assistant", "content": "nice"})
    assert isinstance(for_model(messages, images=True)[0]["content"], list)
    messages.append(user_message("and now?"))
    later = for_model(messages, images=True)
    assert later[0]["content"].endswith(f"look {OLD_STUB}")
    assert all(isinstance(m["content"], str) for m in later)


def test_only_the_newest_photos_of_one_turn_load(tmp_path: Path) -> None:
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    old = user_message("old", images=(str(path),))
    album = user_message(
        "album", images=tuple(str(path) for _ in range(MAX_LOADED + 2))
    )
    sent = for_model([old, album], images=True)
    assert sent[0]["content"].endswith(f"old {OLD_STUB}")
    parts = sent[1]["content"]
    assert sum(1 for p in parts if p["type"] == "image_url") == MAX_LOADED


def test_a_replay_keeps_its_photos(tmp_path: Path) -> None:
    log = InflightLog(tmp_path)
    log.track("t", "imessage", "owner", "[photo]", attachments=("/s/a.jpg",))
    (turn,) = InflightLog(tmp_path).take_interrupted()
    assert turn.attachments == ("/s/a.jpg",)


async def test_a_handle_spelled_like_a_role_is_never_that_role(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    roles = ("owner", "system", "peer", "lead")
    for sender in roles:
        harness.store.add_message(sender, "hi", group=True)
        harness.store.add_message(sender, "hi")
    adapter = harness.adapter()
    await adapter.poll_once()
    await adapter.drain()
    for is_group in (True, False):
        senders = [m.sender for m in harness.delivered if m.is_group is is_group]
        assert sorted(senders) == sorted(f"handle:{role}" for role in roles)


def test_one_message_with_many_photos_loads_its_newest(tmp_path: Path) -> None:
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    message = user_message("album", images=tuple(str(path) for _ in range(10)))
    parts = for_model([message], images=True)[0]["content"]
    assert sum(1 for part in parts if part["type"] == "image_url") == MAX_LOADED
    assert parts[0]["text"].endswith(f"album {STUB} {STUB}")


def test_a_failed_photo_is_never_waited_on_twice(tmp_path: Path) -> None:
    store = PhotoStore(tmp_path / "chat.db")
    rowid = store.add_photo(OWNER, "", tmp_path / "offloaded.heic")
    convert = CopyConvert()
    stash = ImageStash(tmp_path / "s", convert, wait=0, scratch=tmp_path)
    assert stash.stash(store.path, rowid) == ()
    assert stash.stash(store.path, rowid) == ()
    assert convert.calls == [], "a missing file is never handed to sips"


class RefusesImages:
    """A text-only backend: any image part fails the request up front."""

    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[Any],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[Any]:
        self.calls.append(messages)
        if any(isinstance(m.get("content"), list) for m in messages):
            raise ProviderError("model does not support images")
        yield Completion(text="described in words")


async def test_a_text_only_model_gets_the_photos_as_stubs(tmp_path: Path) -> None:
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    provider = RefusesImages()

    async def nothing(text: str) -> None:
        return None

    done = await stream_once(
        provider,
        "m",
        [user_message("look", images=(str(path),))],
        ToolRegistry(),
        nothing,
        None,
    )
    assert done.text == "described in words" and len(provider.calls) == 2
    assert STUB in provider.calls[1][0]["content"]


class CutsWithImages:
    """Cuts the stream before any text whenever the request carries images."""

    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[Any],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[Any]:
        self.calls.append(messages)
        if any(isinstance(m.get("content"), list) for m in messages):
            raise StreamCut("the model's reply was cut off before it finished")
        yield Completion(text="described in words")


async def test_a_cut_stream_is_never_resent_without_the_photos(
    tmp_path: Path,
) -> None:
    # A cut reply may already have been billed; re-asking would pay twice.
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    provider = CutsWithImages()

    async def nothing(text: str) -> None:
        return None

    with pytest.raises(StreamCut):
        await stream_once(
            provider,
            "m",
            [user_message("look", images=(str(path),))],
            ToolRegistry(),
            nothing,
            None,
        )
    assert len(provider.calls) == 1


async def test_a_photo_turn_is_never_injected_and_keeps_its_photo(
    tmp_path: Path,
) -> None:
    store = PhotoStore(tmp_path / "chat.db")
    store.add_photo(OWNER, "mid-turn pic", picture(tmp_path), chat=OWNER)
    store.add_message(OWNER, "mid-turn text", chat=OWNER)
    delivered: list[Message] = []
    injected: list[Message] = []

    async def on_message(message: Message, ticket: TurnTicket) -> None:
        delivered.append(message)

    async def run_jxa(script: str, argv: tuple[str, ...]) -> str:
        return "sent"

    async def inject(message: Message, requeue: object) -> bool:
        injected.append(message)
        return True

    adapter = IMessageAdapter(
        on_message,
        db_path=store.path,
        cursor_path=tmp_path / "cursor",
        owner_handles=(OWNER,),
        state=tmp_path / "state",
        tell_owner=_tell_nobody,
        run_jxa=run_jxa,
        inject=inject,
        stash=ImageStash(tmp_path / "stash", CopyConvert(), wait=0, scratch=tmp_path),
    )
    await adapter.poll_once()
    await adapter.drain()
    assert [m.text for m in injected] == ["mid-turn text"]
    (photo,) = delivered
    assert len(photo.attachments) == 1


async def test_two_caption_less_photos_are_two_messages(tmp_path: Path) -> None:
    store = PhotoStore(tmp_path / "chat.db")
    other = tmp_path / "IMG_2.HEIC"
    other.write_bytes(JPEG + b"2")
    store.add_photo(OWNER, "", picture(tmp_path), chat=OWNER, date=100)
    store.add_photo(OWNER, "", other, chat=OWNER, date=100)
    delivered: list[Message] = []

    async def on_message(message: Message, ticket: TurnTicket) -> None:
        delivered.append(message)

    async def run_jxa(script: str, argv: tuple[str, ...]) -> str:
        return "sent"

    adapter = IMessageAdapter(
        on_message,
        db_path=store.path,
        cursor_path=tmp_path / "cursor",
        owner_handles=(OWNER,),
        state=tmp_path / "state",
        tell_owner=_tell_nobody,
        run_jxa=run_jxa,
        stash=ImageStash(tmp_path / "stash", CopyConvert(), wait=0, scratch=tmp_path),
    )
    await adapter.poll_once()
    await adapter.drain()
    assert len(delivered) == 2


# --- arrival turn ----------------------------------------------------------


def _photo_thread(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    return [user_message("look", images=(str(path),), sender="owner")]


def _loaded(messages: list[dict[str, Any]]) -> bool:
    return isinstance(for_model(messages, images=True)[0]["content"], list)


def test_a_mid_turn_injection_keeps_the_photo_loaded(tmp_path: Path) -> None:
    messages = _photo_thread(tmp_path)
    messages.append({"role": "assistant", "content": "checking"})
    for sender in ("owner", "system", "agent"):
        messages.append(user_message("more", sender=sender, injected=True))
        assert _loaded(messages), sender
    sent = for_model(messages, images=True)
    assert all(isinstance(m["content"], str) for m in sent[1:])


def test_the_next_real_message_stubs_the_photo(tmp_path: Path) -> None:
    messages = _photo_thread(tmp_path)
    messages.append(user_message("more", sender="owner", injected=True))
    messages.append({"role": "assistant", "content": "done"})
    messages.append(user_message("next", sender="owner"))
    assert not _loaded(messages)
    assert for_model(messages, images=True)[0]["content"].endswith(OLD_STUB)
    wake = _photo_thread(tmp_path) + [user_message("tick", sender="system")]
    assert not _loaded(wake), "a scheduled wake starts a new turn"


def test_a_synthetic_pair_starts_a_turn_and_stubs_the_photo(tmp_path: Path) -> None:
    messages = _photo_thread(tmp_path)
    messages.append({"role": "assistant", "content": "done"})
    asked = {"role": "assistant", "content": None, SYNTHETIC_KEY: "approval #1"}
    messages += [asked, {"role": "tool", "tool_call_id": "c", "content": "ok"}]
    assert not _loaded(messages)
    assert loadable(messages) == {}


def test_for_model_hides_the_synthetic_label() -> None:
    marked = {"role": "assistant", "content": None, SYNTHETIC_KEY: "approval #1"}
    assert SYNTHETIC_KEY not in json.dumps(for_model([marked]))


def test_an_injected_message_is_marked_by_the_inbox() -> None:
    marked = user_message("x", sender="agent", injected=True)
    assert marked["injected"] is True and "injected" not in user_message("x")
    assert "injected" not in json.dumps(for_model([marked]))


def test_default_for_model_stubs_plainly_even_after_a_turn(tmp_path: Path) -> None:
    messages = _photo_thread(tmp_path) + [user_message("next")]
    content = for_model(messages)[0]["content"]
    assert content.endswith(f"look {STUB}") and OLD_STUB not in content


def test_old_photos_cost_no_estimate(tmp_path: Path) -> None:
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    old = [user_message("look", images=(str(path),) * 3), user_message("next")]
    plain = [user_message("look"), user_message("next")]
    assert estimate_tokens(old) - estimate_tokens(plain) < 50
    fresh = [user_message("next"), user_message("look", images=(str(path),) * 3)]
    extra = estimate_tokens(fresh) - estimate_tokens(plain)
    assert 3 * IMAGE_TOKENS <= extra < 3 * IMAGE_TOKENS + 50
    wide = [user_message("look", images=(str(path),) * (MAX_LOADED + 5))]
    cap = estimate_tokens(wide) - estimate_tokens([user_message("look")])
    assert MAX_LOADED * IMAGE_TOKENS <= cap < (MAX_LOADED + 1) * IMAGE_TOKENS


def test_the_cap_keeps_the_newest_photos_of_a_message(tmp_path: Path) -> None:
    paths = []
    for n in range(MAX_LOADED + 2):
        p = tmp_path / f"{n}.jpg"
        p.write_bytes(JPEG + bytes([n]))
        paths.append(str(p))
    parts = for_model([user_message("album", images=tuple(paths))], images=True)[0][
        "content"
    ]
    urls = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
    expect = [
        "data:image/jpeg;base64," + base64.b64encode(JPEG + bytes([n])).decode()
        for n in range(2, MAX_LOADED + 2)
    ]
    assert urls == expect, "the two oldest are the stubs"


def test_a_tool_round_keeps_the_photo_loaded(tmp_path: Path) -> None:
    messages = _photo_thread(tmp_path)
    messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "echo", "arguments": "{}"},
                }
            ],
        }
    )
    messages.append(tool_message("c1", "ok"))
    assert _loaded(messages)
    assert for_model(messages, images=True)[2]["role"] == "tool"


def _stash_in_data(tmp_path: Path) -> tuple[ImageStash, Path, int]:
    store = PhotoStore(tmp_path / "chat.db")
    rowid = store.add_photo(OWNER, "", picture(tmp_path))
    folder = tmp_path / "data" / "attachments" / "imessage"
    stash = ImageStash(folder, CopyConvert(), wait=0, scratch=tmp_path)
    return stash, store.path, rowid


def test_a_photo_is_not_written_through_a_linked_folder(tmp_path: Path) -> None:
    stash, db, rowid = _stash_in_data(tmp_path)
    away = tmp_path / "away"
    away.mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "attachments").symlink_to(away)

    assert stash.stash(db, rowid) == ()
    assert list(away.iterdir()) == []


@pytest.mark.parametrize("planted", ["a link", "a file"])
def test_what_is_at_a_photos_name_is_replaced_not_used(
    tmp_path: Path, planted: str
) -> None:
    stash, db, rowid = _stash_in_data(tmp_path)
    (path,) = stash.stash(db, rowid)
    other = tmp_path / "other"
    other.write_bytes(b"other")
    Path(path).unlink()
    if planted == "a link":
        Path(path).symlink_to(other)
    else:
        Path(path).write_bytes(b"planted")

    # A later run of chief, which made nothing at that name yet.
    again = ImageStash(Path(path).parent, CopyConvert(), wait=0, scratch=tmp_path)

    assert again.stash(db, rowid) == (path,)
    assert not Path(path).is_symlink() and Path(path).read_bytes() == JPEG
    assert other.read_bytes() == b"other"


@pytest.mark.parametrize("linked", ["photo", "folder"])
def test_a_photo_is_not_read_through_a_link(tmp_path: Path, linked: str) -> None:
    away = tmp_path / "away"
    away.mkdir()
    (away / "a.jpg").write_bytes(JPEG)
    folder = tmp_path / "data" / "attachments" / "imessage"
    if linked == "folder":
        folder.parent.mkdir(parents=True)
        folder.symlink_to(away)
    else:
        folder.mkdir(parents=True)
        (folder / "a.jpg").symlink_to(away / "a.jpg")
    message = user_message("look", images=(str(folder / "a.jpg"),))

    (_, photo) = for_model([message], images=True)[0]["content"]

    assert photo == {"type": "text", "text": MISSING}

"""Run the web UI on scripted data, to look at it without a daemon or a model.

``uv run python -m tests.web.preview`` serves http://127.0.0.1:8131 with a few
seeded chats and a pretend chief (the password is the test app's, in
``test_web.build_app``). Words that change the pretend reply: "approve" raises a
card, "error" fails halfway, "slow" works for longer, "drop" loses the reply's
frames, as a bad connection would.
"""

import asyncio
import json
import tempfile
from itertools import count
from pathlib import Path
from typing import Any

import uvicorn

from chief.adapters.base import Message, Requeue
from chief.approvals import Card
from chief.card_frame import card_frame
from chief.contacts import Roster
from chief.gate_text import card_question
from chief.persistence.db import init_schema, make_engine
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall
from chief.web.chat_names import ChatNames
from tests.adapters.test_imessage import FakeStore
from tests.web.test_web import build_app

PORT = 8131
CALL_IDS = count(1)

REPLY = """Done. The nightly backup had stopped because the disk was nearly full, \
so I cleared old snapshots and ran it again.

| Disk | Before | Now |
|---|---|---|
| System | 91% | 64% |
| Backups | 97% | 58% |

**What I changed**

- Kept the last 14 snapshots instead of all of them
- Moved the run to `02:30`, after the photo sync finishes

I'll check tomorrow morning and only message you if it fails again."""


def step(name: str, args: dict[str, Any], result: str) -> list[dict[str, Any]]:
    """The two stored messages of one finished tool call."""
    call_id = f"call-{next(CALL_IDS)}"
    function = {"name": name, "arguments": json.dumps(args)}
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": call_id, "type": "function", "function": function}],
        },
        {"role": "tool", "tool_call_id": call_id, "content": result},
    ]


def steps() -> list[list[dict[str, Any]]]:
    """The tool calls behind ``REPLY``, with fresh ids."""
    return [
        step("load_skill", {"name": "backups"}, "# Backups\nSnapshots live in /srv."),
        step(
            "shell",
            {"command": "df -h / /srv/backups"},
            "Filesystem  Size  Used Avail Use%\n/dev/sda2   460G  419G   41G  91%\n"
            "/dev/sdb1   1.8T  1.7T   54G  97%",
        ),
        step("read_file", {"path": "backup.yaml"}, "keep: all\nat: '01:00'\n"),
        step(
            "edit_file",
            {"path": "backup.yaml", "old": "keep: all", "new": "keep: 14"},
            "edited backup.yaml",
        ),
        step("shell", {"command": "./backup.sh --now"}, "ok: 1 snapshot, 212 files"),
    ]


async def seed(store: MessageStore) -> None:
    """Store the chats the sidebar opens with."""
    said = [message for pair in steps() for message in pair]
    said[0]["reasoning"] = "The last run failed, so look at free space first."
    chats: dict[tuple[str, str], list[dict[str, Any]]] = {
        ("+15555550123", "imessage"): [
            {"role": "user", "content": "are we still on for 7?"},
            {"role": "assistant", "content": "Yes, 7 works. See you there."},
        ],
        ("0123456789abcdef0123456789abcdef", "imessage"): [
            {"role": "user", "content": "who is bringing the projector"}
        ],
        ("fedcba9876543210fedcba9876543210", "imessage"): [
            {"role": "user", "content": "I booked the cabin for the 14th"}
        ],
        ("+15555550199", "imessage"): [{"role": "user", "content": "running late"}],
        ("web:Lisbon trip", "web"): [
            {"role": "user", "content": "find me flights under $700"},
            *step("mcp_travel_search_flights", {"to": "LIS"}, "3 flights"),
            {"role": "assistant", "content": "Three fit. The best is **$612**."},
        ],
        ("web:main", "web"): [
            {"role": "user", "content": "why didn't the backup run last night?"},
            *said,
            {"role": "assistant", "content": REPLY},
        ],
    }
    for (thread, channel), messages in chats.items():
        await store.ensure_session(thread, channel)
        await store.append(thread, messages)


async def main() -> None:
    """Seed a throwaway database and serve the UI until interrupted."""
    with tempfile.TemporaryDirectory() as folder:
        engine = make_engine(Path(folder) / "preview.db")
        await init_schema(engine)
        imessage = FakeStore(Path(folder) / "chat.db")
        imessage.add_group(
            "fedcba9876543210fedcba9876543210",
            "Ski weekend",
            ["+15555550123", "+15555550124"],
        )
        imessage.add_group(
            "0123456789abcdef0123456789abcdef",
            None,
            ["+15555550124", "+15555550125", "+15555550126", "+15555550127"],
        )
        contacts = Path(folder) / "contacts.yaml"
        contacts.write_text(
            '"+15555550123": Dana\n"+15555550124": Ben\n"+15555550125": Ana\n',
            encoding="utf-8",
        )

        queued: list[Message] = []
        moved: list[Message] = []  # sent now, not yet taken by the reply

        async def handle(message: Message) -> None:
            session = await manager.get_or_create(message.thread_key, message.channel)
            queued.append(message)
            async with session.lock:
                for waiting in (queued, moved):
                    if message in waiting:
                        waiting.remove(message)
                        await reply(message)

        def send_now(thread: str, text: str) -> bool:
            for message in queued:
                if (message.thread_key, message.text) == (thread, text):
                    queued.remove(message)
                    moved.append(message)
                    return True
            return False

        async def reply(message: Message) -> None:
            tk, text = message.thread_key, message.text
            lost = "drop" in text

            def emit(kind: str, **fields: object) -> None:
                if not lost:
                    hub.to_watchers(tk, {"type": kind, "thread": tk, **fields})

            if text.startswith("/"):
                emit("command", command=text, text="This is only a preview.")
                return
            emit("inbound", text=text)
            await store.append(tk, [{"role": "user", "content": text}])
            for word in "They want this looked into. Start with the logs.".split():
                emit("thinking", text=word + " ")
                await asyncio.sleep(0.05)
            for call, result in steps():
                function = call["tool_calls"][0]["function"]
                emit("tool", name=function["name"], call_id=call["tool_calls"][0]["id"])
                await store.append(tk, [call])
                await asyncio.sleep(4 if "slow" in text else 0.8)
                await store.append(tk, [result])
                for taken in [m for m in moved if m.thread_key == tk]:
                    moved.remove(taken)
                    emit("inbound", text=taken.text)
                    await store.append(tk, [{"role": "user", "content": taken.text}])
            if "approve" in text:
                await approve(tk)
            for word in REPLY.split(" "):
                emit("delta", text=word + " ")
                await asyncio.sleep(0.03)
                if "error" in text and word == "snapshots":
                    emit("final", text="error: the model provider hung up")
                    hub.tick(tk, message.channel)
                    return
            await store.append(tk, [{"role": "assistant", "content": REPLY}])
            emit("final", text=REPLY)
            hub.tick(tk, message.channel)

        async def approve(tk: str) -> None:
            call = ToolCall("c", "shell", {"command": "git push origin main"})

            async def show(card: Card) -> None:
                hub.to_watchers(tk, card_frame(card))

            card = await approvals.park(
                tk, lambda n: card_question(call, n, saves="shell(git *)"), show
            )
            await card.future
            resolved = {"type": "approval_resolved", "thread": tk, "id": card.id}
            hub.to_watchers(tk, resolved)

        async def inject(message: Message, requeue: Requeue) -> bool:
            return False

        names = ChatNames([imessage.path], Roster(contacts))
        app, parts = build_app(
            engine, handle=handle, inject=inject, send_now=send_now, chat_names=names
        )
        _, _, _, store, manager, hub, approvals = parts
        await seed(store)
        print(f"web UI preview: http://127.0.0.1:{PORT}")
        await uvicorn.Server(
            uvicorn.Config(app, port=PORT, log_level="warning")
        ).serve()


if __name__ == "__main__":
    asyncio.run(main())

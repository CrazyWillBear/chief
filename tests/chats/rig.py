"""A chat set-up on the real services, database and Messages reader."""

from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager
from chief.chats.setup import ChatPlan, ChatRequest, ChatSetup
from chief.contacts import Roster
from chief.imessage_chats import IMessageChats
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.squads.service import SquadService
from chief.tools import ToolRegistry
from tests.adapters.test_imessage import FakeStore
from tests.fakes import FakeProvider, disk_settings
from tests.monitors.test_monitors import Rig
from tests.squads.test_service import make_service

OWNER = "+15550000001"  # the handle ``make_service`` takes for the owner's
MAIN = "web:main"
MIA = "+15550001111"
FAMILY = "0123456789abcdef0123456789abcdef"


@dataclass
class ChatRig:
    """The set-up and everything it changes."""

    setup: ChatSetup
    manager: SessionManager
    squads: SquadService
    monitors: Rig
    contacts: Path
    messages: FakeStore
    keeps_cards: set[str] = field(default_factory=set)

    async def go(self, request: ChatRequest) -> ChatPlan:
        """Plan a request and carry it out, as on the owner's yes."""
        plan = await self.setup.plan(request)
        await self.setup.carry_out(request, plan)
        return plan

    async def watches(self) -> list[tuple[int, str]]:
        """Each monitor's number and the session it wakes."""
        rows = await self.monitors.service.list_monitors()
        return [(row.id, row.wake_thread) for row in rows]

    async def state(self) -> object:
        """Everything a set-up can change, to compare before and after."""
        sessions = sorted(row["thread"] for row in await self.manager.list_sessions())
        return (
            sessions,
            {thread: disk_settings(thread) for thread in sessions},
            [
                (r.id, r.wake_channel, r.wake_thread, r.predicate, r.description)
                for r in await self.monitors.service.list_monitors()
            ],
            [(s.name, s.leader, dict(s.members)) for s in await self.squads.all()],
            Roster(self.contacts).names_for([MIA]),
        )


async def make_rig(engine: AsyncEngine, tmp_path: Path) -> ChatRig:
    """Build one, with three web chats, a contact (Bo) and a group (Family)."""
    store = MessageStore(Rig(engine).store._factory)
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
        audience=partial(owner_audience, owner_handles=(OWNER,)),
    )
    for thread in (MAIN, "web:lead", "web:a"):
        await manager.create(thread, "web")
    messages = FakeStore(tmp_path / "chat.db")
    messages.add_group(FAMILY, "Family", [MIA, "+15550002222"])
    contacts = tmp_path / "contacts.yaml"
    contacts.write_text('# friends\n"+15550002222": Bo\n')
    monitors = Rig(engine)
    squads = make_service(engine, manager, [], [])
    keeps: set[str] = set()

    async def keeps_cards(thread: str) -> bool:
        return thread in keeps

    async def on_made(new_thread: str, maker: str) -> None:
        pass

    setup = ChatSetup(
        IMessageChats(
            messages.path, Roster(contacts), (OWNER,), (), reads_owners=False
        ),
        manager,
        manager.tool_sets,
        monitors.service,
        squads,
        frozenset(),
        on_made,
        2,
        keeps_cards,
    )
    return ChatRig(setup, manager, squads, monitors, contacts, messages, keeps)

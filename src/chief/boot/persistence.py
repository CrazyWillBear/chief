"""Boot phase for the database: the engine, its schema and the message store."""

from functools import partial

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.first_setup import FirstSetup
from chief.config import Config
from chief.home import code_dir
from chief.install.update_guard import note_upgrading, on_trial
from chief.owner import owner_thread
from chief.persistence.db import (
    SessionFactory,
    init_schema,
    make_engine,
    make_session_factory,
)
from chief.persistence.private_files import take_over
from chief.persistence.state_dir import enter_state_dir
from chief.persistence.store import MessageStore
from chief.restart.inflight import INFLIGHT_FILE


async def build_persistence(
    config: Config,
) -> tuple[AsyncEngine, SessionFactory, MessageStore]:
    """Build the durable layer: engine, schema, session factory, store.

    An older release's database, in-flight record and other files of chief's own
    are moved into the state dir first, so build this before anything that opens
    one of them. The owner's own
    threads from before guards existed are guarded. A new database leaves
    first-chat setup pending.

    Args:
        config: Supplies the database path and the owner's handles.

    Returns:
        The engine, session factory and message store.
    """
    database = enter_state_dir(config.db_path, (INFLIGHT_FILE,))
    if not database.exists():
        # Before it is made, so a boot cut short from here on still asks.
        FirstSetup(database.parent).begin()
    engine = make_engine(database)
    take_over(config.db_path)
    await init_schema(
        engine, on_trial=on_trial(), before_steps=partial(note_upgrading, code_dir())
    )
    factory = make_session_factory(engine)
    own = partial(owner_thread, owner_handles=config.imessage_owner_handles)
    store = MessageStore(factory, own)
    await store.start_owner_threads()
    await store.start_read_marks()
    return engine, factory, store

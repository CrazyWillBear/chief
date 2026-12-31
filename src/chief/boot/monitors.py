"""Boot phase for monitors: the roster, the thread history and the cursors.

Which channels have a record a wake can read (today only iMessage's ``chat.db``),
and where the per-monitor cursors live, are decided here.
"""

from chief.adapters.base import HandleMessage
from chief.adapters.imessage_attachments import ImageStash
from chief.bus import EventBus
from chief.classifiers import Classifier
from chief.config import Config
from chief.contacts import CONTACTS_NAME, Roster
from chief.monitors.history import HistorySource, SeenCursors
from chief.monitors.imessage_history import HistoryStore, IMessageHistory
from chief.monitors.service import MonitorService
from chief.persistence.db import SessionFactory
from chief.persistence.private_files import MONITOR_SEEN
from chief.persistence.state_dir import state_dir
from chief.screen import Screen

PHOTOS_DIR = "attachments/imessage"  # under the data dir


def photo_stash(config: Config) -> ImageStash:
    """Build the one stash where the owner's iMessage photos are kept.

    Adapter and wakes share it.

    Args:
        config: The loaded config; the stash lives under its data dir.

    Returns:
        The image stash.
    """
    return ImageStash(
        config.db_path.parent / PHOTOS_DIR, scratch=state_dir(config.db_path)
    )


def contacts_roster(config: Config) -> Roster:
    """The owner's contacts roster, beside the database in the data dir.

    Args:
        config: The loaded config.

    Returns:
        The roster; it is read again on every lookup, so an edit applies at once.
    """
    return Roster(config.db_path.parent / CONTACTS_NAME)


def build_monitors(
    config: Config,
    factory: SessionFactory,
    bus: EventBus,
    wake: HandleMessage,
    classifier: Classifier,
    screen: Screen | None,
) -> MonitorService:
    """Build the monitor service from config.

    Args:
        config: The loaded config.
        factory: Database session factory.
        bus: Event bus the service subscribes to.
        wake: Wakes a session for a fired monitor.
        classifier: Runs classifier monitors' judges.
        screen: The injection screen, or None for none.

    Returns:
        The wired monitor service.
    """
    return MonitorService(
        factory,
        bus,
        wake,
        classifier,
        screen,
        config.imessage_owner_handles,
        contacts_roster(config),
        histories(config),
        SeenCursors(state_dir(config.db_path) / MONITOR_SEEN),
    )


def histories(config: Config) -> dict[str, HistorySource]:
    """Build each channel's thread record.

    Args:
        config: The loaded config.

    Returns:
        History sources by channel name; empty when iMessage is off.
    """
    if not config.imessage_enabled:
        return {}
    stores = [HistoryStore(config.imessage_db_path, "chief")]
    if config.imessage_owner_db_path is not None:
        stores.append(HistoryStore(config.imessage_owner_db_path, "owner"))
    return {
        "imessage": IMessageHistory(
            stores, config.imessage_owner_handles, photo_stash(config)
        )
    }

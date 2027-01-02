"""Daemon entrypoint: build the app from config and serve until signalled."""

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

# Only what the update check needs, and nothing that imports the rest of chief: an
# import error here ends the boot before a broken release can be reverted
# (tests/test_early_boot.py).
from chief import safebin
from chief.config_history import HISTORY_DIR, snapshot
from chief.handover import take_turn
from chief.home import code_dir, enter_home
from chief.install.update import sync_deps
from chief.install.update_guard import (
    check_pending,
    mark_healthy,
    note_failure,
    old_layout_note,
)
from chief.instance_lock import AlreadyRunning
from chief.jsonlog import JsonFormatter
from chief.persistence.private_files import LEFT_BEHIND_TOLD
from chief.persistence.state_dir import adopt_old_records, state_dir
from chief.restart.controller import collect_leftovers, restart_daemon
from chief.restart.inflight import INFLIGHT_FILE
from chief.restart.notice import take_restart_notice

if TYPE_CHECKING:  # the runtime import is lazy, inside amain.
    from chief.config import Config
    from chief.daemon import App
    from chief.restart.resume import Resume

logger = logging.getLogger(__name__)

#: What the daemon can't run without: instance history. Others (uv for an
#: update) are looked up the same safe way when first run, failing then.
DAEMON_PROGRAMS = ("git",)


async def report_restart(app: "App", notice_dir: Path) -> None:
    """Tell the thread that asked for the restart that chief is back.

    The notice is sent live at once, and recorded in the thread once its boot
    resume is done: a session refuses a record over a turn it still owes. A
    thread whose surface reaches a non-owner never gets the notice; the owner's
    primary surface does instead, naming the thread. Best effort: a failure is
    logged, never raised.

    The resume only starts after the boot goes on, so the caller runs this as a
    task rather than awaiting it.

    Args:
        app: The running daemon, whose adapters carry the notice.
        notice_dir: Where the restart notice was left.
    """
    from chief.owner import primary_target
    from chief.policy import owner_audience

    notice = take_restart_notice(notice_dir)
    if notice is None:
        return
    channel, thread, text = notice.channel, notice.thread_key, notice.text()
    handles = app.config.imessage_owner_handles
    # PRD #308: nothing auto-sends to a non-owner surface.
    if not owner_audience(channel, thread, owner_handles=handles):
        channel, thread = primary_target(app.config)
        text = f"{text} [asked in thread {notice.thread_key}]"
    await app.dispatcher.send_notice(channel, thread, text)
    await app.dispatcher.after_resume(thread)
    if await app.dispatcher.record_notice(channel, thread, text):
        # Open pages re-read the history on a tick, so one that reconnected
        # after the live send shows the notice too.
        app.hub.tick(thread, channel)


async def deliver_subagent_notices(app: "App", data_dir: Path) -> None:
    """Tell each parent whose subagent died with the old process.

    Each notice reaches the parent like any peer message, so the parent decides
    whether to respawn.

    Args:
        app: The running daemon, whose peer router delivers the notices.
        data_dir: Directory the dead subagents' notices were left in.
    """
    from chief.peers.envelope import PeerMessage, new_id
    from chief.subagents.notices import take_notices

    if app.peers is None:
        return
    for notice in take_notices(data_dir):
        text = notice["text"]
        message = PeerMessage(new_id(), "chief", notice["parent_key"], text)
        await app.peers.router.deliver(message, notice["parent_channel"], text)


async def resume_messages(
    app: "App", plan: "dict[str, list[Resume]]"
) -> list[asyncio.Task[None]]:
    """Answer what the last process died holding, then wake sessions with mail.

    Args:
        app: The running daemon, its planned threads already held.
        plan: The interrupted turns, from ``resume_plan``.

    Returns:
        The resume tasks; the caller must keep them referenced.
    """
    from chief.restart.resume import resume_interrupted

    resuming = (
        resume_interrupted(app.dispatcher, app.inflight, plan) if app.inflight else []
    )
    if app.peers is not None:
        await app.peers.router.wake_unread()  # held threads wait for their resume
    return resuming


async def tell_after_resumes(
    app: "App",
    data_dir: Path,
    kept: Sequence[tuple[str, Path | None]],
    resuming: list[asyncio.Task[None]],
    home: Path,
) -> None:
    """Tell the owner what this release left to settle once the resumes are done.

    That is the edited copies of shipped files, the chats now on ``texting``,
    classifier models that are not what they look like, classifier files that another
    file's name keeps out of use, and the schedules that still run for a deleted chat.

    A resumed turn answers an outcome or mail the last process died holding, so
    the notice must not land before it. ``wait`` rather than ``gather``: a
    cancel here must not reach the resumes.

    Args:
        app: The running daemon.
        data_dir: Directory holding the markers of what was told.
        kept: ``(instance-relative path, shipped copy)`` for each edited copy, and
            ``(instance-relative path, None)`` for each edited core file no longer
            shipped.
        resuming: The resume tasks from ``resume_messages``.
        home: The instance directory, where the owner's copies are.
    """
    from chief.ended_schedules import name_left_behind
    from chief.owner import primary_target
    from chief.stale_copies import (
        report_classifier_models,
        report_stale_copies,
        report_texting_chats,
    )

    if resuming:
        await asyncio.wait(resuming)
    try:
        await report_stale_copies(app, data_dir, kept, home)
    except Exception:
        logger.exception("could not report the edited copies")
    try:
        await report_texting_chats(app, data_dir)
    except Exception:
        logger.exception("could not report the chats now on the texting list")
    try:
        await report_classifier_models(app, data_dir)
    except Exception:
        logger.exception("could not report the classifiers' models")
    try:
        post = partial(app.dispatcher.post_notice, *primary_target(app.config))
        await name_left_behind(data_dir / LEFT_BEHIND_TOLD, app.store, post)
    except Exception:
        logger.exception("could not report the schedules left behind")


def record_config(config_path: Path, data_dir: Path) -> None:
    """Keep a copy of the config this boot came up on; failures are logged only.

    Args:
        config_path: The live ``config.yaml``.
        data_dir: Directory holding the ``config-history`` copies.
    """
    # Call only once the boot is proven: the history holds healthy-boot configs
    # to restore by hand. OSError is swallowed because a full disk must not
    # crash-loop a healthy box.
    try:
        written = snapshot(config_path, data_dir / HISTORY_DIR, datetime.now(UTC))
    except OSError:
        logger.exception("could not snapshot config.yaml")
        return
    if written is not None:
        logger.info("kept a copy of the changed config at %s", written)


def accept_boot(app: "App", instance_dir: Path) -> "asyncio.Task[None]":
    """Accept the running release, then start what must not count against it.

    Args:
        app: The running daemon.
        instance_dir: The instance that came up.

    Returns:
        The task packing the instance history.
    """
    mark_healthy(instance_dir, code_dir())
    return asyncio.create_task(_pack_history(app))


def bring_back_records(config: "Config", repo_dir: Path) -> None:
    """After a revert to a release without the state dir, take in what it saved.

    Args:
        config: Supplies the database path.
        repo_dir: The box's git checkout, holding the revert's note.
    """
    note = old_layout_note(repo_dir)
    if note is not None:
        adopt_old_records(config.db_path, (INFLIGHT_FILE,))
        note.unlink()


async def _pack_history(app: "App") -> None:
    if app.history is not None:
        await app.history.pack()


def refuse_wrong_account() -> None:
    """Stop the boot when this isn't chief's own account.

    Raises:
        SystemExit: Chief must not run as whoever started it.
    """
    from chief.install.identity import DEV_ENV, boot_refusal

    refusal = boot_refusal(sys.platform, os.environ)
    if refusal is not None:
        logger.error("refusing to start: %s", refusal)
        note_failure(code_dir(), refusal)
        raise SystemExit(1)
    if os.environ.get(DEV_ENV) == "1":
        logger.warning("%s=1: chief runs as you and can do anything you can", DEV_ENV)


async def amain() -> None:
    """Run the daemon until SIGINT/SIGTERM."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    # Every model/screen request logs a line at INFO — noise that buries the
    # daemon's own log. Their warnings and errors still come through.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # Before anything reads a path: every instance path is relative to it.
    enter_home()
    instance_dir = Path.cwd()
    # Before the first git: never one the shell could have planted.
    try:
        safebin.pin(DAEMON_PROGRAMS)
    except safebin.NoSafeBinary as exc:
        logger.error("refusing to start: %s", exc)
        raise SystemExit(1) from None
    # One daemon per instance: a stray second one would double-poll chat.db and
    # answer every iMessage twice. Held for the whole process, and taken before the
    # update check: a job still waiting its turn is no failed boot of a release.
    try:
        _lock = take_turn(instance_dir, restart_daemon)  # noqa: F841
    except AlreadyRunning:
        logger.error("another chief instance is already running — refusing to start")
        raise SystemExit(1) from None
    # Before the app is imported: a release too broken to import it still counts.
    check_pending(instance_dir, code_dir(), sync=sync_deps, restart=restart_daemon)
    # After the update check: a release that refuses by mistake is still reverted.
    refuse_wrong_account()
    try:
        from chief.boot.app import build_app
        from chief.config import load_config
        from chief.owner import primary_target
        from chief.persistence.stopping import end_tasks
        from chief.registry_apply import INSTALLED_REGISTRY, load_installed
        from chief.restart.dropped_cards import tell_dropped
        from chief.restart.resume import resume_plan

        # Core's skills and classifiers, and each bundled package's classifiers:
        # missing ones, and stale unedited ones. ``kept`` lists the edited ones,
        # and the edited core files no longer shipped.
        bundled = tuple(
            name
            for name, entry in load_installed(INSTALLED_REGISTRY).items()
            if isinstance(entry, dict) and entry.get("source") == "bundled"
        )
        kept: list[tuple[str, Path | None]] = []
        from chief.instance_seed import seed_instance

        notices: list[str] = []
        for seeded in seed_instance(code_dir(), instance_dir, bundled, kept, notices):
            logger.info("seeded %s", seeded)
        config = load_config()
        bring_back_records(config, code_dir())
        app = await build_app(config)
        app.boot_checks += tuple(
            partial(app.dispatcher.keep_notice, *primary_target(app.config), text)
            for text in notices
        )
        # Before anything can park a card: the ones the last process left open.
        dropped = await app.open_cards.left_open()
        # The messages the last process died holding. Their threads are held
        # before any adapter starts, so nothing sent since overtakes them.
        plan = resume_plan(app.inflight.take_interrupted() if app.inflight else [])
        app.dispatcher.hold(list(plan))
        await app.start()
    except Exception as exc:
        note_failure(code_dir(), f"{type(exc).__name__}: {exc}")
        raise
    record_config(instance_dir / "config.yaml", config.db_path.parent)
    # Held on to until shutdown.
    packing = accept_boot(app, instance_dir)
    # Only now: a release reverted at boot must still find the old keys.
    from chief.model_settings import upgrade_profiles

    upgrade_profiles(app.manager)
    # Held on to until shutdown: it waits for its thread's resume, started below.
    state = state_dir(config.db_path)
    reporting = asyncio.create_task(report_restart(app, state))
    await deliver_subagent_notices(app, state)
    logger.info("chief up — socket at %s", config.socket_path)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    # Held on to until shutdown; each releases its thread when done.
    resuming = await resume_messages(app, plan)
    # Held on to until shutdown: a card told here is forgotten, so not repeated.
    dropping = asyncio.create_task(
        tell_dropped(
            dropped,
            ledger=app.open_cards,
            cards=app.cards,
            channel=app.store.channel,
            deliver=app.dispatcher.deliver_outcome,
        )
    )
    # Held on to until shutdown: the stale-copy notice follows the resumed turns.
    telling = asyncio.create_task(
        tell_after_resumes(app, state, kept, resuming, instance_dir)
    )
    # Not sooner: a release on trial must not be handed over, and so booted twice.
    if app.give_way is not None:
        app.give_way.start()
    await stop.wait()
    # First: a restart waiting on subagents must not exec while chief goes down.
    app.begin_stop()
    if app.give_way is not None:
        await app.give_way.stop()
    # The notices go first, so neither can follow a resumed turn that stops early.
    # A resumed turn still running is cut off by app.stop like any other; its
    # record survives, and the next boot gives up on it (one retry). A restart
    # notice still waiting on its resume was sent live, but is never recorded.
    await end_tasks((telling, dropping, reporting, packing))
    await app.stop()
    logger.info("chief stopped")


def main() -> None:
    """Run the daemon until it is signalled to stop."""
    # Before anything here starts a child. Not in amain, which tests run in their own
    # process: the children there are theirs.
    collect_leftovers()
    asyncio.run(amain())


if __name__ == "__main__":
    main()

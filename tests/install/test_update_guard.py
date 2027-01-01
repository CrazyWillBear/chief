"""The boot guard: a release that never gets healthy is backed out, for real."""

import json
import sqlite3
import stat
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from chief.config import Config
from chief.entrypoint import bring_back_records
from chief.home import code_dir
from chief.install import checkout, update_guard
from chief.install.update import update
from chief.persistence import private_files
from chief.persistence.state_dir import (
    copy_database,
    database_file,
    enter_state_dir,
    upgrade_copy,
)
from chief.restart.inflight import INFLIGHT_FILE, InflightLog
from chief.restart.notice import (
    NOTICE_TTL_SECONDS,
    RestartNotice,
    take_restart_notice,
    write_restart_notice,
)
from tests.install.test_update import (
    SyncSpy,
    _head,
    _local_commit,
    _release,
    box,
    git,
    upstream,
)

__all__ = ["box", "upstream"]  # fixtures, borrowed from the update tests


@dataclass
class Switched:
    """A box just moved from v0.3.0 to v0.4.0, with the guard's spies."""

    box: Path
    instance: Path
    previous: str
    target: str
    sync: SyncSpy = field(default_factory=SyncSpy)
    restarts: list[bool] = field(default_factory=list)

    @property
    def marker(self) -> Path:
        return update_guard.marker_path(self.box)

    def boot(self, timeout: float = 60.0) -> None:
        update_guard.check_pending(
            self.instance,
            self.box,
            sync=self.sync,
            restart=lambda: self.restarts.append(True),
            timeout=timeout,
        )


@pytest.fixture
def switched(box: Path, upstream: Path, tmp_path: Path) -> Switched:
    previous = _head(box)
    target = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    state = Switched(box, tmp_path / "instance", previous, target)
    assert (
        update(
            repo_dir=box,
            source=str(upstream),
            say=lambda _: None,
            sync=SyncSpy(),
        )
        == 0
    )
    return state


def test_a_boot_without_a_marker_does_nothing(box: Path, tmp_path: Path) -> None:
    before = _head(box)
    update_guard.check_pending(
        tmp_path, box, sync=SyncSpy(), restart=lambda: pytest.fail("restarted")
    )
    update_guard.mark_healthy(tmp_path, box)
    assert _head(box) == before


def test_a_healthy_boot_keeps_the_new_tag_and_clears_the_marker(
    switched: Switched,
) -> None:
    switched.boot(timeout=0.05)
    update_guard.mark_healthy(switched.instance, switched.box)
    time.sleep(0.2)  # past the timeout: a cancelled timer must not fire
    assert _head(switched.box) == switched.target
    assert not switched.marker.exists()
    assert switched.restarts == [] and switched.sync.calls == []


def test_a_healthy_boot_leaves_a_later_updates_marker(switched: Switched) -> None:
    """`chief update` in a terminal can overlap with the end of a boot."""
    update_guard.mark_healthy(switched.instance, switched.box)
    assert switched.marker.exists()


def test_a_boot_that_never_got_healthy_reverts_to_the_previous_tag(
    switched: Switched,
) -> None:
    switched.boot()
    assert _head(switched.box) == switched.target  # first boot gets its chance
    switched.boot()
    assert _head(switched.box) == switched.previous
    assert (switched.box / "README.md").read_text() == "chief\n"
    assert switched.sync.calls == [switched.box]
    assert switched.restarts == [True]
    assert not switched.marker.exists()
    # Cancels the first boot's timer.
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_boot_during_an_update_waits_and_then_loads_the_new_code(
    switched: Switched,
) -> None:
    """It once dropped the marker, as the checkout had not moved yet."""
    git(switched.box, "reset", "-q", "--hard", switched.previous)
    before = update_guard.read_pending(switched.marker)
    booting = threading.Thread(target=switched.boot)
    with update_guard.update_lock(switched.marker, 0) as free:
        assert free
        # Any account that can open it could hold it.
        lock = switched.marker.with_suffix(".lock")
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        booting.start()
        booting.join(0.5)
        assert booting.is_alive() and not switched.restarts
        git(switched.box, "merge", "-q", "--ff-only", switched.target)
    booting.join(5)
    assert switched.restarts == [True]
    assert update_guard.read_pending(switched.marker) == before  # not a boot yet


def test_a_boot_does_not_wait_forever_for_an_update(
    switched: Switched, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(update_guard, "SWITCH_SECONDS", 0.2)
    with update_guard.update_lock(switched.marker, 0):
        switched.boot()
    assert not switched.restarts


def test_no_update_starts_while_chief_goes_back(
    switched: Switched, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of the revert would delete the new release's marker."""
    monkeypatch.setattr("chief.install.update._LOCK_SECONDS", 0.1)
    _release(upstream, "0.5.0", upstream / "README.md", "five\n")
    said: list[str] = []
    codes: list[int] = []

    def sync(repo: Path) -> str | None:
        codes.append(
            update(repo_dir=repo, source=str(upstream), say=said.append, sync=SyncSpy())
        )
        return None

    switched.boot()
    update_guard.check_pending(
        switched.instance, switched.box, sync=sync, restart=lambda: None
    )
    update_guard.mark_healthy(switched.instance, switched.box)  # stops the timer
    assert codes == [1] and "refused" in said[-1]
    assert _head(switched.box) == switched.previous


def _fail_twice(switched: Switched) -> None:
    switched.boot()
    switched.boot()
    assert _head(switched.box) == switched.previous
    update_guard.mark_healthy(switched.instance, switched.box)  # stops the timer


def test_messages_held_across_a_revert_and_a_new_upgrade_are_kept(
    switched: Switched,
) -> None:
    config = Config(db_path=switched.instance / "data" / "chief.db")
    data = config.db_path.parent
    state = enter_state_dir(config.db_path, (INFLIGHT_FILE,)).parent
    database_file(config.db_path).touch()
    InflightLog(state).track("t", "socket", "owner", "answered by the old release")
    _fail_twice(switched)

    # The older release knows only the data dir: it finishes one, holds another.
    older = InflightLog(data)
    (first,) = older.take_interrupted()
    older.forget(first.turn_id)
    older.track("t", "socket", "owner", "still held")
    bring_back_records(config, switched.box)

    held = [m.text for m in InflightLog(state).take_interrupted()]
    assert held == ["still held"]

    # Only once: what turns up there under this release may be the shell's.
    (data / INFLIGHT_FILE).unlink()
    InflightLog(data).track("t", "socket", "owner", "planted")
    bring_back_records(config, switched.box)
    held = [m.text for m in InflightLog(state).take_interrupted()]
    assert held == ["still held"]


def test_a_revert_to_a_release_with_the_state_dir_leaves_no_note(
    box: Path, upstream: Path, tmp_path: Path
) -> None:
    # That release never writes the old paths, so a file there is planted.
    module = update_guard.STATE_DIR_MODULE
    assert (code_dir() / module).is_file()
    (upstream / module).parent.mkdir(parents=True)
    _release(upstream, "0.4.0", upstream / module, "")

    def move() -> int:
        return update(
            repo_dir=box, source=str(upstream), say=lambda _: None, sync=SyncSpy()
        )

    assert move() == 0
    Switched(box, tmp_path, _head(box), _head(box)).boot()
    update_guard.mark_healthy(tmp_path, box)
    previous = _head(box)
    target = _release(upstream, "0.5.0", upstream / "README.md", "five\n")
    assert move() == 0

    _fail_twice(Switched(box, tmp_path / "instance", previous, target))

    assert update_guard.old_layout_note(box) is None


def _taken_in(switched: Switched) -> tuple[Path, Path]:
    """An upgraded instance whose new release has moved its files in."""
    data = switched.instance / "data"
    data.mkdir(parents=True)
    (data / private_files.IMESSAGE_CURSOR).write_text("41")
    write_restart_notice(data, RestartNotice("web", "web:1", "update to v0.4.0"))
    switched.boot()
    private_files.take_over(Path("data/chief.db"), switched.instance)
    return data, data / "state"


def test_a_revert_hands_the_older_release_its_files_back(switched: Switched) -> None:
    data, state = _taken_in(switched)
    (state / private_files.IMESSAGE_CURSOR).write_text("50")  # texts it handled

    switched.boot()

    assert (data / private_files.IMESSAGE_CURSOR).read_text() == "50"
    assert not (state / private_files.IMESSAGE_CURSOR).exists()
    notice = take_restart_notice(data)
    assert notice is not None and "reverted to v0.3.0" in notice.reason
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_revert_hands_back_what_was_saved_while_it_synced(
    switched: Switched,
) -> None:
    data, state = _taken_in(switched)

    def sync(repo: Path) -> str | None:
        # A hung boot may still be polling while its revert syncs.
        assert (data / private_files.IMESSAGE_CURSOR).read_text() == "41"
        (state / private_files.IMESSAGE_CURSOR).write_text("52")
        return None

    switched.sync = sync  # type: ignore[assignment]
    switched.boot()

    assert (data / private_files.IMESSAGE_CURSOR).read_text() == "52"
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_boot_still_running_at_its_revert_keeps_its_read_position(
    switched: Switched,
) -> None:
    data, state = _taken_in(switched)
    cursor = state / private_files.IMESSAGE_CURSOR

    def sync(repo: Path) -> str | None:
        # A slow boot's adapter starts now; with no position it takes the newest.
        if not cursor.exists():
            cursor.write_text("999")
        return None

    switched.sync = sync  # type: ignore[assignment]
    switched.boot()

    assert (data / private_files.IMESSAGE_CURSOR).read_text() == "41"
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_revert_cut_short_leaves_the_next_upgrade_the_newer_files(
    switched: Switched,
) -> None:
    data, state = _taken_in(switched)

    def sync(repo: Path) -> str | None:
        raise RuntimeError("chief died")

    switched.sync = sync  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="chief died"):
        switched.boot()
    (data / private_files.IMESSAGE_CURSOR).write_text("60")  # the older one read on
    private_files.take_over(Path("data/chief.db"), switched.instance)

    assert (state / private_files.IMESSAGE_CURSOR).read_text() == "60"
    update_guard.mark_healthy(switched.instance, switched.box)


def test_the_older_release_has_its_files_before_the_checkout_moves_back(
    switched: Switched, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _ = _taken_in(switched)
    real, held = checkout.reset_to, []

    def reset_to(repo: Path, commit: str) -> str | None:
        held.append((data / private_files.IMESSAGE_CURSOR).read_text())
        return real(repo, commit)

    monkeypatch.setattr(checkout, "reset_to", reset_to)
    switched.boot()

    assert held == ["41"]
    update_guard.mark_healthy(switched.instance, switched.box)


@pytest.mark.parametrize("broken", ["the-config", "the-hand-back"])
def test_a_hand_back_that_fails_does_not_stop_the_revert(
    switched: Switched, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    data, state = _taken_in(switched)
    if broken == "the-config":
        monkeypatch.setitem(sys.modules, "chief.config", None)  # as without pydantic
    else:
        (state / "taken-over").unlink()
        (state / "taken-over").mkdir()

    switched.boot()

    assert _head(switched.box) == switched.previous
    assert switched.sync.calls == [switched.box]
    assert switched.restarts == [True]
    assert (data / private_files.IMESSAGE_CURSOR).read_text() == "41"
    update_guard.mark_healthy(switched.instance, switched.box)


@pytest.mark.parametrize("broken", ["a-folder", "a-full-disk"])
def test_a_notice_that_cannot_be_rewritten_does_not_stop_the_restart(
    switched: Switched, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    data, _ = _taken_in(switched)
    if broken == "a-folder":
        (data / private_files.RESTART_NOTICE).mkdir()
    else:

        def full(*args: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(update_guard, "write_restart_notice", full)

    switched.boot()

    assert switched.restarts == [True]
    assert not switched.marker.exists()
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_revert_to_a_release_with_the_private_files_leaves_them(
    switched: Switched, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(update_guard, "PRIVATE_FILES_MODULE", "README.md")
    data, state = _taken_in(switched)

    switched.boot()

    assert (state / private_files.IMESSAGE_CURSOR).read_text() == "41"
    assert not (data / private_files.IMESSAGE_CURSOR).exists()
    notice = take_restart_notice(state)
    assert notice is not None and "reverted to v0.3.0" in notice.reason
    update_guard.mark_healthy(switched.instance, switched.box)


def test_the_revert_looks_for_the_module_that_is_there() -> None:
    assert (code_dir() / update_guard.PRIVATE_FILES_MODULE).is_file()


def test_a_hung_boot_reverts_after_the_timeout(switched: Switched) -> None:
    switched.boot(timeout=0.05)
    deadline = time.monotonic() + 2.0
    while not switched.restarts and time.monotonic() < deadline:
        time.sleep(0.01)
    assert switched.restarts == [True]
    assert _head(switched.box) == switched.previous
    assert not switched.marker.exists()


def test_a_revert_rewrites_the_pending_restart_notice(switched: Switched) -> None:
    switched.boot()
    write_restart_notice(
        switched.instance / "data", RestartNotice("web", "web:1", "update to v0.4.0")
    )
    switched.boot()
    notice = take_restart_notice(switched.instance / "data")
    assert notice is not None and (notice.channel, notice.thread_key) == (
        "web",
        "web:1",
    )
    assert notice.reason == (
        "update to v0.4.0 — v0.4.0 failed its health check (it did not come up); "
        "reverted to v0.3.0"
    )
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_release_that_refused_to_start_says_why_and_is_left_alone(
    switched: Switched, upstream: Path
) -> None:
    """A daily schedule would otherwise restart the box into it every day."""
    switched.boot()
    update_guard.note_failure(switched.box, "chief needs its own account")
    write_restart_notice(
        switched.instance / "data", RestartNotice("web", "web:1", "update")
    )
    switched.boot()
    notice = take_restart_notice(switched.instance / "data")
    assert notice is not None and "(chief needs its own account)" in notice.reason
    update_guard.mark_healthy(switched.instance, switched.box)

    said: list[str] = []
    settings: dict[str, Any] = {
        "repo_dir": switched.box,
        "source": str(upstream),
        "say": said.append,
        "sync": SyncSpy(),
    }
    assert update(**settings) == 1
    assert _head(switched.box) == switched.previous
    assert "was tried here and reverted (chief needs its own account)" in said[-1]
    # The owner may insist, and a newer release is tried as ever.
    assert update(**settings, retry_reverted=True) == 0
    assert _head(switched.box) == switched.target
    newer = _release(upstream, "0.5.0", upstream / "README.md", "five\n")
    assert update(**settings) == 0 and _head(switched.box) == newer


def test_a_failure_outside_a_trial_leaves_no_marker(box: Path) -> None:
    update_guard.note_failure(box, "disk full")
    assert not update_guard.marker_path(box).exists()


def test_a_revert_that_cannot_sync_says_so(switched: Switched) -> None:
    switched.sync = SyncSpy(error="no safe uv on PATH")
    switched.boot()
    write_restart_notice(
        switched.instance / "data", RestartNotice("web", "web:1", "update to v0.4.0")
    )
    switched.boot()
    assert _head(switched.box) == switched.previous
    assert switched.restarts == [True]
    assert not switched.marker.exists()
    notice = take_restart_notice(switched.instance / "data")
    assert notice is not None
    assert "reverted to v0.3.0" in notice.reason
    assert "no safe uv on PATH" in notice.reason
    assert "uv sync --frozen" in notice.reason
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_moved_checkout_drops_the_marker_without_reverting(
    switched: Switched,
) -> None:
    moved = _local_commit(switched.box, switched.box / "src/chief/local.py", "x\n")
    switched.boot()
    assert _head(switched.box) == moved
    assert not switched.marker.exists()
    assert switched.restarts == []


def test_a_revert_that_cannot_reset_gives_up_without_restarting(
    switched: Switched,
) -> None:
    switched.boot()
    (switched.box / "README.md").write_text("edited on top of the release\n")
    switched.boot()
    assert _head(switched.box) == switched.target
    assert switched.restarts == []
    assert not switched.marker.exists()
    update_guard.mark_healthy(switched.instance, switched.box)


def _marker(**overrides: object) -> str:
    fields: dict[str, object] = {
        "previous": "a" * 40,
        "previous_label": "v0.3.0",
        "target": "v0.4.0",
        "target_commit": "b" * 40,
        "boots": 0,
    }
    return json.dumps(fields | overrides)


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[]",
        "[" * 100_000,
        _marker(boots="1"),
        _marker(boots=True),
        _marker(previous="--hard"),
        _marker(previous="main"),
        _marker(previous=None),
        _marker(target_commit="b" * 7),
        _marker(previous_label=3),
        _marker(target=[]),
    ],
    ids=[
        "not-json",
        "not-an-object",
        "too-deeply-nested",
        "boots-a-string",
        "boots-a-bool",
        "previous-an-option",
        "previous-a-ref",
        "previous-null",
        "target-commit-short",
        "label-a-number",
        "target-a-list",
    ],
)
def test_a_malformed_marker_is_removed_and_never_blocks_a_boot(
    tmp_path: Path, text: str
) -> None:
    marker = tmp_path / "marker.json"
    marker.write_text(text)
    assert update_guard.read_pending(marker) is None
    assert not marker.exists()


def test_a_directory_where_the_marker_goes_never_blocks_a_boot(tmp_path: Path) -> None:
    (tmp_path / "marker.json").mkdir()
    assert update_guard.read_pending(tmp_path / "marker.json") is None


def test_a_forged_revert_target_moves_nothing(switched: Switched) -> None:
    forged = _marker(previous="HEAD~1", target_commit=switched.target, boots=1)
    switched.marker.write_text(forged)
    switched.boot()
    assert _head(switched.box) == switched.target
    assert switched.restarts == [] and not switched.marker.exists()


def test_the_marker_lives_in_the_git_dir(switched: Switched) -> None:
    assert switched.marker == switched.box / ".git" / update_guard.MARKER_NAME
    assert switched.marker.exists()
    assert not switched.instance.exists()


def test_a_marker_in_the_instance_is_ignored(switched: Switched) -> None:
    switched.marker.unlink()
    planted = switched.instance / "data" / "update_pending.json"
    planted.parent.mkdir(parents=True)
    planted.write_text(
        _marker(previous=switched.previous, target_commit=switched.target, boots=1)
    )
    switched.boot()
    assert _head(switched.box) == switched.target
    assert switched.restarts == []


@pytest.mark.parametrize("previous", ["off-history", "the-target-itself"])
def test_a_marker_whose_previous_is_not_an_ancestor_is_dropped(
    switched: Switched, previous: str
) -> None:
    orphan = git(switched.box, "commit-tree", "HEAD^{tree}", "-m", "unrelated")
    commit = orphan.strip() if previous == "off-history" else switched.target
    switched.marker.write_text(
        _marker(previous=commit, target_commit=switched.target, boots=1)
    )
    switched.boot()
    assert _head(switched.box) == switched.target
    assert switched.restarts == [] and switched.sync.calls == []
    assert not switched.marker.exists()


def test_a_checkout_git_cannot_read_never_blocks_a_boot(tmp_path: Path) -> None:
    update_guard.check_pending(
        tmp_path, tmp_path, sync=SyncSpy(), restart=lambda: pytest.fail("restarted")
    )
    update_guard.mark_healthy(tmp_path, tmp_path)


def test_reset_to_never_reads_its_target_as_an_option(switched: Switched) -> None:
    (switched.box / "README.md").write_text("edited\n")
    assert checkout.reset_to(switched.box, "--hard") is not None
    assert (switched.box / "README.md").read_text() == "edited\n"


def test_health_timeout_is_below_the_restart_notice_ttl() -> None:
    assert update_guard.HEALTH_TIMEOUT_SECONDS < NOTICE_TTL_SECONDS


def test_no_test_shares_the_checkouts_update_lock_with_another_run() -> None:
    """A boot that finds the lock held takes it for an update, and restarts."""
    git_dir = Path(checkout.git(code_dir(), "rev-parse", "--absolute-git-dir").strip())
    lock = update_guard.update_lock_file(code_dir())
    assert lock is not None and not lock.is_relative_to(git_dir)


def _put(db: Path, value: str) -> None:
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
        conn.execute("DELETE FROM t")
        conn.execute("INSERT INTO t VALUES (?)", (value,))
        conn.commit()


def _held(db: Path) -> str:
    with closing(sqlite3.connect(db)) as conn:
        return str(conn.execute("SELECT v FROM t").fetchone()[0])


def _upgraded(switched: Switched, *, noted: bool = True) -> Path:
    """The new release's first boot saved a copy, then changed the database."""
    db = switched.instance / "data" / "state" / "chief.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    _put(db, "before")
    copy_database(db, upgrade_copy(db), mode=0o600)
    switched.boot()
    if noted:
        update_guard.note_upgrading(switched.box)
    _put(db, "after")
    return db


def _sidecars(db: Path) -> list[Path]:
    return [db.with_name(db.name + end) for end in ("-journal", "-wal", "-shm")]


def test_a_revert_puts_the_database_back(switched: Switched) -> None:
    db = _upgraded(switched)
    data = switched.instance / "data"
    write_restart_notice(data, RestartNotice("web", "web:1", "update to v0.4.0"))

    def sync(repo: Path) -> str | None:
        _put(db, "written while the revert synced")  # by a boot that only hangs
        for sidecar in _sidecars(db):
            sidecar.write_bytes(b"the newer database's")
        return None

    switched.sync = sync  # type: ignore[assignment]
    switched.boot()

    assert not any(sidecar.exists() for sidecar in _sidecars(db))
    assert _held(db) == "before"
    assert upgrade_copy(db).exists()
    notice = take_restart_notice(data)
    assert notice is not None and "database" not in notice.reason
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_revert_that_dies_in_its_sync_has_already_put_the_database_back(
    switched: Switched,
) -> None:
    db = _upgraded(switched)

    def sync(repo: Path) -> str | None:
        raise RuntimeError("chief died")

    switched.sync = sync  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="chief died"):
        switched.boot()

    assert _held(db) == "before"
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_revert_leaves_a_database_this_trial_ran_no_step_on(
    switched: Switched,
) -> None:
    db = _upgraded(switched, noted=False)

    switched.boot()

    assert _held(db) == "after"
    update_guard.mark_healthy(switched.instance, switched.box)


def test_the_copy_of_an_accepted_upgrade_is_never_put_back(
    switched: Switched, upstream: Path
) -> None:
    db = _upgraded(switched)
    update_guard.mark_healthy(switched.instance, switched.box)
    _release(upstream, "0.5.0", upstream / "README.md", "five\n")
    update(
        repo_dir=switched.box,
        source=str(upstream),
        say=lambda _: None,
        sync=SyncSpy(),
    )

    switched.boot()
    switched.boot()

    assert _head(switched.box) == switched.target
    assert _held(db) == "after"
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_database_that_cannot_be_put_back_does_not_stop_the_revert(
    switched: Switched, caplog: pytest.LogCaptureFixture
) -> None:
    db = _upgraded(switched)
    upgrade_copy(db).unlink()
    data = switched.instance / "data"
    write_restart_notice(data, RestartNotice("web", "web:1", "update to v0.4.0"))

    switched.boot()

    assert _head(switched.box) == switched.previous
    assert switched.restarts == [True]
    assert _held(db) == "after"
    notice = take_restart_notice(data)
    assert notice is not None and "database could not be put back" in notice.reason
    assert "database could not be put back" in caplog.text
    update_guard.mark_healthy(switched.instance, switched.box)


def test_a_revert_cut_short_before_the_database_still_puts_it_back(
    switched: Switched,
) -> None:
    db = _upgraded(switched)
    git(switched.box, "reset", "-q", "--hard", switched.previous)

    switched.boot()  # the older code, as the checkout is

    assert _held(db) == "before"
    assert not switched.marker.exists()
    update_guard.mark_healthy(switched.instance, switched.box)


def test_no_step_starts_while_chief_goes_back(
    switched: Switched, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(update_guard, "_LOOK_SECONDS", 0.1)
    switched.boot()

    with update_guard.update_lock(switched.marker, 0):
        with pytest.raises(RuntimeError, match="no upgrade step"):
            update_guard.note_upgrading(switched.box)

    update_guard.mark_healthy(switched.instance, switched.box)

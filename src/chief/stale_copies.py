"""Telling the owner, once, what a release left for them to settle.

Boot keeps an edited copy of a shipped file and says so once per shipped version
(once, for a core file no longer shipped). It also names, once per install, the
iMessage chats that now start on ``texting``, says when the classifiers' models
are not what they look like, and names each classifier file that another file's name
keeps out of use. A notice goes into the primary thread's
history, which outlives a closed browser, and is sent live best effort.
"""

import difflib
import hashlib
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chief.classifier_defs import NOT_USED, ClassifierRegistry
from chief.classifier_files import instance_registry, load_records
from chief.classifier_models import JEV, ClassifierModels
from chief.config.schema import TEXTING, Config
from chief.persistence.session_files import LOCKED_TOOLS, SessionFiles
from chief.policy import is_address

if TYPE_CHECKING:  # the runtime import is lazy, as in entrypoint.report_restart.
    from chief.daemon import App

logger = logging.getLogger(__name__)

#: Filename, in the data dir, of the shipped hash each notice was sent at.
MARKER_FILE = "stale-copies.json"
#: The marker's entry for the texting notice; no instance path is named so.
_TEXTING_TOLD = "chats-on-texting"
#: And those for the classifier notices, each with a hash of what was told.
_JEV_KEYLESS_TOLD = "jev-without-a-key"
_FILES_DECIDE_TOLD = "classifier-files-that-decide"
_NO_FILE_TOLD = "classifiers-without-a-file"
#: And one per unused classifier file, under this prefix and that file's name.
_UNUSED_TOLD = "classifier-unused:"
#: Diff lines a notice shows, which is about a screen.
# ponytail: a long diff is cut short; the owner opens both files for the rest. Page it
# in the web page if a real edit keeps running past this.
_DIFF_LINES = 30


async def report_stale_copies(
    app: "App",
    data_dir: Path,
    kept: Sequence[tuple[str, Path | None]],
    home: Path,
) -> None:
    """Tell the owner each edited copy this release did not update.

    Called once the boot's resumed turns have finished, so a resumed reply never
    follows the notice. A copy is reported once per shipped version: the marker
    records the hash of the shipped file each was last reported at. A core file
    no longer shipped is reported once. A copy is marked only once its notice is
    in the primary thread's history. A failure there is logged, and a thread the
    session refuses (a call or a turn's reply still unanswered) gets the notice
    on a later boot. Either way it is retried then.

    Args:
        app: The running daemon, whose store and adapters carry the notice.
        data_dir: Directory holding the marker.
        kept: ``(instance-relative path, shipped copy)`` for each classifier kept
            with the owner's wording, or ``(instance-relative path, None)`` for each
            edited copy of a core file no longer shipped.
        home: The instance directory, where the owner's copies are.
    """
    if not kept:
        return
    marker = data_dir / MARKER_FILE
    told = _read_marker(marker)
    records = load_records(home / "classifiers")
    changed = False
    for instance_path, shipped in kept:
        if shipped is None:
            digest = "removed"
            text = (
                f"This release no longer ships `{instance_path}`. Yours had been "
                "edited, so it was kept. The `squads` skill replaces it; delete "
                "yours if you no longer want it."
            )
        else:
            record = records.get(Path(instance_path).name)
            added = record.added if record is not None else ()
            # Once more when core adds checks to a copy already reported.
            digest = hashlib.sha256(
                shipped.read_bytes() + ",".join(added).encode()
            ).hexdigest()
            text = _edited_text(instance_path, shipped, home, added)
        if told.get(instance_path) == digest:
            continue
        if await _tell(app, text):
            told[instance_path] = digest
            changed = True
    if changed:
        _write_marker(marker, told)


def _edited_text(
    instance_path: str, shipped: Path, home: Path, added: Sequence[str]
) -> str:
    """The notice for a classifier kept with the owner's wording, and its choices."""
    names = ", ".join(f"`{name}`" for name in added)
    gained = f" Core's new checks {names} were added to it and run." if added else ""
    return (
        f"`{instance_path}` has your edits, so this release kept your wording.{gained} "
        "Core's wording differs: `-` lines are yours, `+` lines are core's.\n"
        f"{_diff_block(home / instance_path, shipped)}"
        "To settle it, open Settings, then Classifiers, on the web page. **Use "
        "chief's version** puts core's wording back and keeps yours under "
        "`classifiers/kept`. **Keep mine** keeps yours and stops this notice."
    )


def _diff_block(yours: Path, shipped: Path) -> str:
    """The owner's copy against core's, as a fenced diff; empty when there is none."""
    if not yours.is_file():
        return ""
    # unified_diff opens with its two file headers, which the notice does not need.
    body = list(
        difflib.unified_diff(
            yours.read_text(encoding="utf-8", errors="replace").splitlines(),
            shipped.read_text(encoding="utf-8", errors="replace").splitlines(),
            "yours",
            "core",
            lineterm="",
        )
    )[2:]
    if not body:
        return ""
    if len(body) > _DIFF_LINES:
        body = [*body[:_DIFF_LINES], "..."]
    return "```diff\n" + "\n".join(body) + "\n```\n"


async def report_texting_chats(app: "App", data_dir: Path) -> None:
    """Tell the owner once which named iMessage chats now start on ``texting``.

    Those are the ones whose key is nobody's address and whose settings name no
    permission group. Nothing about them is changed. Like an edited copy, the notice is
    marked only once it is in the primary thread's history.

    Args:
        app: The running daemon, whose store and adapters carry the notice.
        data_dir: Directory holding the marker.
    """
    marker = data_dir / MARKER_FILE
    told = _read_marker(marker)
    if _TEXTING_TOLD in told:
        return
    files = SessionFiles()
    chats = sorted(
        row["thread"]
        for row in await app.store.list_sessions()
        if row["channel"] == "imessage"
        and not is_address(row["thread"])
        and _names_no_list(files.tools(row["thread"]))
    )
    if not chats:
        return
    names = ", ".join(f"`{chat}`" for chat in chats)
    text = (
        "These iMessage chats are not a phone number, an email address or a group, "
        f"so they count as chats with other people and now start on the `{TEXTING}` "
        f"permission group, which has few tools: {names}. To change that, open the "
        "chat on the web page and add or remove groups in its settings panel."
    )
    if await _tell(app, text):
        _write_marker(marker, {**told, _TEXTING_TOLD: "told"})


async def report_classifier_models(app: "App", data_dir: Path) -> None:
    """Tell the owner where a classifier's model is not what the config suggests.

    That is where ``jev`` has no key, where a classifier's file decides over the
    config, where the config names a classifier that no file has, and where a
    classifier file is not used because another file has its name.

    Each is told once, again when what it says changes, and again after it stopped
    applying for a start in between. The log says it at every start.

    Args:
        app: The running daemon, whose store and adapters carry the notice.
        data_dir: Directory holding the marker.
    """
    marker = data_dir / MARKER_FILE
    told = _read_marker(marker)
    unused = _unused_files(app.config)
    # An unused file that is in use again, or gone, is forgotten, so it is told again
    # should its name clash again.
    now = {
        key: digest
        for key, digest in told.items()
        if not key.startswith(_UNUSED_TOLD) or key.removeprefix(_UNUSED_TOLD) in unused
    }
    for key, text in (
        (_JEV_KEYLESS_TOLD, _jev_without_a_key(app.config)),
        (_FILES_DECIDE_TOLD, _files_that_decide(app.config)),
        (_NO_FILE_TOLD, _names_without_a_file(app.config)),
        *((_UNUSED_TOLD + file, text) for file, text in unused.items()),
    ):
        if text is None:
            now.pop(key, None)
            continue
        logger.warning("%s", text)
        digest = hashlib.sha256(text.encode()).hexdigest()
        if told.get(key) != digest and await _tell(app, text):
            now[key] = digest
    if now != told:
        _write_marker(marker, now)


def _registry(config: Config) -> ClassifierRegistry:
    """The classifier files in use, with core and installed packages' names kept."""
    return instance_registry(config.classifiers_dir, config.packages_dir)


def _unused_files(config: Config) -> dict[str, str]:
    """Each classifier file another file's name keeps out of use, with its notice."""
    return {
        file: (
            f"`classifiers/{file}` is {NOT_USED}. `classifiers/{winner}` has the name "
            f"`{name}`. Settings, then Classifiers, on the web page lists both; to use "
            "this one ask me to give it another name, or delete it."
        )
        for file, (name, winner) in _registry(config).unused().items()
    }


def _jev_without_a_key(config: Config) -> str | None:
    """Name each place that asks for ``jev`` while there is no TypeSafe key."""
    if config.typesafe_api_key:
        return None
    models = ClassifierModels(config.models, config.classifiers)
    definitions = _registry(config).scan()
    places = [f"`models.{role}`" for role, m in config.models.items() if m == JEV]
    places += [
        f"`classifiers.{n}`" for n, s in config.classifiers.items() if s.model == JEV
    ]
    places += [f"the `model:` of `{d.name}`" for d in definitions if d.model == JEV]
    if not places:
        return None
    text = (
        f"There is no TypeSafe key, so `{JEV}` can't answer, but it is named in "
        f"{', '.join(places)}. Where it is the first model, the backup answers."
    )
    # With no first model set and no key, the backup is the only one asked.
    dead = [
        f"`{d.name}`"
        for d in definitions
        if models.first(d, keyed=False) in (None, JEV) and models.backup(d.name) == JEV
    ]
    if dead:
        text += (
            f" Nothing can answer {', '.join(dead)}: a safety check among them stops "
            "or asks about everything until you add a key or name another model."
        )
    return text


def _files_that_decide(config: Config) -> str | None:
    """Name each classifier file whose ``model:`` keeps another model from answering."""
    models = ClassifierModels(config.models, config.classifiers)
    keyed = bool(config.typesafe_api_key)
    files = [
        f"`{d.name}` ({d.model}, not {other})"
        for d in _registry(config).scan()
        if (other := models.displaced(d, keyed=keyed))
    ]
    if not files:
        return None
    return (
        "The `model:` line in a classifier's file decides who answers it. It does for "
        f"{', '.join(files)}. To change that, delete the line or set "
        "`classifiers.<name>.model` in config.yaml."
    )


def _names_without_a_file(config: Config) -> str | None:
    """Name each entry under ``classifiers:`` that sets anything for no classifier."""
    known = {d.name for d in _registry(config).scan()}
    names = [f"`{name}`" for name in config.classifiers if name not in known]
    if not names:
        return None
    return (
        f"`classifiers:` in config.yaml sets something for {', '.join(names)}, but no "
        "usable classifier file has that name, so it does nothing. Check the spelling "
        "and the file, or install the package it belongs to."
    )


def _names_no_list(block: dict[str, object] | None) -> bool:
    """Whether a chat's ``tools`` block leaves its list to the default."""
    return block is None or (block is not LOCKED_TOOLS and "set" not in block)


async def _tell(app: "App", text: str) -> bool:
    """Post the notice in the primary thread; see ``Dispatcher.post_notice``."""
    from chief.owner import primary_target

    channel, thread = primary_target(app.config)
    return await app.dispatcher.post_notice(channel, thread, text)


def _read_marker(path: Path) -> dict[str, str]:
    try:
        loaded: Any = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("%s is unreadable; every edited copy is reported", path)
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(key): str(value) for key, value in loaded.items()}


def _write_marker(path: Path, told: dict[str, str]) -> None:
    try:
        path.write_text(json.dumps(told, sort_keys=True))
    except OSError:
        logger.exception("could not save %s; the owner may be told again", path)

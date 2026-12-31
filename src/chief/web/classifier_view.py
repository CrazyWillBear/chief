"""The classifier settings page, read side: what it shows, and never a write.

Each read re-reads ``config.yaml`` and the classifier folder, so the page shows what
is on disk now. ``classifier_page`` is the only writer.
"""

import difflib
import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from chief.classifier_defs import ClassifierDef, parse_definition, problems
from chief.classifier_files import (
    Record,
    digest,
    load_records,
    shipped_sources,
    split_model,
    version_of,
)
from chief.classifier_files import read as read_file
from chief.classifier_models import JEV, SCREEN_CLASSIFIER, ClassifierModels
from chief.classifiers import Classifier
from chief.config import Config, ConfigError, load_config
from chief.persistence.models import MonitorRow
from chief.pkg.loader import PackageLibrary
from chief.registry_apply import load_installed


class Words(NamedTuple):
    """How the page names one classifier and what its answers do."""

    title: str
    decides: str
    yes_does: str
    unanswered: str


# The four core and bundled classifiers, in the order the page lists them first.
WORDS: dict[str, Words] = {
    "injection-screen": Words(
        "Injection screen",
        "Whether incoming text tries to give chief orders.",
        "Withholds the text.",
        "The text is withheld.",
    ),
    "tool-approval": Words(
        "Auto mode checks",
        "Whether a tool call carries a risk you should see first.",
        "Asks you to approve the call.",
        "You get an approval card.",
    ),
    "wake-judge": Words(
        "Watch conditions",
        "Whether a new message meets what a watch waits for.",
        "Wakes chief.",
        "The watch doesn't wake chief.",
    ),
    "memory-relevance": Words(
        "Memory recall",
        "Whether a note from your vault is worth opening.",
        "Points chief to the note.",
        "The note isn't brought up.",
    ),
}
_FIRST = tuple(WORDS)
_OWN_UNANSWERED = "A watch on it doesn't wake chief."
_OTHER_UNANSWERED = "Whatever uses it gets no answer."
_REQUEST = (
    "Set up a watch that uses the classifier `{name}` and wakes this chat when it "
    "answers `{yes}`. Ask me whose messages it may read."
)
_NO_COPY = "There is no copy in the classifiers folder. Restore lays down core's text."
_NOT_UTF8 = "Not UTF-8, so chief can't read it. Restore lays down core's text."


def config_version(path: Path) -> str:
    """Hash config.yaml's bytes, for a save to name; "" when there is no file."""
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


@dataclass(frozen=True)
class Snapshot:
    """What one read found on disk.

    Attributes:
        config: The config in force; the boot config when config.yaml won't read.
        problem: Why config.yaml would not read; "" when it did.
        version: config.yaml's hash, for a save to name.
        installed: Core's and the installed packages' shipped files, by file name.
        available: Every package's shipped files, by file name.
    """

    config: Config
    problem: str
    version: str
    installed: dict[str, tuple[str, Path]]
    available: dict[str, tuple[str, Path]]


@dataclass(frozen=True)
class Entry:
    """One file the page lists: a folder copy, a shipped source, or both.

    Attributes:
        file: The file name, the key a save names.
        copy: The folder's copy, if there is one.
        origin: ``yours``, ``chief`` or the package's folder name.
        removed: True when only an uninstalled package ships the file.
        source: The shipped file, if core or an installed package ships it.
        shipped: The shipped file's text.
    """

    file: str
    copy: Path | None
    origin: str
    removed: bool
    source: Path | None
    shipped: str | None


@dataclass(frozen=True)
class _Facts:
    """What every row is read against."""

    keyed: bool
    models: ClassifierModels
    records: dict[str, Record]
    newest: dict[str, dict[str, Any]]
    watches: list[MonitorRow]


class ClassifierView:
    """Reads the classifier settings page's state from disk and the classifier."""

    def __init__(
        self,
        classifier: Classifier,
        config: Config,
        folder: Path,
        config_path: Path,
        code: Path,
        cloned: Path,
        registry: Path,
        default_model: Callable[[], str],
    ) -> None:
        """Set up the view.

        Args:
            classifier: The running classifier; its ``typesafe`` says whether there
                is a key, and its models are the ones in use.
            config: The boot config, read back when config.yaml will not load.
            folder: The classifiers folder (``config.classifiers_dir``).
            config_path: config.yaml.
            code: The checkout, whose ``core-classifiers`` core's files are in.
            cloned: The cloned packages folder.
            registry: The installed-packages registry.
            default_model: The default model, as the classifier asks it.
        """
        self._classifier = classifier
        self._boot = config
        self._folder = folder
        self._config_path = config_path
        self._code = code
        self._cloned = cloned
        self._registry = registry
        self._default_model = default_model

    @property
    def folder(self) -> Path:
        """The classifiers folder the page saves into."""
        return self._folder

    @property
    def config_path(self) -> Path:
        """The config file the page saves into."""
        return self._config_path

    def load(self, snap: Snapshot, file: str) -> "Loaded | None":
        """Read one listed file as a save reads it; None if it isn't listed."""
        entry = next((e for e in self.entries(snap) if e.file == file), None)
        return None if entry is None else _load(entry)

    def snapshot(self) -> Snapshot:
        """Read the config and what core and the packages ship, as they are now."""
        try:
            config = load_config(self._config_path)
            version, problem = config_version(self._config_path), ""
        except (ConfigError, yaml.YAMLError, OSError) as exc:
            config, version, problem = self._boot, "", str(exc) or type(exc).__name__
        packages = PackageLibrary((config.packages_dir, self._cloned)).scan()
        installed_names = load_installed(self._registry).keys()
        return Snapshot(
            config=config,
            problem=problem,
            version=version,
            installed=shipped_sources(
                self._code, [p.path for p in packages if p.name in installed_names]
            ),
            available=shipped_sources(self._code, [p.path for p in packages]),
        )

    def entries(self, snap: Snapshot) -> list[Entry]:
        """List the files the page shows: the folder's, and the installed shipped."""
        copies = {
            path.name: path
            for path in self._folder.glob("*.md")
            if path.is_file() and path.name != "README.md"
        }
        found = []
        for file in set(copies) | set(snap.installed):
            copy = copies.get(file)
            if file in snap.installed:
                origin, source = snap.installed[file]
                removed = False
            elif file in snap.available:
                origin, _ = snap.available[file]
                source, removed = None, True
            else:
                origin, source, removed = "yours", None, False
            shipped = read_file(source) if source is not None else None
            found.append(Entry(file, copy, origin, removed, source, shipped))
        return sorted(found, key=_listing_order)

    def read(
        self, runs: list[dict[str, Any]], watches: list[MonitorRow]
    ) -> dict[str, Any]:
        """Build the page's state.

        Args:
            runs: The classifier runs in the last week, oldest first or not.
            watches: Every monitor, disabled ones included.

        Returns:
            The reply: the models, the week, the config version, any problem, the
            notices, and one row per file.
        """
        snap = self.snapshot()
        config = snap.config
        keyed = self._classifier.typesafe is not None
        models = ClassifierModels(config.models, config.classifiers)
        facts = _Facts(
            keyed=keyed,
            models=models,
            records=load_records(self._folder),
            newest=_newest(runs),
            watches=watches,
        )
        rows = [self._row(snap, entry, facts) for entry in self.entries(snap)]
        names = [
            *config.models.values(),
            *config.provider_aliases,
            self._default_model(),
            *(row["model"] for row in rows),
        ]
        if keyed:
            names.append(JEV)
        return {
            "keyed": keyed,
            "judge": config.models.get("classifier", ""),
            "backup": config.models.get("classifier_backup", ""),
            "default_model": self._default_model(),
            "models": list(dict.fromkeys(name for name in names if name)),
            "week": {
                "runs": len(runs),
                "backup": sum(bool(run["backup"]) for run in runs),
                "unanswered": sum(run["model"] is None for run in runs),
            },
            "config_version": snap.version,
            "problem": snap.problem,
            "notices": self._notices(snap, facts, rows),
            "classifiers": rows,
        }

    def _row(self, snap: Snapshot, entry: Entry, facts: _Facts) -> dict[str, Any]:
        loaded = _load(entry)
        base, usable, text = loaded.base, loaded.usable, loaded.text
        name = base.name if base is not None else Path(entry.file).stem
        words = _words(entry.origin, name, base)
        record = facts.records.get(entry.file)
        edited, update, by_hand = _flags(text, entry.shipped, record)
        first = backup = ""
        if base is not None:
            order = self._classifier.order(base)
            first, backup = order[0], order[-1]
        settings = facts.models.settings(name)
        file_model = loaded.definition.model if loaded.definition is not None else None
        row: dict[str, Any] = {
            "file": entry.file,
            "name": name,
            "version": version_of(text) if text is not None else "",
            "origin": entry.origin,
            "removed": entry.removed,
            "problem": loaded.problem,
            "title": words.title,
            "decides": words.decides,
            "yes_does": words.yes_does,
            "unanswered": words.unanswered,
            "model": settings.model or file_model or "",
            "first": first,
            "backup": backup,
            "scored": facts.keyed and first == JEV,
            "checks": _checks(usable, loaded.shipped, settings.thresholds),
            "body": usable.prompt if usable is not None else "",
            "labels": list(usable.labels) if usable is not None else [],
            "counts_as_yes": (usable.counts_as_yes or "") if usable is not None else "",
            "has_checks": usable is not None and bool(usable.checks),
            "edited": edited,
            "update": update,
            "by_hand": by_hand,
            "added": list(record.added) if record is not None else [],
            "diff": _diff(text, entry.shipped) if usable is not None else "",
            "last": _last(facts.newest.get(name)),
            "watches": [
                f"#{watch.id} {watch.description}"
                for watch in watches_on(name, facts.watches)
            ],
            "request": _request(entry.origin, usable),
        }
        if name == SCREEN_CLASSIFIER:
            default = snap.config.typesafe_screen_threshold
            value = settings.threshold if settings.threshold is not None else default
            row["screen"] = {"value": value, "default": default}
        return row

    def _notices(
        self, snap: Snapshot, facts: _Facts, rows: list[dict[str, Any]]
    ) -> list[str]:
        notices = []
        if snap.problem:
            notices.append(
                "Chief can't read config.yaml, so this page shows the config from "
                f"boot and saves are off: {snap.problem}"
            )
        if not facts.keyed and any(row["first"] == JEV for row in rows):
            notices.append(
                "No TypeSafe key is set, so jev classifiers are asked with their "
                "backup instead."
            )
        jev_runs = [
            facts.newest[row["name"]]
            for row in rows
            if row["first"] == JEV and row["name"] in facts.newest
        ]
        latest = max(jev_runs, key=_when, default=None)
        if latest is not None and (latest["backup"] or latest["model"] is None):
            outcome = "its backup answered" if latest["backup"] else "no model answered"
            notices.append(
                f"jev failed at {_when(latest):%Y-%m-%d %H:%M} UTC; {outcome}."
            )
        for row in rows:
            run = facts.newest.get(row["name"])
            if run is not None and run["model"] is None:
                notices.append(
                    f"{row['title']} got no answer at {_when(run):%Y-%m-%d %H:%M} UTC."
                )
            if not facts.keyed and row["first"] == JEV and row["backup"] == JEV:
                notices.append(
                    f"{row['title']} asks only jev, and there is no TypeSafe key, "
                    "so nothing answers it."
                )
        if ClassifierModels(snap.config.models, snap.config.classifiers) != (
            self._classifier.models
        ):
            notices.append(
                "The saved models differ from the ones in use; they apply at the next "
                "save here or restart."
            )
        return notices


def watches_on(name: str, watches: list[MonitorRow]) -> list[MonitorRow]:
    """The watches that ask the classifier of this name."""
    return [
        watch
        for watch in watches
        if watch.predicate.get("kind") == "classifier"
        and watch.predicate.get("classifier") == name
    ]


def _listing_order(entry: Entry) -> tuple[int, str]:
    """The four shipped classifiers first, then by file name."""
    stem = Path(entry.file).stem
    return (_FIRST.index(stem) if stem in WORDS else len(_FIRST), entry.file)


def _newest(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The newest run of each classifier, by name."""
    newest: dict[str, dict[str, Any]] = {}
    for run in sorted(runs, key=_when):
        newest[run["classifier"]] = run
    return newest


def _when(run: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(run["ts"])


def _last(run: dict[str, Any] | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {"model": run["model"], "backup": run["backup"], "ts": run["ts"]}


def _utf8(path: Path) -> bool:
    try:
        path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


@dataclass(frozen=True)
class Loaded:
    """One listed file as it reads now.

    Attributes:
        entry: The file's entry.
        text: The folder copy's text; None when there is no copy.
        definition: The copy's definition, when it parses.
        problem: Why the copy is broken; "" when it is usable.
        shipped: The shipped file's definition, if core or a package ships it.
    """

    entry: Entry
    text: str | None
    definition: ClassifierDef | None
    problem: str
    shipped: ClassifierDef | None

    @property
    def usable(self) -> ClassifierDef | None:
        """The copy's definition when it reads; a broken copy has none."""
        return None if self.problem else self.definition

    @property
    def base(self) -> ClassifierDef | None:
        """The definition the file is worked out from: its copy, else core's."""
        return self.definition if self.definition is not None else self.shipped


def _load(entry: Entry) -> Loaded:
    shipped = (
        parse_definition(entry.source, entry.shipped)
        if entry.source is not None and entry.shipped is not None
        else None
    )
    text, definition, problem = _copy(entry.copy, shipped)
    return Loaded(entry, text, definition, problem, shipped)


def _copy(
    path: Path | None, shipped: ClassifierDef | None
) -> tuple[str | None, ClassifierDef | None, str]:
    """Read a folder copy: its text, its definition, and why it is broken, if it is."""
    if path is None:
        return None, None, _NO_COPY
    text = read_file(path)
    if not _utf8(path):
        return text, None, _NOT_UTF8
    definition = parse_definition(path, text)
    found = problems(path)
    if found:
        return text, definition, "; ".join(found)
    if definition is None:
        return text, None, "It doesn't parse."
    if not definition.labels and not definition.checks:
        return text, definition, "It needs labels, or checks to decide with."
    if shipped is not None and definition.name != shipped.name:
        return (
            text,
            definition,
            (f"It declares the name {definition.name}, but core ships {shipped.name}."),
        )
    return text, definition, ""


def _words(origin: str, name: str, base: ClassifierDef | None) -> Words:
    if origin == "yours":
        yes = base.counts_as_yes if base else None
        return Words(
            name,
            (base.prompt.strip().splitlines() or [base.description])[0] if base else "",
            f"“{yes}” counts as yes and wakes a watch on it." if yes else "",
            _OWN_UNANSWERED,
        )
    if name in WORDS:
        return WORDS[name]
    return Words(name, base.description if base else "", "", _OTHER_UNANSWERED)


def _checks(
    usable: ClassifierDef | None,
    shipped: ClassifierDef | None,
    thresholds: dict[str, float],
) -> list[dict[str, Any]]:
    if usable is None:
        return []
    shipped_by_name = {check.name: check for check in shipped.checks} if shipped else {}
    return [
        {
            "name": check.name,
            "question": check.question,
            "value": thresholds.get(check.name, check.threshold),
            "shipped": (
                shipped_by_name[check.name].threshold
                if check.name in shipped_by_name
                else check.threshold
            ),
        }
        for check in usable.checks
    ]


def _flags(
    text: str | None, shipped: str | None, record: Record | None
) -> tuple[bool, bool, bool]:
    """Whether the copy is edited, needs core's update, or was changed by hand."""
    if text is None:
        return False, False, False
    edited = update = False
    if shipped is not None:
        edited = digest(text) != digest(shipped)
        update = edited and (record is None or record.digest != digest(shipped))
    by_hand = (
        record is not None
        and not update
        and digest(text) != (record.wrote or record.digest)
    )
    return edited, update, by_hand


def _diff(text: str | None, shipped: str | None) -> str:
    """The copy's diff to core's text, yours first, without the model lines."""
    if text is None or shipped is None:
        return ""
    yours = "".join(split_model(text)[::2])
    chiefs = "".join(split_model(shipped)[::2])
    return "".join(
        difflib.unified_diff(
            yours.splitlines(keepends=True),
            chiefs.splitlines(keepends=True),
            "yours",
            "chief's",
        )
    )


def _request(origin: str, usable: ClassifierDef | None) -> str:
    if origin != "yours" or usable is None or usable.counts_as_yes is None:
        return ""
    return _REQUEST.format(name=usable.name, yes=usable.counts_as_yes)

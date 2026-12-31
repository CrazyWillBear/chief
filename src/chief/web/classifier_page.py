"""The classifier settings page's write side: the only code that changes a classifier.

Every save is planned whole first (``_plan``): each value is checked and each new
file text is built before anything is written. ``preview`` returns that plan;
``save`` writes it, once the owner has agreed to any weaker wording.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from chief import classifier_files as cf
from chief.audit import AuditLog
from chief.classifier_defs import NOT_USED, ClassifierDef
from chief.classifier_models import JEV, SCREEN_CLASSIFIER, ClassifierModels
from chief.classifiers import Classifier
from chief.config import ClassifierSettings, Config, ConfigError, load_config
from chief.config.write import edit_classifiers
from chief.persistence.models import MonitorRow
from chief.policy import Audience
from chief.web.classifier_edits import (
    OWN_ONLY,
    effective,
    in_range,
    own_edit,
    reword,
    role_change,
    sentences,
    valid,
    wording_changes,
    wording_of,
)
from chief.web.classifier_view import ClassifierView, Loaded, watches_on
from chief.web.classifier_words import (
    NEW_WORDING,
    NO_BACKUP,
    alone,
    guards,
    raised,
    unscored,
)
from chief.web.json_routes import Refusal

_NAME = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_STALE = (
    "{} changed since you started editing. Press Undo, then make your change again."
)
_RESERVED = {"readme"}


class RowDraft(BaseModel):
    """One file's changes. None leaves a field as it is; "" unsets a model."""

    model_config = ConfigDict(extra="forbid", strict=True)

    version: str
    model: str | None = None
    threshold: float | None = None
    thresholds: dict[str, float] = Field(default_factory=dict)
    body: str | None = None
    questions: dict[str, str] = Field(default_factory=dict)
    answers: list[str] | None = None
    yes: str | None = None


class Draft(BaseModel):
    """A save: the versions it starts from, and what it changes."""

    model_config = ConfigDict(extra="forbid", strict=True)

    config_version: str
    judge: str | None = None
    backup: str | None = None
    classifiers: dict[str, RowDraft] = Field(default_factory=dict)
    agreed: str = ""


@dataclass
class _Plan:
    """What a draft would change, checked and built before anything is written.

    Attributes:
        roles: The ``models`` roles to set; None removes one.
        own: The ``classifiers`` entries to set; None removes one.
        texts: Each changed file's new text, with the text core shipped for it.
        defs: Each changed file's new definition, once it has checked out.
        changes: One sentence per change.
        unscored: The models that answer instead of Jev, and their classifiers'
            titles, for those with scores and those without.
        raised: One sentence per raised score.
        reworded: One sentence per new wording.
        alone: One sentence per way a classifier loses its backup.
        weaker: All of those, in the order the page warns in.
        rows: The first model and whether it is scored, per loaded file.
        audited: What each changed classifier's save is audited with, by name.
    """

    roles: dict[str, str | None] = field(default_factory=dict)
    own: dict[str, ClassifierSettings | None] = field(default_factory=dict)
    texts: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    defs: dict[str, ClassifierDef] = field(default_factory=dict)
    changes: list[str] = field(default_factory=list)
    unscored: list[tuple[str, str, bool]] = field(default_factory=list)
    raised: list[str] = field(default_factory=list)
    reworded: list[str] = field(default_factory=list)
    alone: list[str] = field(default_factory=list)
    weaker: list[str] = field(default_factory=list)
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    audited: dict[str, dict[str, Any]] = field(default_factory=dict)


class ClassifierPage:
    """Checks, audits and applies the changes the settings page asks for."""

    def __init__(
        self,
        view: ClassifierView,
        classifier: Classifier,
        audit: AuditLog,
        audience: Audience,
    ) -> None:
        """Set up the writer.

        Args:
            view: The read side; its folder and config path are the ones written.
            classifier: The running classifier; a saved model change is set on it.
            audit: The audit log each change is recorded in.
            audience: Tells whether a chat reaches only the owner.
        """
        self._view = view
        self._classifier = classifier
        self._audit = audit
        self._audience = audience

    def preview(
        self, draft: Draft, watches: list[MonitorRow] | None = None
    ) -> dict[str, Any]:
        """Say what a save would change and weaken. Writes nothing."""
        plan = self._plan(draft, watches or [])
        return {"changes": plan.changes, "weaker": plan.weaker, "rows": plan.rows}

    def save(self, draft: Draft, watches: list[MonitorRow] | None = None) -> str:
        """Apply a draft.

        Returns:
            The weaker sentences, joined by newlines, when the owner has not agreed
            to them yet; nothing is written then. "" once the draft is saved.

        Raises:
            Refusal: When a change can't be made as asked. If the models and scores
                were saved and a file then fails, the refusal says so.
        """
        plan = self._plan(draft, watches or [])
        if plan.weaker and "\n".join(plan.weaker) != draft.agreed:
            return "\n".join(plan.weaker)
        if plan.roles:
            self._record("save", "models", models=plan.roles)
        for name, fields in plan.audited.items():
            self._record("save", name, **fields)
        if plan.roles or plan.own:
            self._write_config(plan.roles, plan.own)
        for file, (text, shipped) in plan.texts.items():
            try:
                cf.save_text(
                    self._view.folder,
                    file,
                    text,
                    version=draft.classifiers[file].version,
                    shipped=shipped,
                )
            except (ValueError, OSError) as exc:
                said = (
                    "The models and scores were saved, but "
                    if plan.roles or plan.own
                    else ""
                )
                raise Refusal(f"{said}{file} wasn't saved: {exc}") from exc
        return ""

    def restore(self, file: str, version: str) -> None:
        """Lay down core's text for a file, keeping the owner's copy first."""
        loaded = self._current(file, version)
        if loaded.entry.shipped is None:
            raise Refusal(f"Core doesn't ship {file}, so there is nothing to restore.")
        self._record("restore", _name(file, loaded), wording=True)
        try:
            cf.restore(self._view.folder, file, loaded.entry.shipped)
        except (OSError, ValueError) as exc:
            raise Refusal(f"{file} wasn't restored: {exc}") from exc

    def keep(self, file: str, version: str) -> None:
        """Keep the owner's copy of a file that core has updated."""
        loaded = self._current(file, version)
        row = self._row(file)
        if loaded.entry.shipped is None or row["problem"] or not row["update"]:
            raise Refusal(f"There is no update from core to keep for {file}.")
        self._record("keep", _name(file, loaded), wording=False)
        try:
            cf.keep_mine(self._view.folder, file, loaded.entry.shipped)
        except (OSError, ValueError) as exc:
            raise Refusal(f"{file} wasn't kept: {exc}") from exc

    def seen(self, file: str, version: str) -> None:
        """Stop pointing out the checks an update added to a file."""
        loaded = self._current(file, version)
        self._record("seen", _name(file, loaded), wording=False)
        try:
            cf.see_added(self._view.folder, file)
        except OSError as exc:
            raise Refusal(f"{file} wasn't changed: {exc}") from exc

    def create(
        self,
        name: str,
        question: str,
        answers: list[str],
        yes: str,
        model: str | None,
    ) -> None:
        """Make a new classifier of the owner's, with its answers and model."""
        if not _NAME.match(name):
            raise Refusal(
                "A name is lower-case letters, digits and dashes, starting with a "
                "letter, up to 40 characters."
            )
        if self._taken(name):
            raise Refusal(f"“{name}” is taken. Pick another name.")
        body, labels, yes = wording_of(question, answers, yes)
        if model:
            _model(model, self._allowed())
        meta = {
            "name": name,
            "description": "Made on the Settings page.",
            "labels": labels,
            "counts_as_yes": yes,
        }
        try:
            text = cf.custom_text(meta, body)
            self._record("create", name, models=model, wording=True)
            cf.create_text(self._view.folder, f"{name}.md", text)
        except (ValueError, OSError) as exc:
            raise Refusal(f"{name} wasn't created: {exc}") from exc
        if model:
            try:
                self._write_config({}, {name: ClassifierSettings(model=model)})
            except Refusal:
                cf.remove(self._view.folder, f"{name}.md")
                raise

    def watches_on(self, file: str, watches: list[MonitorRow]) -> list[MonitorRow]:
        """The watches a delete of this file takes with it.

        None when another file has the same name, as they go on with that one.
        """
        name = _name(file, self._lookup(file))
        return [] if self._namesake(file, name) else watches_on(name, watches)

    def delete_question(self, file: str, watches: list[MonitorRow]) -> str:
        """Say what deleting the file does, for the owner to agree to."""
        loaded = self._lookup(file)
        _own_or_removed(file, loaded)
        kept = f"A copy of {file} is kept under kept/."
        name = _name(file, loaded)
        if other := self._namesake(file, name):
            return (
                f"Delete {file}? {other} is also named {name}, so the settings and "
                f"watches of {name} stay. {kept}"
            )
        mine = self.watches_on(file, watches)
        if not mine:
            return f"Delete {file}? {kept}"
        ids = ", ".join(f"#{w.id} {w.description}" for w in mine)
        return f"Deleting {file} also deletes {ids}. {kept}"

    def check(self, file: str, version: str) -> None:
        """Refuse unless the file is still the version the owner began from."""
        self._current(file, version)

    def delete(self, file: str, version: str, watches: list[MonitorRow]) -> None:
        """Delete a file, keeping a copy, and drop its config entry if it has one.

        The entry stays when another file has the same name, as it is that one's too.
        """
        loaded = self._current(file, version)
        _own_or_removed(file, loaded)
        name = _name(file, loaded)
        shared = self._namesake(file, name) is not None
        ids = [w.id for w in self.watches_on(file, watches)]
        self._record("delete", name, watches=ids, wording=True)
        try:
            cf.remove(self._view.folder, file)
        except (OSError, ValueError) as exc:
            raise Refusal(f"{file} wasn't deleted: {exc}") from exc
        if not shared and name in self._config().classifiers:
            self._write_config({}, {name: None})

    def _plan(self, draft: Draft, watches: list[MonitorRow]) -> _Plan:
        snap = self._view.snapshot()
        if snap.problem:
            raise Refusal(
                f"config.yaml won't load, so nothing can be saved: {snap.problem}"
            )
        if draft.config_version != snap.version:
            raise Refusal(_STALE.format("config.yaml"))
        cfg = snap.config
        state = self._state()
        allowed = set(state["models"])
        rows = {row["file"]: row for row in state["classifiers"]}
        loaded = {file: self._view.load(snap, file) for file in rows}
        # Settings are saved by name, so a copy of a shipped one is guarded as it is.
        shipped = {Path(file).stem for file in snap.available} | {
            row["name"] for row in rows.values() if row["origin"] != "yours"
        }
        guarded = {
            file: self._guards(row, shipped, watches) for file, row in rows.items()
        }
        plan = _Plan()
        keyed = self._classifier.typesafe is not None
        unset = state["unset"]
        # Without a key, an unset judge asks the backup, which the draft may move.
        judge = unset["judge"]
        if not keyed and draft.backup is not None:
            judge = draft.backup or unset["backup"]
        for role, value, asked, then in (
            ("classifier", draft.judge, unset["judge"], judge),
            ("classifier_backup", draft.backup, unset["backup"], unset["backup"]),
        ):
            if value is None:
                continue
            current = cfg.models.get(role) or None
            new = _model(value, allowed)
            if new != current:
                plan.roles[role] = new
                plan.changes.append(role_change(role, current, new, asked, then))
        settled: dict[str, ClassifierSettings] = {}
        for file, change in draft.classifiers.items():
            row, now_loaded = rows.get(file), loaded.get(file)
            if row is None or now_loaded is None:
                raise Refusal(f"{file} isn't one the page lists.")
            if change.version != row["version"]:
                raise Refusal(_STALE.format(file))
            if row["unused"]:
                raise Refusal(
                    f"{file} is {NOT_USED}, so there is nothing to save for it."
                )
            settled[row["name"]] = self._settle(
                plan, cfg, row, now_loaded, change, allowed, watches, guarded[file]
            )
        after = ClassifierModels(
            {
                key: value
                for key, value in {**cfg.models, **plan.roles}.items()
                if value
            },
            {**cfg.classifiers, **settled},
        )
        for file, row in rows.items():
            current_file = loaded[file]
            if row["unused"] or current_file is None or current_file.base is None:
                continue
            later_def = plan.defs.get(file, current_file.base)
            before = self._classifier.order(current_file.base)
            later = self._classifier.order(later_def, models=after)
            plan.rows[file] = {"first": later[0], "scored": keyed and later[0] == JEV}
            if guarded[file] and len(before) == 2 and len(later) == 1:
                # A change to the global pair takes the backup from all who inherit.
                inherits = not (after.settings(row["name"]).model or later_def.model)
                plan.alone.append(
                    NO_BACKUP
                    if plan.roles and inherits
                    else alone(row["title"], row["unanswered"])
                )
            if guarded[file] and keyed and before[0] == JEV and later[0] != JEV:
                scored = "screen" in row or bool(row["checks"])
                plan.unscored.append((later[0], row["title"], scored))
        jev: list[str] = []
        if plan.unscored:
            models = [model for model, _, _ in plan.unscored]
            titles = [title for _, title, scored in plan.unscored if scored]
            jev = [unscored(models, titles)]
        said = [*jev, *plan.raised, *plan.reworded, *plan.alone]
        plan.weaker = list(dict.fromkeys(said))
        return plan

    def _settle(
        self,
        plan: _Plan,
        cfg: Config,
        row: dict[str, Any],
        loaded: Loaded,
        change: RowDraft,
        allowed: set[str],
        watches: list[MonitorRow],
        guarded: bool,
    ) -> ClassifierSettings:
        """Work out one drafted file's settings and text, adding them to the plan."""
        file, name, title = row["file"], row["name"], row["title"]
        now = cfg.classifiers.get(name, ClassifierSettings())
        model = now.model if change.model is None else _model(change.model, allowed)
        threshold = _threshold(cfg, name, now, change)
        checks = {c.name: c for c in loaded.usable.checks} if loaded.usable else {}
        thresholds = dict(now.thresholds)
        for check, value in change.thresholds.items():
            if check not in checks:
                raise Refusal(f"{check} isn't a check of {name}.")
            in_range(value)
            # A score set to the file's own is no override: drop it. One the draft
            # doesn't name stays as the owner wrote it.
            if value == checks[check].threshold:
                thresholds.pop(check, None)
            else:
                thresholds[check] = value
        settled = ClassifierSettings(
            model=model, threshold=threshold, thresholds=thresholds
        )

        text, body = loaded.text, change.body
        said: list[str] = []
        mine = loaded.entry.origin == "yours" and body is not None
        if mine or change.answers is not None or change.yes is not None:
            used = watches_on(name, watches)
            text, body, said = own_edit(
                file, name, loaded, body, change.answers, change.yes, used
            )
        if body is not None or change.questions:
            if text is None or loaded.problem:
                raise Refusal(f"{file} doesn't read, so its wording can't change.")
            text = reword(file, text, body, change.questions, set(checks))
        wording = text != loaded.text
        if change.model == "" and text is not None:
            rest, model_line, body = cf.split_model(text)
            if model_line:
                text = rest + body
                plan.changes.append(f"{title}: model line removed from the file.")
        if text is not None and text != loaded.text:
            plan.defs[file] = valid(self._view.folder, file, text)
            plan.texts[file] = (text, loaded.entry.shipped)
        if wording:
            plan.changes.extend(wording_changes(title, loaded, plan.defs[file], said))
            if guarded:
                plan.reworded.append(NEW_WORDING)

        answering = self._classifier.definition(name)
        before = effective(name, answering, now, cfg)
        after = effective(name, answering, settled, cfg)
        if guarded:
            plan.raised.extend(
                raised(name, k, before[k], after[k])
                for k in before
                if after[k] > before[k]
            )
        if settled != now:
            plan.own[name] = None if settled == ClassifierSettings() else settled
            plan.changes.extend(sentences(name, title, now, settled, before, after))
        if settled != now or wording or file in plan.texts:
            scores: dict[str, float] = dict(thresholds)
            if threshold is not None:
                scores["threshold"] = threshold
            plan.audited[name] = {
                "models": model,
                "scores": scores,
                "checks": sorted(checks),
                "wording": wording,
            }
        return settled

    def _guards(
        self, row: dict[str, Any], shipped: set[str], watches: list[MonitorRow]
    ) -> bool:
        relied = any(
            not self._audience(watch.wake_channel, watch.wake_thread)
            for watch in watches_on(row["name"], watches)
        )
        own = row["origin"] == "yours" and row["name"] not in shipped
        return guards(row["name"], own=own, relied=relied)

    def _write_config(
        self,
        roles: dict[str, str | None],
        own: dict[str, ClassifierSettings | None],
    ) -> None:
        entries = {
            name: None
            if settings is None
            else {
                "model": settings.model,
                "threshold": settings.threshold,
                "thresholds": settings.thresholds,
            }
            for name, settings in own.items()
        }
        try:
            edit_classifiers(roles, entries, self._view.config_path)
            live = load_config(self._view.config_path)
        except (ConfigError, OSError) as exc:
            raise Refusal(f"config.yaml wasn't saved: {exc}") from exc
        self._classifier.set_models(ClassifierModels(live.models, live.classifiers))

    def _state(self) -> dict[str, Any]:
        return self._view.read([], [])

    def _row(self, file: str) -> dict[str, Any]:
        return next(r for r in self._state()["classifiers"] if r["file"] == file)

    def _lookup(self, file: str) -> Loaded:
        loaded = self._view.load(self._view.snapshot(), file)
        if loaded is None:
            raise Refusal(f"{file} isn't one the page lists.")
        return loaded

    def _namesake(self, file: str, name: str) -> str | None:
        """Another listed file whose classifier has this name, if there is one."""
        snap = self._view.snapshot()
        unused = self._view.unused(snap)
        if file in unused:
            return unused[file][1]
        for entry in self._view.entries(snap):
            loaded = self._view.load(snap, entry.file)
            if entry.file != file and loaded and _name(entry.file, loaded) == name:
                return entry.file
        return None

    def _current(self, file: str, version: str) -> Loaded:
        loaded = self._lookup(file)
        held = loaded.text
        if version != (cf.version_of(held) if held is not None else ""):
            raise Refusal(_STALE.format(file))
        return loaded

    def _config(self) -> Config:
        try:
            return load_config(self._view.config_path)
        except (ConfigError, OSError) as exc:
            raise Refusal(f"config.yaml won't load: {exc}") from exc

    def _allowed(self) -> set[str]:
        return set(self._state()["models"])

    def _taken(self, name: str) -> bool:
        snap = self._view.snapshot()
        known = (
            {Path(f).stem for f in snap.available}
            | {row["name"] for row in self._state()["classifiers"]}
            | set(snap.config.classifiers)
            | _RESERVED
        )
        return name in {known_name.lower() for known_name in known}

    def _record(self, action: str, name: str, **fields: object) -> None:
        self._audit.record(
            "classifier_settings", action=action, classifier=name, **fields
        )


def _name(file: str, loaded: Loaded) -> str:
    return loaded.base.name if loaded.base is not None else Path(file).stem


def _own_or_removed(file: str, loaded: Loaded) -> None:
    if loaded.entry.origin != "yours" and not loaded.entry.removed:
        raise Refusal(OWN_ONLY.format(file))


def _model(value: str, allowed: set[str]) -> str | None:
    if value and value not in allowed:
        raise Refusal(f"{value} isn't a model the page lists.")
    return value or None


def _threshold(
    cfg: Config, name: str, now: ClassifierSettings, change: RowDraft
) -> float | None:
    if change.threshold is None:
        return now.threshold
    if name != SCREEN_CLASSIFIER:
        raise Refusal(f"{name} has no threshold; only the injection screen does.")
    in_range(change.threshold)
    return (
        None if change.threshold == cfg.typesafe_screen_threshold else change.threshold
    )

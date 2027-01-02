"""The config writer: deterministic deep-merge into config.yaml.

styleguide: file-length — every edit of config.yaml, sharing one private round-trip.

Writes go through here (via ``chief.config_apply``, package install scripts and
the sampling policy's :func:`turn_off`) so standard keys are set byte-exactly
instead of retyped by the model — and never appended, which the strict loader
would reject as a duplicate key on the next boot. Each write is a ruamel
round-trip, so the owner's comments and layout survive it, and it is written
(in place) only once the new file loads through the strict loader.
"""

import io
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import CommentMark
from ruamel.yaml.error import YAMLError as RoundTripError
from ruamel.yaml.scalarstring import SingleQuotedScalarString
from ruamel.yaml.tokens import CommentToken

from chief.config.load import load_config, load_raw
from chief.config.schema import OFF, ConfigError, ProfileSpec
from chief.private_file import write_private

logger = logging.getLogger(__name__)

# How the strict loader (PyYAML, YAML 1.1) reads a plain scalar back.
_LOADER = yaml.resolver.Resolver()
_STR_TAG = "tag:yaml.org,2002:str"
_ORDER = "tool_list_order"
_PROFILES = "tool_profiles"
_CLASSIFIERS = "classifiers"
_MODEL_PROFILES = "model_profiles"
_MODELS = "models"


def merge_config(updates: dict[str, Any], path: Path = Path("config.yaml")) -> None:
    """Deep-merge updates into config.yaml, creating it if absent.

    Nested mappings merge key-by-key; every other value is replaced, except a
    list that only gains items is appended to. Comments and layout are kept.

    Args:
        updates: The keys to set.
        path: The config file.

    Raises:
        ConfigError: On a duplicate key, or when the merged config would not
            load; the file is left as it was.
    """
    _edit(path, lambda document: _merge(document, updates, last=True))


def save_default_profile(
    name: str,
    spec: ProfileSpec,
    changed: Sequence[str],
    path: Path = Path("config.yaml"),
) -> None:
    """Write a profile's changed keys, or make it the default one, in one write.

    A profile the file lacks is written whole and made the default. The first
    profile of a file also takes away the keys that profiles replace.

    Args:
        name: The profile.
        spec: What it holds.
        changed: The keys of ``spec`` to write; none makes it the default.
        path: The config file.

    Raises:
        ConfigError: When the result would not load, or the profile in it would
            not work; the file is left as it was.
        OSError: The write failed.
    """

    def works(written: Path) -> None:
        # A broken entry only gets a notice, and would be lost on the next boot.
        config = load_config(written)
        if name not in config.model_profiles:
            why = "; ".join(config.profile_notices)
            raise ConfigError(f"mend model_profiles.{name} in {path} first: {why}")

    def change(document: CommentedMap) -> None:
        loaded = load_raw(path)
        block = loaded.get(_MODEL_PROFILES)
        exists = isinstance(block, Mapping) and name in block
        values = profile_values(spec)
        if exists:
            values = {key: value for key, value in values.items() if key in changed}
        if values:
            _edit_block(document, path, _MODEL_PROFILES, {name: values}, None)
        if not (exists and changed):
            _add(document, "default_profile", pinned(name), last=True)
        if _MODEL_PROFILES not in loaded:
            for key, gone in (
                (_MODELS, ("default", "default_effort")),
                ("compaction", ("limit", "ratio")),
            ):
                if isinstance(document.get(key), CommentedMap):
                    _edit_keys(document, key, dict.fromkeys(gone))

    try:
        _edit(path, change, works)
    except (yaml.YAMLError, RoundTripError) as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc


def profile_values(spec: ProfileSpec) -> dict[str, Any]:
    """The keys of a ``model_profiles`` entry, None for one it leaves out.

    Args:
        spec: What the entry holds.
    """
    return {
        "model": spec.model,
        "effort": spec.effort,
        "autocompact": spec.autocompact or None,
    }


def edit_model_profiles(
    entries: Mapping[str, Mapping[str, Any] | None],
    *,
    default: str | None = None,
    renamed: tuple[str, str] | None = None,
    copied: str | None = None,
    path: Path = Path("config.yaml"),
) -> None:
    """Set, copy, rename or remove ``model_profiles`` entries, in one write.

    Args:
        entries: Each entry's keys by its name (before any rename), or None to
            remove it. A key left out is kept, and one that is None is removed.
        default: The new ``default_profile``; None leaves it alone.
        renamed: An entry's old and new name; it keeps its place and comments.
        copied: The entry a new one starts as a copy of.
        path: The config file, which has a ``model_profiles`` block.

    Raises:
        ConfigError: When the result would not load, a profile that works would
            be lost, or an entry can't be found or shares its settings through a
            YAML anchor; the file is left as it was.
        OSError: The write failed.
    """

    def change(document: CommentedMap) -> None:
        if entries:
            _edit_block(document, path, _MODEL_PROFILES, entries, copied)
        if renamed is not None:
            _rename(document, _MODEL_PROFILES, *renamed)
        if default is not None:
            _add(document, "default_profile", pinned(default), last=True)

    def keeps_all(written: Path) -> None:
        wanted = set(before.model_profiles)
        wanted |= {n for n, v in entries.items() if v is not None}
        wanted -= {n for n, v in entries.items() if v is None}
        if renamed is not None:
            wanted = wanted - {renamed[0]} | {renamed[1]}
        config = load_config(written)
        if wanted - set(config.model_profiles) or (
            default is not None and config.default_profile != default
        ):
            raise ConfigError("; ".join(config.profile_notices))

    try:
        before = load_config(path)
        _edit(path, change, keeps_all)
    except (yaml.YAMLError, RoundTripError) as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc


def _rename(document: CommentedMap, block: str, old: str, new: str) -> None:
    """Give an entry of ``block`` another name where it stands."""
    entries = document.get(block)
    names = {str(key): key for key in entries or {}}
    if old not in names:
        raise ConfigError(f"{block}.{old} can't be found in the file")
    if new in names:
        raise ConfigError(f"{block}.{new} is already there")
    key = names[old]
    at = list(entries).index(key)
    comments = entries.ca.items.pop(key, None)
    entries.insert(at, pinned(new), entries.pop(key))
    if comments is not None:
        entries.ca.items[pinned(new)] = comments


def edit_tool_profiles(
    entries: Mapping[str, Mapping[str, Any] | None],
    order: Sequence[str] | None = None,
    path: Path = Path("config.yaml"),
    *,
    copied: str | None = None,
) -> None:
    """Set or remove ``tool_profiles`` entries, and ``tool_list_order``, in one write.

    Entries not named, and every comment outside a removed line, are kept.

    Args:
        entries: Each entry's keys by its name, or None to remove the entry. A
            key left out is kept, and one that is None or empty is removed.
        order: The new ``tool_list_order``; None leaves it alone.
        path: The config file.
        copied: The entry a new one starts as a copy of, comments too; None
            starts it empty.

    Raises:
        ConfigError: When the result would not load, an entry to remove or copy
            can't be found, or one shares what would change through a YAML anchor;
            the file is left as it was.
        OSError: The write failed.
    """

    def change(document: CommentedMap) -> None:
        if entries:
            _edit_block(document, path, _PROFILES, entries, copied)
        if order is not None:
            after = _next_key(document, _ORDER) if _ORDER in document else None
            below = _cut_below(document, _ORDER) if _ORDER in document else ""
            document[_ORDER] = pinned(list(order))
            _put_above(document, after, below)

    try:
        _edit(path, change)
    except (yaml.YAMLError, RoundTripError) as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc


def edit_classifiers(
    roles: Mapping[str, str | None],
    own: Mapping[str, Mapping[str, Any] | None],
    path: Path = Path("config.yaml"),
) -> None:
    """Set or remove the classifier models and ``classifiers`` entries, in one write.

    Args:
        roles: The ``models`` roles to set (``classifier``, ``classifier_backup``),
            or None to remove one; a role left out is kept.
        own: Each classifier's keys (``model``, ``threshold``, ``thresholds``) by
            name, or None to remove its entry. A key left out is kept, one that is
            None or empty is removed, and an entry with nothing left is removed.
        path: The config file.

    Raises:
        ConfigError: When the result would not load, an entry to remove can't be
            found, or an entry shares its settings through a YAML anchor with
            another one; the file is left as it was.
        OSError: The write failed.
    """

    def change(document: CommentedMap) -> None:
        if roles:
            _edit_keys(document, _MODELS, roles)
        if own:
            _edit_block(document, path, _CLASSIFIERS, own, None, skip=(_MODELS,))

    try:
        _edit(path, change)
    except (yaml.YAMLError, RoundTripError) as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc


def _edit_block(
    document: CommentedMap,
    path: Path,
    block: str,
    entries: Mapping[str, Mapping[str, Any] | None],
    copied: str | None,
    *,
    skip: Sequence[str] = (),
) -> None:
    """Edit named entries of a block, refusing one that shares its settings."""
    drop_empty = block == _CLASSIFIERS
    _check_names(block, document, load_raw(path), entries, copied)
    kept = _others(document, block, entries, skip)
    _edit_entries(document, block, entries, copied, drop_empty=drop_empty)
    now = _others(document, block, entries, skip)
    if shared := [key for key in kept if kept[key] != now.get(key)]:
        raise ConfigError(
            f"{', '.join(shared)} would change too, as it shares its "
            "settings through a YAML anchor; write each one out in the "
            "file first"
        )


def _edit_keys(document: CommentedMap, block: str, values: Mapping[str, Any]) -> None:
    """Set or remove keys of a block; one left empty goes, and its comments stay."""
    present = block in document
    after = _next_key(document, block) if present else None
    # Read first: what rides on a removed key goes with it.
    kept = _comments(document, block) if present else ""
    below = _cut_below(document, block) if present else ""
    node = document[block] if present else CommentedMap()
    _set_keys(node, values)
    if node:
        if not present:
            _add(document, block, node, last=True)
    elif present:
        del document[block]
        below = kept
    _put_above(document, after, below)


def _comments(document: CommentedMap, block: str) -> str:
    """Every comment of a block of plain values, a line each."""
    node = document[block]
    slots = [document.ca.items.get(block), *map(node.ca.items.get, node)]
    return "".join(
        f"{line.strip()}\n"
        for slot in slots
        for part in slot or ()
        for token in (part if isinstance(part, list) else [part] if part else [])
        for line in token.value.splitlines()
        if line.strip().startswith("#")
    )


def _check_names(
    block: str,
    document: CommentedMap,
    loaded: Mapping[str, Any],
    entries: Mapping[str, Mapping[str, Any] | None],
    copied: str | None,
) -> None:
    """Refuse a name that ruamel and the strict loader don't both find, or neither."""
    # An unquoted `yes` is a text to ruamel, and True to the strict loader.
    here, there = (
        {str(key) for key in found} if isinstance(found, Mapping) else set()
        for found in (document.get(block), loaded.get(block))
    )
    needed = {name for name, spec in entries.items() if spec is None} | {copied}
    for name in filter(None, (*entries, copied)):
        if (name in here) != (name in there) or (name in needed and name not in here):
            raise ConfigError(
                f"{block}.{name} can't be found in the file; if its name is "
                "there, put it in quotes"
            )


def _others(
    document: CommentedMap,
    block: str,
    entries: Mapping[str, Any],
    skip: Sequence[str] = (),
) -> dict[str, Any]:
    """Copy what an edit of these entries of ``block`` must not change."""
    values = document.get(block)
    copied = {
        str(key): _plain(value)
        for key, value in document.items()
        if str(key) != block and str(key) not in skip
    }
    if isinstance(values, CommentedMap):
        for key, spec in values.items():
            if str(key) not in entries:
                copied[f"{block}.{key}"] = _plain(spec)
    return copied


def _plain(value: Any) -> Any:
    """Copy a value without what ties it to the file, such as a shared node."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    return [_plain(item) for item in value] if isinstance(value, list) else value


def _edit_entries(
    document: CommentedMap,
    block: str,
    entries: Mapping[str, Mapping[str, Any] | None],
    copied: str | None,
    *,
    drop_empty: bool,
) -> None:
    """Set or remove the entries of ``block``; see :func:`edit_tool_profiles`."""
    profiles = document.get(block)
    if not isinstance(profiles, CommentedMap):
        profiles = CommentedMap()
        _add(document, block, profiles, last=True)
    after = _next_key(document, block)
    # A hand-typed name may be a number, which is found by its text.
    names = {str(key): key for key in profiles}
    for name, spec in entries.items():
        key = names.get(name, pinned(name))
        # A new entry goes last, below what the last one's comments say.
        last = key if key in profiles or not profiles else [*profiles][-1]
        below = _cut_below(profiles, last) if profiles else ""
        if key not in profiles and copied is not None:
            source = names[copied]
            profiles[key] = deepcopy(profiles[source])
            if source in profiles.ca.items:  # the lines above it, or on its own line
                profiles.ca.items[key] = deepcopy(profiles.ca.items[source])
            _cut_below(profiles, key)  # those lines stay with the copied one
        if not isinstance(profiles.get(key), CommentedMap):
            profiles[key] = CommentedMap()
        following = _next_key(profiles, key)
        if spec is None:
            del profiles[key]
        else:
            _set_keys(profiles[key], spec)
            if drop_empty and not profiles[key]:
                del profiles[key]
        if following is not None:
            _put_above(profiles, following, below)
        else:
            _put_above(document, after, below)
    if not profiles:
        del document[block]


def turn_off(
    path: Path, model_key: str, setting: str, backend: str, model: str, today: date
) -> bool:
    """Set ``<setting>: off`` on one model's alias and say why on its line.

    Args:
        path: The config file.
        model_key: The alias, i.e. the model name a thread uses.
        setting: ``effort`` or ``temperature``.
        backend: Backend for the alias, when it has to be created.
        model: Real model id for the alias, when it has to be created.
        today: The date the comment carries.

    Returns:
        Whether config.yaml now says so. On False the reason is logged, and the file
        is as it was unless that says it may be damaged.
    """
    note = f"auto: provider rejected {setting} ({today.isoformat()})"

    def change(document: CommentedMap) -> None:
        _note(_set_off(document, model_key, setting, backend, model), note)

    try:
        _edit(path, change)
    except (ConfigError, yaml.YAMLError, RoundTripError, OSError) as exc:
        logger.error(
            "could not turn %s off for %s in %s: %s", setting, model_key, path, exc
        )
        return False
    return True


def _edit(
    path: Path,
    change: Callable[[CommentedMap], None],
    check: Callable[[Path], object] = load_config,
) -> None:
    """Round-trip config.yaml through ``change``; rewrite it once the result loads."""
    load_raw(path)  # the strict loader names a duplicated key; ruamel would not
    text = path.read_text() if path.exists() else ""
    data = edit_yaml(text, change).encode()
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    write_private(path, data, mode, check=check, in_place=True)


def edit_yaml(
    text: str,
    change: Callable[[CommentedMap], None],
    *,
    indent: tuple[int, int, int] | None = None,
) -> str:
    """Round-trip YAML ``text`` through ``change``; return the new text.

    Args:
        text: The YAML, or "" for none.
        change: Edits the mapping in place.
        indent: ``(mapping, sequence, offset)`` indents for the dump, for a file
            whose layout must stay; None takes ruamel's.

    Returns:
        The edited YAML, with the owner's comments kept.

    Raises:
        ConfigError: When the YAML is not a mapping, or ``change`` refuses.
    """
    loaded = round_trip(indent).load(text)
    if loaded is not None and not isinstance(loaded, CommentedMap):
        raise ConfigError("the YAML must hold a mapping")
    document = CommentedMap() if loaded is None else loaded
    # A file of nothing but comments gives them no node to ride on, so they
    # are kept as text above the new keys.
    kept = "" if loaded is not None or not text else text.rstrip("\n") + "\n"
    change(document)
    # ruamel leaves out most comments that end a document, so they are put back here.
    ending = "".join(token.value for token in document.ca.end or [])
    document.ca.end = []
    out = io.StringIO()
    round_trip(indent).dump(document, out)
    return kept + out.getvalue() + ending


def round_trip(indent: tuple[int, int, int] | None = None) -> YAML:
    """Make the ruamel loader that keeps a file's quotes, comments and layout.

    Args:
        indent: ``(mapping, sequence, offset)`` indents, or None for ruamel's.
    """
    loader = YAML()
    loader.preserve_quotes = True
    loader.width = 4096  # never fold a long value the owner wrote on one line
    if indent is not None:
        loader.indent(mapping=indent[0], sequence=indent[1], offset=indent[2])
    return loader


def _merge(node: CommentedMap, updates: dict[str, Any], *, last: bool) -> None:
    for key, value in updates.items():
        current = node.get(key)
        if isinstance(current, CommentedMap) and isinstance(value, dict):
            _merge(current, value, last=False)
        elif _extends(value, current):
            # In place, so the comments on the items already there stay.
            current.extend(pinned(value[len(current) :]))
        else:
            _add(node, pinned(key), pinned(value), last=last)


def _set_keys(entry: CommentedMap, spec: Mapping[str, Any]) -> None:
    """Set an entry's keys, removing a None or empty one, a list or mapping in place."""
    for key, value in spec.items():
        current = entry.get(key)
        if isinstance(value, Mapping):
            # A mapping is all the key is to hold, so what it leaves out goes.
            value = {name: v for name, v in value.items() if not _unset(v)}
            if isinstance(current, CommentedMap) and value:
                # What rides on its last item stays above the key after it.
                below = _cut_below(current, [*current][-1]) if current else ""
                _set_keys(current, {**dict.fromkeys(current), **value})
                _put_above(entry, _next_key(entry, key), below)
                continue
        # The lines above the key after it ride on its last item, which may go.
        below = _cut_below(entry, key) if key in entry else ""
        following = _next_key(entry, key) if key in entry else None
        if isinstance(current, CommentedSeq) and isinstance(value, list) and value:
            for index in reversed(range(len(current))):
                if current[index] not in value:
                    _drop(current, index)
            added = [item for item in value if item not in current]
            current.extend(pinned(added))
        elif _unset(value):
            if key in entry:
                del entry[key]
        else:
            entry[key] = pinned(value)
        _put_above(entry, following, below)


def _unset(value: Any) -> bool:
    """Whether a value means "no key": None, or an empty text, list or mapping.

    A 0 or False is a value, not a missing one.
    """
    return value is None or (isinstance(value, str | list | dict) and not value)


def _drop(node: CommentedSeq, index: int) -> None:
    """Remove one item, keeping the comment lines above the one after it."""
    below = _cut_below(node, index)
    del node[index]
    if index < len(node):  # the later items moved up into the gap
        _put_above(node, index, below)


def _next_key(node: CommentedMap | CommentedSeq, key: Any) -> Any:
    """Return the key or index after ``key``, or None when it is the last."""
    keys = list(range(len(node)) if isinstance(node, CommentedSeq) else node)
    return next(iter(keys[keys.index(key) + 1 :]), None)


def _cut_below(node: CommentedMap | CommentedSeq, key: Any) -> str:
    """Take away and return the comment lines between an item and what follows it."""
    # They ride on the last thing inside the item, after its own line's comment. What
    # rides on the line that opens a block is above the first thing in it instead.
    while True:
        child = node[key]
        if (
            isinstance(child, CommentedMap | CommentedSeq)
            and child
            and not child.fa.flow_style()
        ):
            node, key = (
                child,
                len(child) - 1 if isinstance(child, list) else [*child][-1],
            )
            continue
        item, slot = node.ca.items.get(key), 0 if isinstance(node, CommentedSeq) else 2
        token = item[slot] if item else None
        if token is not None:
            line, _, below = token.value.partition("\n")
            if line.strip():
                token.value = line + "\n"
            else:
                item[slot] = None  # what stands above the item stays
                if not any(item):
                    del node.ca.items[key]
            return str(below)
        return ""


def _put_above(node: CommentedMap | CommentedSeq, key: Any, lines: str) -> None:
    """Put comment lines above an item, or at the end of ``node`` when it is None."""
    if not lines:
        return
    token = CommentToken(lines, CommentMark(0), None)
    if key is None:
        node.ca.end = [token, *(node.ca.end or [])]
        return
    slots = node.ca.items.setdefault(key, [None, None, None, None])
    slots[1] = [token, *(slots[1] or [])]


def _extends(value: Any, current: Any) -> bool:
    """Whether ``value`` is the list ``current`` with items added at its end."""
    return (
        isinstance(current, CommentedSeq)
        and isinstance(value, list)
        and value[: len(current)] == list(current)
    )


def _add(node: CommentedMap, key: str, value: Any, *, last: bool = False) -> None:
    """Set ``key`` in place, or add it without moving any comment."""
    # Comments above a nested block's next sibling ride on its last key, so a
    # key appended there would land below them; first is safe. At the top
    # level, or in a flow mapping, nothing follows: it goes last.
    if key in node or last or node.fa.flow_style():
        node[key] = value
    else:
        node.insert(0, key, value)


def pinned(value: Any) -> Any:
    """Quote any string, key or value, the strict loader would read as another type."""
    # ruamel writes YAML 1.2, where a bare off or 9:30 is still a string; the
    # strict loader reads YAML 1.1, where they are a bool and an int.
    if isinstance(value, dict):
        return {pinned(key): pinned(item) for key, item in value.items()}
    if isinstance(value, list):
        return [pinned(item) for item in value]
    if (
        isinstance(value, str)
        and _LOADER.resolve(yaml.ScalarNode, value, (True, False)) != _STR_TAG
    ):
        return SingleQuotedScalarString(value)
    return value


def _set_off(
    document: CommentedMap, model_key: str, setting: str, backend: str, model: str
) -> list[tuple[CommentedMap, str]]:
    """Set the alias's ``setting`` off; return the (mapping, key) path down to it."""
    aliases = document.get("provider_aliases")
    if not isinstance(aliases, CommentedMap):
        aliases = CommentedMap()
        _add(document, "provider_aliases", aliases, last=True)
    alias = aliases.get(model_key)
    if not isinstance(alias, CommentedMap):
        alias = CommentedMap(backend=pinned(backend), model=pinned(model))
        alias.fa.set_flow_style()
        _add(aliases, model_key, alias)
    # A plain off, which the strict loader reads as False: the schema takes
    # that as off, and it reads the way the owner would write it.
    _add(alias, setting, OFF)
    return [(document, "provider_aliases"), (aliases, model_key), (alias, setting)]


def _note(path: list[tuple[CommentedMap, str]], text: str) -> None:
    """End the line of the deepest block-style key on ``path`` with ``# text``."""
    # A comment inside a flow mapping would comment out the rest of its line.
    node, key = next((n, k) for n, k in reversed(path) if not n.fa.flow_style())
    item = node.ca.items.get(key)
    token = item[2] if item else None
    if token is None:
        node.yaml_add_eol_comment(text, key)
        return
    # The token holds this line's comment and the comment lines below it.
    line, newline, below = token.value.partition("\n")
    head = f"{line}; {text}" if line.strip() else f"# {text}"
    token.value = head + newline + below


def find_block_key(text: str, block: str, key: str) -> re.Match[str] | None:
    """Find the ``key:`` line nested under the top-level ``block:`` mapping.

    Args:
        text: The config.yaml text.
        block: The top-level key whose mapping is searched.
        key: The nested key to find.

    Returns:
        The match, with offsets into ``text``: group 1 is the indent, group 2
        the value with surrounding blanks stripped. ``None`` when the block or
        the key inside it is absent.
    """
    # Anchored on the block and bounded by the next top-level key, since
    # config.yaml is user-ordered and package-extended, so the first `key:` in
    # the file may belong to another block.
    head = re.search(rf"^{re.escape(block)}:[ \t]*$", text, re.M)
    if head is None:
        return None
    tail = re.compile(r"^[^\s#]", re.M).search(text, head.end())
    end = tail.start() if tail else len(text)
    line = re.compile(rf"^([ \t]+){re.escape(key)}:[ \t]*(.*?)[ \t]*$", re.M)
    return line.search(text, head.end(), end)

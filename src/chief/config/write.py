"""The config writer: deterministic deep-merge into config.yaml.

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
from chief.config.schema import OFF, ConfigError
from chief.private_file import write_private

logger = logging.getLogger(__name__)

# How the strict loader (PyYAML, YAML 1.1) reads a plain scalar back.
_LOADER = yaml.resolver.Resolver()
_STR_TAG = "tag:yaml.org,2002:str"
_ORDER = "tool_list_order"
_NEW_MEMBERS = "new_member_groups"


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


def edit_tool_profiles(
    entries: Mapping[str, Mapping[str, Any] | None],
    order: Sequence[str] | None = None,
    path: Path = Path("config.yaml"),
    *,
    copied: str | None = None,
    new_members: Sequence[str] | None = None,
) -> None:
    """Change ``tool_profiles`` entries and the lists naming them, in one write.

    Entries not named, and every comment outside a removed line, are kept.

    Args:
        entries: Each entry's keys by its name, or None to remove the entry. A
            key left out is kept, and one that is None or empty is removed.
        order: The new ``tool_list_order``; None leaves it alone.
        path: The config file.
        copied: The entry a new one starts as a copy of, comments too; None
            starts it empty.
        new_members: The new ``new_member_groups``; None leaves it alone.

    Raises:
        ConfigError: When the result would not load, an entry to remove or copy
            can't be found, or one shares what would change through a YAML anchor;
            the file is left as it was.
        OSError: The write failed.
    """

    def change(document: CommentedMap) -> None:
        if entries:
            _check_names(document, load_raw(path), entries, copied)
            kept = _others(document, entries)
            _edit_entries(document, entries, copied)
            now = _others(document, entries)
            if shared := [key for key in kept if kept[key] != now.get(key)]:
                raise ConfigError(
                    f"{', '.join(shared)} would change too, as it shares its "
                    "settings through a YAML anchor; write each one out in the "
                    "file first"
                )
        for key, names in ((_ORDER, order), (_NEW_MEMBERS, new_members)):
            if names is not None:
                after = _next_key(document, key) if key in document else None
                below = _cut_below(document, key) if key in document else ""
                document[key] = _pinned(list(names))
                _put_above(document, after, below)

    try:
        _edit(path, change)
    except (yaml.YAMLError, RoundTripError) as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc


def _check_names(
    document: CommentedMap,
    loaded: Mapping[str, Any],
    entries: Mapping[str, Mapping[str, Any] | None],
    copied: str | None,
) -> None:
    """Refuse a name that ruamel and the strict loader don't both find, or neither."""
    # An unquoted `yes` is a text to ruamel, and True to the strict loader.
    here, there = (
        {str(key) for key in found} if isinstance(found, Mapping) else set()
        for found in (document.get("tool_profiles"), loaded.get("tool_profiles"))
    )
    needed = {name for name, spec in entries.items() if spec is None} | {copied}
    for name in filter(None, (*entries, copied)):
        if (name in here) != (name in there) or (name in needed and name not in here):
            raise ConfigError(
                f"tool_profiles.{name} can't be found in the file; if its name is "
                "there, put it in quotes"
            )


def _others(document: CommentedMap, entries: Mapping[str, Any]) -> dict[str, Any]:
    """Copy what an edit of these ``tool_profiles`` entries must not change."""
    profiles = document.get("tool_profiles")
    copied = {str(key): _plain(value) for key, value in document.items()}
    copied.pop("tool_profiles", None)
    if isinstance(profiles, CommentedMap):
        for key, spec in profiles.items():
            if str(key) not in entries:
                copied[f"tool_profiles.{key}"] = _plain(spec)
    return copied


def _plain(value: Any) -> Any:
    """Copy a value without what ties it to the file, such as a shared node."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    return [_plain(item) for item in value] if isinstance(value, list) else value


def _edit_entries(
    document: CommentedMap,
    entries: Mapping[str, Mapping[str, Any] | None],
    copied: str | None,
) -> None:
    """Set or remove ``tool_profiles`` entries; see :func:`edit_tool_profiles`."""
    profiles = document.get("tool_profiles")
    if not isinstance(profiles, CommentedMap):
        profiles = CommentedMap()
        _add(document, "tool_profiles", profiles, last=True)
    after = _next_key(document, "tool_profiles")
    # A hand-typed name may be a number, which is found by its text.
    names = {str(key): key for key in profiles}
    for name, spec in entries.items():
        key = names.get(name, _pinned(name))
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
        if following is not None:
            _put_above(profiles, following, below)
        else:
            _put_above(document, after, below)
    if not profiles:
        del document["tool_profiles"]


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
        Whether config.yaml now says so. On False the file is untouched and the
        reason is logged.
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


def _edit(path: Path, change: Callable[[CommentedMap], None]) -> None:
    """Round-trip config.yaml through ``change``; rewrite it once the result loads."""
    load_raw(path)  # the strict loader names a duplicated key; ruamel would not
    text = path.read_text() if path.exists() else ""
    loaded = _round_trip().load(text)
    if loaded is not None and not isinstance(loaded, CommentedMap):
        raise ConfigError(f"{path} must hold a mapping")
    document = CommentedMap() if loaded is None else loaded
    # A file of nothing but comments gives them no node to ride on, so they
    # are kept as text above the new keys.
    kept = "" if loaded is not None or not text else text.rstrip("\n") + "\n"
    change(document)
    # ruamel leaves out most comments that end a document, so they are put back here.
    ending = "".join(token.value for token in document.ca.end or [])
    document.ca.end = []
    out = io.StringIO()
    _round_trip().dump(document, out)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    data = (kept + out.getvalue() + ending).encode()
    write_private(path, data, mode, check=load_config, in_place=True)


def _round_trip() -> YAML:
    loader = YAML()
    loader.preserve_quotes = True
    loader.width = 4096  # never fold a long value the owner wrote on one line
    return loader


def _merge(node: CommentedMap, updates: dict[str, Any], *, last: bool) -> None:
    for key, value in updates.items():
        current = node.get(key)
        if isinstance(current, CommentedMap) and isinstance(value, dict):
            _merge(current, value, last=False)
        elif _extends(value, current):
            # In place, so the comments on the items already there stay.
            current.extend(_pinned(value[len(current) :]))
        else:
            _add(node, _pinned(key), _pinned(value), last=last)


def _set_keys(entry: CommentedMap, spec: Mapping[str, Any]) -> None:
    """Set an entry's keys, dropping an empty one, a list or mapping in place."""
    for key, value in spec.items():
        current = entry.get(key)
        if isinstance(current, CommentedMap) and isinstance(value, Mapping):
            if any(value.values()):
                # What rides on its last item stays above the key after it.
                below = _cut_below(current, [*current][-1]) if current else ""
                _set_keys(current, value)
                _put_above(entry, _next_key(entry, key), below)
                continue
            value = None
        # The lines above the key after it ride on its last item, which may go.
        below = _cut_below(entry, key) if key in entry else ""
        following = _next_key(entry, key) if key in entry else None
        if isinstance(current, CommentedSeq) and isinstance(value, list) and value:
            for index in reversed(range(len(current))):
                if current[index] not in value:
                    _drop(current, index)
            added = [item for item in value if item not in current]
            current.extend(_pinned(added))
        elif isinstance(value, Mapping) and any(value.values()):
            entry[key] = _pinned({name: v for name, v in value.items() if v})
        elif value and not isinstance(value, Mapping):
            entry[key] = _pinned(value)
        elif key in entry:
            del entry[key]
        _put_above(entry, following, below)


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


def _pinned(value: Any) -> Any:
    """Quote any string, key or value, the strict loader would read as another type."""
    # ruamel writes YAML 1.2, where a bare off or 9:30 is still a string; the
    # strict loader reads YAML 1.1, where they are a bool and an int.
    if isinstance(value, dict):
        return {_pinned(key): _pinned(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_pinned(item) for item in value]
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
        alias = CommentedMap(backend=_pinned(backend), model=_pinned(model))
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

"""A deployment as a YAML file: which plugins are mounted, and with which
settings.

    # firebox.yml
    - id: store
      name: shop:Store
      config:
        directory: data
    - id: app
      name: shop:WebApp
    - id: server
      name: shop:Server
      config:
        port: 8765

The file is a list of entries.  An entry has an ``id``, the ``name`` of
its plugin, and the plugin's ``config``.  The form is Cordis's: a root
file, and patches over it.

A patch is a file of the same form.  An entry of a patch with an id that
is there already changes that entry: its ``config`` is laid over the one
that is there, member by member.  An entry with a new id is added.  So a
deployment keeps what is its own (a port, a directory) in a patch, beside
a root that it shares.

No secret is written in such a file.  A setting names where a secret is:
a file, or a variable of the environment.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from firebox.plugin import Plugin

GROUP = "firebox.plugins"
"""The group of entry points under which a package names its plugins."""


class BadEntry(ValueError):
    """An entry of a deployment file is not one: its form, its plugin, or
    its settings."""


class Entry(BaseModel):
    """One plugin of a deployment.  In a patch, ``name`` can be left out
    for an id that is there already."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str | None = None
    """The plugin: the name of an entry point of the group
    ``firebox.plugins``, or ``module:Class``."""
    config: dict[str, Any] = {}
    intercept: dict[str, dict[str, Any]] = {}
    """Metadata for this entry's use of a service, by the service's type
    as ``module:Class``.  For a group it holds for the plugins of the
    group.  A provider that is a factory reads it."""
    isolate: dict[str, bool | str] | bool = {}
    """The realms of this entry, by the service's type as ``module:Class``:
    ``true`` for a realm of the entry's own, or the name of a realm that
    entries share by naming it.  On a group, ``true`` in place of the
    mapping isolates every service that a plugin of the group provides."""
    disabled: bool | None = None
    """An entry that is disabled is not mounted."""


def read(path: str | Path) -> list[Entry]:
    """The entries of one file.  A file with nothing in it has none."""
    where = Path(path)
    found = yaml.safe_load(where.read_text(encoding="utf-8"))
    if found is None:
        return []
    if not isinstance(found, list):
        raise BadEntry(f"{where} is not a list of entries")
    try:
        entries = [Entry.model_validate(one) for one in found]
    except ValidationError as error:
        raise BadEntry(f"{where}: {error}") from error
    ids = [entry.id for entry in entries]
    for id in ids:
        if ids.count(id) > 1:
            raise BadEntry(f"{where} has the id '{id}' twice")
    return entries


def laid_over(under: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """*over* on *under*: an object is laid over an object member by
    member, and anything else takes the place of what was there."""
    merged = dict(under)
    for name, value in over.items():
        there = merged.get(name)
        merged[name] = laid_over(there, value) if isinstance(there, Mapping) and isinstance(value, Mapping) else value
    return merged


def patched(entries: Sequence[Entry], patch: Sequence[Entry]) -> list[Entry]:
    """*entries* with *patch* over them, by id.  The settings of a patch
    are laid over the entry's member by member.  The one exception is a
    list of entries under ``entries``, which a group has: it is patched
    by id in the same way, so that a patch changes one entry of a
    group and leaves the others."""
    by_id = {entry.id: entry for entry in entries}
    for change in patch:
        there = by_id.get(change.id)
        if there is None:
            by_id[change.id] = change
        else:
            by_id[change.id] = Entry(
                id=change.id,
                name=change.name if change.name is not None else there.name,
                config=within(there.config, change.config),
                intercept=laid_over(there.intercept, change.intercept),
                isolate=laid_over(there.isolate, change.isolate) if isinstance(there.isolate, dict) and isinstance(change.isolate, dict) else (change.isolate if change.isolate != {} else there.isolate),
                disabled=change.disabled if change.disabled is not None else there.disabled,
            )
    return list(by_id.values())


def within(under: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """The settings *over* laid over *under*, with the entries of a group patched by id."""
    merged = laid_over(under, over)
    held, given = under.get("entries"), over.get("entries")
    if isinstance(held, list) and isinstance(given, list):
        try:
            inner = patched([Entry.model_validate(one) for one in held], [Entry.model_validate(one) for one in given])
        except ValidationError as error:
            raise BadEntry(f"the entries of a group: {error}") from error
        merged["entries"] = [one.model_dump(exclude_defaults=True) for one in inner]
    return merged


def beside(path: Path) -> Path:
    """The patch that goes with a root file by its name:
    ``firebox.patch.yml`` beside ``firebox.yml``."""
    return path.with_name(f"{path.stem}.patch{path.suffix}")


def load(path: str | Path, *patches: str | Path) -> list[Entry]:
    """The entries of a deployment: the root file, the patch beside it
    when there is one, and then each of *patches*, in order."""
    root = Path(path)
    entries = read(root)
    for patch in ([beside(root)] if beside(root).is_file() else []) + [Path(one) for one in patches]:
        entries = patched(entries, read(patch))
    return entries


def member(name: str) -> Any:
    """What ``module:name`` names: a member of a module.  A plugin's
    settings name a function of the deployment's own this way."""
    module, colon, of = name.partition(":")
    if colon == "" or module == "" or of == "":
        raise BadEntry(f"'{name}' is not of the form module:name")
    try:
        return getattr(importlib.import_module(module), of)
    except (ImportError, AttributeError) as error:
        raise BadEntry(f"there is no '{name}': {error}") from error


def resolve(name: str) -> type[Plugin[Any]]:
    """The plugin of a name: ``module:Class``, or an entry point of the
    group ``firebox.plugins``."""
    if ":" in name:
        try:
            found = member(name)
        except BadEntry as error:
            raise BadEntry(f"there is no plugin '{name}': {error.__cause__ or error}") from error
    else:
        known = {point.name: point for point in entry_points(group=GROUP)}
        if name not in known:
            raise BadEntry(f"there is no plugin '{name}': the entry points of '{GROUP}' are {', '.join(sorted(known)) or 'none'}")
        found = known[name].load()
    if not (isinstance(found, type) and issubclass(found, Plugin)):
        raise BadEntry(f"'{name}' is not a plugin: {found!r}")
    return found


def plugins(entries: Sequence[Entry]) -> dict[str, Plugin[Any]]:
    """The plugin of each entry that is not disabled, made with its
    settings, under the id of its entry."""
    made: dict[str, Plugin[Any]] = {}
    for entry in entries:
        if entry.disabled:
            continue
        if entry.name is None:
            raise BadEntry(f"the entry '{entry.id}' names no plugin")
        plugin = resolve(entry.name)
        try:
            made[entry.id] = plugin(plugin.Config.model_validate(entry.config))
        except ValidationError as error:
            raise BadEntry(f"the settings of '{entry.id}' ({entry.name}) do not fit: {error}") from error
        if entry.intercept:
            made[entry.id].intercept = {service(name, entry.id): settings for name, settings in entry.intercept.items()}
        if entry.isolate is True:
            made[entry.id].isolate = True
        elif entry.isolate:
            made[entry.id].isolate = {service(name, entry.id, "isolate"): value for name, value in entry.isolate.items()}
    return made


def service(name: str, id: str, field: str = "intercept") -> type:
    """The service type that the entry *id* names as ``module:Class`` under *field*."""
    found = member(name)
    if not isinstance(found, type):
        raise BadEntry(f"'{name}', under '{field}' of the entry '{id}', is not a type: {found!r}")
    return found

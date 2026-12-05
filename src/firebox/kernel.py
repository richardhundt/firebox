"""The kernel: it mounts plugins in the order of what they need, and
unmounts them in the reverse.

    async with Kernel({"store": Store(...), "app": WebApp()}) as kernel:
        app = kernel.get(App)

    await Kernel(plugins).run()        # until a task of a plugin ends

It mounts when it starts and unmounts when it stops.  While it runs, a
group can be given a plugin, lose one, or have one replaced (``Group.add``,
``Group.remove``, ``Group.replace``).

Each plugin of a group has a state.  It is ``pending`` until every service
that it needs is provided, ``active`` while it is mounted, and ``failed``
when its ``mount`` raised after the start.  The kernel mounts a pending
plugin when its services arrive, and unmounts an active plugin, after the
plugins that depend on it, when one of its services goes away.  The model
is the reactive coeffects of Cordis (arXiv 2608.25512, sections 3.2 and
4.2); none of Cordis's code is used.

A plugin can mount a **group** of plugins under itself (``Context.group``).
A plugin of a group is given a service of its own group, or else of the
nearest group above.  So what a group provides is its own: two groups side
by side each have theirs, and a group that provides what is also provided
above has its own in place of that one.  The kernel is the group at the
top.  A group that is mounted while the kernel starts is part of the
start; one that is mounted later starts at once, and is stopped without
anything else being touched.

Starting has three steps, and stopping is their reverse:

1. each plugin is mounted;
2. each plugin is told that every plugin is mounted (``Context.ready``);
3. the tasks start.

When it stops, the tasks end first, the last one first, and only then is
any plugin unmounted: a task never runs on what another plugin has taken
away already.

Stopping does not wait for ever.  A task that is asked to end has
``grace`` seconds to do so, and is then cancelled; one that does not end
when it is cancelled is left after the same time, and the rest is
unmounted all the same.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast

from firebox.config import laid_over
from firebox.events import Asked, Events, Told
from firebox.plugin import NOTHING, Consumer, Context, Plugin, Providing, WrongService

GRACE = 10.0
"""How long a task has to end when it is asked to, in seconds."""

logger = logging.getLogger(__name__)


class Unmet(LookupError):
    """A plugin needs a service that no plugin provides."""


class Clash(ValueError):
    """Two plugins provide the same service."""


class Cycle(ValueError):
    """Some plugins need each other, in a circle."""


class NotProvided(LookupError):
    """A plugin did not provide a service that it says it provides, or a
    service was asked for that is not there."""


class NothingToRun(RuntimeError):
    """No plugin has a task, so there is nothing to wait for."""


class Taken(ValueError):
    """A plugin was added under an id that the group already has."""


class NoSuchPlugin(LookupError):
    """A plugin was removed or replaced under an id that the group does not have."""


class State(StrEnum):
    """Where a plugin of a group stands."""

    pending = "pending"
    """Not mounted, because a service that it needs is not provided."""
    active = "active"
    """Mounted."""
    failed = "failed"
    """Its ``mount`` raised after the start.  The kernel does not mount it
    again until it is replaced."""


@dataclass(frozen=True)
class Standing:
    """The state of one plugin, as ``Group.states`` reports it."""

    state: State
    waits: tuple[type, ...] = ()
    """The services that a pending plugin needs and that no active plugin provides."""
    error: BaseException | None = None
    """The error that a failed plugin raised."""


@dataclass(frozen=True)
class PluginChanged(Told):
    """A plugin of a group has a new state.  The kernel fires this on the
    group's event bus with ``emit``, so a listener is a plain function."""

    group: Group
    id: str
    name: str
    state: State
    error: BaseException | None = None


@dataclass(frozen=True)
class PluginRemoved(Told):
    """A plugin was taken out of a group with ``Group.remove``."""

    group: Group
    id: str
    name: str


@dataclass(frozen=True)
class PluginFailed(Asked[bool]):
    """A plugin failed while the kernel runs, and the kernel asks who
    takes responsibility for it.

    ``task`` is false when the plugin's ``mount`` raised, and true when
    one of its tasks ended with an error.  In both cases the plugin is
    unmounted and ``failed`` when the question is asked.

    The kernel asks the listeners of the plugin's own group first, and
    then those of each group above, the nearest first.  A listener
    that answers ``True`` takes responsibility, for example by
    replacing the plugin later.  When a task failed and no listener
    answers, ``Kernel.run`` stops and raises the error."""

    group: Group
    id: str
    name: str
    error: BaseException
    task: bool


class _Factory:
    """A service that is made for each plugin that needs it."""

    def __init__(self, make: Callable[[Consumer], object]) -> None:
        self.make = make


def unchanged(held: Plugin[Any], new: Plugin[Any], root: Path) -> bool:
    """Whether *new* is the plugin *held* again: the same class with
    equal settings.  For a plugin that declares its group, the plugins
    of the group are compared in the same way, so a changed entry in a
    file that the group includes is found."""
    if type(held) is not type(new) or held.config != new.config:
        return False
    was, now = held.declared_group(root), new.declared_group(root)
    if was is None or now is None:
        return was is None and now is None
    return was[1] == now[1] and was[0].keys() == now[0].keys() and all(unchanged(was[0][id], now[0][id], was[1]) for id in was[0])


def fitting[T](service: type[T], value: object, by: str) -> T:
    """*value*, when it is an instance of *service*.  A type that
    ``isinstance`` cannot check, such as a protocol that is not
    runtime-checkable, is left to the type checker: the value is
    accepted."""
    try:
        fits = isinstance(value, service)
    except TypeError:
        return cast(T, value)
    if not fits:
        raise WrongService(f"{by} gives an object of type {type(value).__name__} as {service.__name__}, which it is not")
    return cast(T, value)


@dataclass(frozen=True)
class Applied:
    """What ``Group.apply`` did, as the ids of the plugins concerned."""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()
    """Plugins of another class, or with other settings that they did not take in place."""
    updated: tuple[str, ...] = ()
    """Plugins that took other settings in place (``Plugin.reconfigure``)."""


class _Slot:
    """One plugin of a group, with its state.

    ``committed`` maps each service that the plugin needs to the provider
    that the plugin was mounted against.  The kernel compares it with the
    providers that there are now: when the two differ, the plugin is
    unmounted, and mounted again if every service is still provided."""

    def __init__(self, group: Group, id: str, plugin: Plugin[Any]) -> None:
        self.group = group
        self.id = id
        self.plugin = plugin
        self.state = State.pending
        self.ctx: Context | None = None
        self.committed: dict[type, object] = {}
        self.epoch = 0
        """How often the plugin was mounted.  A provider is identified by
        its slot and its epoch, so that a plugin that was mounted again is
        a new provider."""
        self.seq = 0
        """The position of this mount among all mounts of the kernel.
        Plugins are unmounted in the reverse of this order."""
        self.retired = False
        """Whether the plugin is being removed."""
        self.late: set[type] = set()
        """The services that the plugin said it provides after its ``mount``."""
        self.failing = False
        """Whether a task of the plugin ended with an error, so that the plugin is to be unmounted."""
        self.error: BaseException | None = None

    @property
    def name(self) -> str:
        return self.group.path(self.id)


class Group:
    """Some plugins that are mounted together, each under the id of its
    entry: at the top, where it is the ``Kernel``, or under a plugin of
    the group *above*, by ``Context.group``.

    The order is found before anything of the group is mounted, from what
    each plugin says it needs and provides: ``Unmet``, ``Clash`` and
    ``Cycle`` are raised then.  A need is met by a plugin of the group, or
    else by one of a group above.  A plugin whose mount fails is undone,
    the ones before it are unmounted, and the error is raised.
    """

    def __init__(self, plugins: Mapping[str, Plugin[Any]], *, root: str | Path = ".", grace: float = GRACE, above: Group | None = None, name: str = "") -> None:
        self.plugins = dict(plugins)
        self.above = above
        self.name = name
        """The name of the group with the names of the groups above it:
        ``acme``, ``acme/eu``.  At the top it is empty."""
        self.root = Path(root)
        self.grace = grace
        """How long a task has to end when it is asked to, and again when
        it is cancelled."""
        self.events = Events()
        """The events of this group.  A plugin listens through its
        context, so that it stops listening when it is unmounted.  An
        event is heard in its group, above it and below it, for as long
        as the group is mounted."""
        self.started = False
        """Whether the plugins of the group are mounted and told, and
        their tasks begun."""
        self._slots: dict[str, _Slot] = {id: _Slot(self, id, plugin) for id, plugin in self.plugins.items()}
        self._services: dict[type, object] = {}
        self._providers: dict[type, object] = {}
        self._leaving: set[type] = set()
        """The services of this group that are being withdrawn: no plugin is mounted against them any more."""
        self._settings: dict[type, list[Mapping[str, Any]]] = {}
        """The settings that plugins of this group attached to the use of a service."""
        self._mounted: list[Context] = []
        self._ready: list[tuple[Context | None, Callable[[], object]]] = []
        self._waiting: list[tuple[Context, Callable[[], Coroutine[Any, Any, None]], Callable[[], object] | None]] = []
        self._tasks: list[tuple[str, asyncio.Task[None], Callable[[], object] | None]] = []
        self._below: list[Group] = []
        self._left: list[tuple[str, asyncio.Task[None]]] = []
        self._live = False
        """Whether the group is mounted: from its start until its stop."""
        self._lock = asyncio.Lock()
        self._holder: asyncio.Task[Any] | None = None
        self._clock = 0
        self._ended: set[asyncio.Task[None]] = set()
        """The tasks that the kernel itself ended.  ``Kernel.run`` does not stop for them."""
        self._chores: set[asyncio.Task[None]] = set()
        """What the kernel does in the background: handling a task that failed."""
        self._watched: set[asyncio.Task[None]] = set()
        self._stop_request: asyncio.Event | None = None
        self._stop_error: BaseException | None = None

    def path(self, id: str) -> str:
        """The id of a plugin of this group with the group's name before
        it: ``acme/store``."""
        return f"{self.name}/{id}" if self.name else id

    def groups(self) -> list[Group]:
        """The groups that plugins of this group mounted, in the order of
        mounting."""
        return list(self._below)

    # -- the order ---------------------------------------------------------------------

    def order(self) -> list[str]:
        """The ids in the order of mounting: each plugin after the ones of
        the group that provide what it needs, and otherwise as they are
        listed.  What no plugin of the group provides must be provided
        above."""
        return self._order(self.plugins)

    def _order(self, plugins: Mapping[str, Plugin[Any]], *, unmet: bool = True) -> list[str]:
        """The mount order of *plugins* as the plugins of this group.  It
        reads declarations only, so it also checks a set of plugins that
        the group does not have yet.  With *unmet* false, a need that no
        plugin declares is not an error."""
        providers: dict[type, str] = {}
        for id, plugin in plugins.items():
            for service in plugin.provides:
                if service in providers:
                    raise Clash(f"'{self.path(providers[service])}' and '{self.path(id)}' both provide {service.__name__}")
                providers[service] = id
        after: dict[str, set[str]] = {}
        for id, plugin in plugins.items():
            needs = plugin.needed(self.root)
            for service in needs:
                if unmet and service not in providers and not (self.above is not None and self.above.provides(service)):
                    where = "no plugin provides it" if self.above is None else "no plugin of its group or of a group above provides it"
                    raise Unmet(f"'{self.path(id)}' needs {service.__name__}, and {where}")
            after[id] = {providers[service] for service in needs if service in providers} - {id}
        order: list[str] = []
        while len(order) < len(after):
            ready = [id for id in after if id not in order and after[id] <= set(order)]
            if len(ready) == 0:
                left = [self.path(id) for id in after if id not in order]
                raise Cycle(f"these plugins need each other in a circle: {', '.join(left)}")
            order.append(ready[0])
        return order

    def check(self) -> None:
        """Resolve the mount order of this group and of every group that
        one of its plugins declares, at any depth, and raise the first
        ``Unmet``, ``Clash`` or ``Cycle``.  Nothing is mounted.  A start
        calls this first, so that a deployment that cannot work is
        rejected before any plugin is mounted.

        A group that a plugin builds in its ``mount`` is not declared,
        and is checked when it is mounted."""
        self.order()
        for id, plugin in self.plugins.items():
            declared = plugin.declared_group(self.root)
            if declared is not None:
                inner, root = declared
                Group(inner, root=root, grace=self.grace, above=self, name=self.path(id)).check()

    def provides(self, service: type) -> bool:
        """Whether a plugin of this group or of a group above says that it
        provides *service*."""
        return any(service in plugin.provides for plugin in self.plugins.values()) or (self.above is not None and self.above.provides(service))

    # -- starting and stopping ---------------------------------------------------------

    async def start(self) -> None:
        """Mount each plugin, tell each that every plugin is mounted, and
        then start the tasks that they spawned; with them, the plugins of
        each group that one of them mounts."""
        async with self._exclusive():
            if self.above is None:
                self._ended.clear()
                self.check()
            try:
                await self._mount()
                # A plugin of a group may have waited for a service that was mounted after its group.
                await self._settle(starting=True)
                await self._tell()
            except BaseException:
                await self.stop()
                raise
            self._begin()

    @asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[None]:
        """Hold the kernel's lock, so that one change to the mounted
        plugins runs at a time.  A call that is made from inside such a
        change is part of it and does not wait: a plugin that mounts a
        group in its ``mount`` is the usual case."""
        top = self._top()
        me = asyncio.current_task()
        if me is not None and top._holder is me:
            yield
            return
        async with top._lock:
            top._holder = me
            try:
                yield
            finally:
                top._holder = None

    async def _mount(self) -> None:
        """Mount the plugins of the group in dependency order, at its
        start.  A ``mount`` that raises here stops the start.  A plugin
        stays pending when it needs a service from a group above whose
        provider is not active."""
        order = self.order()
        self._live = True
        for id in order:
            slot = self._slots[id]
            if slot.state is not State.pending:
                continue
            target = self._target(slot)
            if target is not None:
                await self._activate(slot, target, starting=True)

    async def _tell(self) -> None:
        while len(self._ready) > 0:
            _, call = self._ready.pop(0)
            done = call()
            if inspect.isawaitable(done):
                await done

    def _begin(self) -> None:
        for ctx, run, stop in self._waiting:
            task = asyncio.create_task(run(), name=ctx.name)
            task.add_done_callback(lambda done, ctx=ctx: self._task_done(ctx, done))
            self._tasks.append((ctx.name, task, stop))
        self._waiting.clear()
        self.started = True
        for below in self._below:
            if not below.started:
                below._begin()

    async def below(self, owner: Context, plugins: Mapping[str, Plugin[Any]], name: str, root: Path) -> Group:
        """Mount *plugins* as a group below this one, for the plugin of
        *owner*.  ``Context.group`` uses this."""
        async with self._exclusive():
            group = Group(plugins, root=root, grace=self.grace, above=self, name=self.path(name))
            self._below.append(group)
            group.events.join(self.events)
            # Stopped with the plugin that mounted it, whatever becomes of the mounting below.
            owner.at_close(group.stop)
            try:
                await group._mount()
                if self.started:
                    # The group above runs already: this one is told and begins at once.
                    await group._tell()
                    group._begin()
            except BaseException:
                await group.stop()
                raise
            return group

    async def stop(self) -> None:
        """End each task, the last one first, and those of the groups
        below before; then unmount each plugin, the last one first.  A
        group that is stopped is below nothing any more."""
        async with self._exclusive():
            if self.above is None:
                for chore in list(self._chores):
                    if chore is not asyncio.current_task():
                        chore.cancel()
            self._ready.clear()
            await self._end_tasks()
            while len(self._mounted) > 0:
                await self._mounted.pop().close()
            self.started = False
            self._live = False
            for slot in self._slots.values():
                slot.state, slot.ctx, slot.committed, slot.error = State.pending, None, {}, None
            if self.above is not None:
                if self in self.above._below:
                    self.above._below.remove(self)
                self.events.leave()

    async def _end_tasks(self) -> None:
        for below in reversed(self._below):
            await below._end_tasks()
        self._waiting.clear()
        while len(self._tasks) > 0:
            await self._end(*self._tasks.pop())

    # -- one plugin at a time ----------------------------------------------------------

    async def add(self, id: str, plugin: Plugin[Any]) -> Standing:
        """Add *plugin* to the group under *id*, also while the group runs.

        The kernel mounts the plugin if every service that it needs is
        provided.  It then calls the plugin's ``ready`` callbacks, starts
        its tasks, and mounts the pending plugins that were waiting for
        its services.  The result is the plugin's state afterwards: a
        ``mount`` that raises does not raise here, and makes the plugin
        ``failed``.

        ``Taken``, ``Clash`` and ``Cycle`` are raised before anything
        changes.  A plugin whose service no plugin provides is added all
        the same: it is pending, and the result says what it waits for."""
        async with self._exclusive():
            if id in self._slots:
                raise Taken(f"the group has a plugin '{self.path(id)}' already")
            self._admit(id, plugin)
            self.plugins[id] = plugin
            self._slots[id] = _Slot(self, id, plugin)
            if self._live:
                await self._settle()
                if self._slots[id].state is State.pending:
                    self._tell_of(PluginChanged(self, id, self.path(id), State.pending))
                self._nothing_left()
            return self.states()[id]

    async def remove(self, id: str) -> None:
        """Take the plugin under *id* out of the group.

        The kernel first unmounts the plugins that depend on it, which
        become pending.  They are mounted again when another plugin
        provides the services."""
        async with self._exclusive():
            slot = self._slot(id)
            slot.retired = True
            try:
                if self._live:
                    await self._settle()
            finally:
                del self._slots[id]
                del self.plugins[id]
            if self._live:
                self._tell_of(PluginRemoved(self, id, self.path(id)))
                self._nothing_left()

    async def replace(self, id: str, plugin: Plugin[Any]) -> Standing:
        """Put *plugin* in the place of the plugin under *id*.

        The kernel unmounts the old plugin after the plugins that depend
        on it, mounts the new one, and mounts the dependents again.
        Replacing a plugin with itself restarts it, and clears a failure.
        The result is the new plugin's state."""
        async with self._exclusive():
            old = self._slot(id)
            self._admit(id, plugin)
            old.retired = True
            if self._live:
                await self._settle()
            self.plugins[id] = plugin
            self._slots[id] = _Slot(self, id, plugin)
            if self._live:
                await self._settle()
                self._nothing_left()
            return self.states()[id]

    async def apply(self, plugins: Mapping[str, Plugin[Any]]) -> Applied:
        """Make *plugins* the plugins of the group, also while it runs,
        with as little change as that takes.  The plugins are compared
        with the present ones by id:

        - a new id is added, and an id that is gone is removed;
        - a plugin of the same class with equal settings is left alone,
          unless it declares its group and a plugin of that group
          changed: then it is replaced, with its group;
        - a plugin of the same class with other settings is asked to
          take them in place (``Plugin.reconfigure``), and replaced
          when it does not;
        - a plugin of another class is replaced.

        The kernel unmounts what goes before it mounts what comes, and
        the plugins that depend on a changed plugin follow as for
        ``add``, ``remove`` and ``replace``.  ``Clash`` and ``Cycle``
        are raised for the new set before anything changes.  The result
        says what was done."""
        async with self._exclusive():
            same = {id for id, plugin in plugins.items() if id in self.plugins and unchanged(self.plugins[id], plugin, self.root)}
            final: dict[str, Plugin[Any]] = {id: self.plugins[id] if id in same else plugin for id, plugin in plugins.items()}
            self._order(final, unmet=False)
            updated: list[str] = []
            for id, plugin in plugins.items():
                held = self._slots.get(id)
                if held is None or id in same or type(held.plugin) is not type(plugin) or held.plugin.config == plugin.config or held.state is not State.active:
                    continue
                if await held.plugin.reconfigure(plugin.config):
                    held.plugin.config = plugin.config
                    final[id] = held.plugin
                    updated.append(id)
            kept = same | set(updated)
            removed = [id for id in self.plugins if id not in plugins]
            replaced = [id for id in plugins if id in self.plugins and id not in kept]
            added = [id for id in plugins if id not in self.plugins]
            for id in (*removed, *replaced):
                self._slots[id].retired = True
            if self._live:
                await self._settle()
            self._slots = {id: self._slots[id] if id in kept else _Slot(self, id, plugin) for id, plugin in final.items()}
            self.plugins = dict(final)
            if self._live:
                await self._settle()
                for id in removed:
                    self._tell_of(PluginRemoved(self, id, self.path(id)))
                for id in (*added, *replaced):
                    if self._slots[id].state is State.pending:
                        self._tell_of(PluginChanged(self, id, self.path(id), State.pending))
                self._nothing_left()
            return Applied(tuple(added), tuple(removed), tuple(replaced), tuple(updated))

    def states(self) -> dict[str, Standing]:
        """The state of each plugin of the group, by id."""
        return {id: Standing(slot.state, self._missing(slot) if slot.state is State.pending else (), slot.error) for id, slot in self._slots.items()}

    def _slot(self, id: str) -> _Slot:
        if id not in self._slots:
            raise NoSuchPlugin(f"the group has no plugin '{self.path(id)}'")
        return self._slots[id]

    def _admit(self, id: str, plugin: Plugin[Any]) -> None:
        """Check that *plugin* can join the group under *id*, from the
        declarations alone: ``Clash`` and ``Cycle`` are raised, because no
        later change to the group can cure them.  A need that no plugin
        declares is not an error here.  The plugin is pending, as a plugin
        is whose provider was removed, and it is mounted when a plugin
        provides the service."""
        candidate = {**{other: there for other, there in self.plugins.items() if other != id}, id: plugin}
        self._order(candidate, unmet=False)

    def _target(self, slot: _Slot) -> dict[type, object] | None:
        """The provider of each service that the plugin needs, as things
        stand now; ``None`` when one of them is not provided."""
        target: dict[type, object] = {}
        for service in slot.plugin.needed(self.root):
            if service in slot.plugin.provides:
                continue
            provider = self._provider(service)
            if provider is None:
                return None
            target[service] = provider
        return target

    def _provider(self, service: type) -> object | None:
        """What identifies the provider of *service* for this group now:
        the one of this group, or else of the nearest group above."""
        if service in self._services and service not in self._leaving:
            return self._providers[service]
        return None if self.above is None else self.above._provider(service)

    def _missing(self, slot: _Slot) -> tuple[type, ...]:
        return tuple(service for service in slot.plugin.needed(self.root) if service not in slot.plugin.provides and self._provider(service) is None)

    def _all(self) -> Iterator[_Slot]:
        """Every plugin of this group and of the groups below it."""
        yield from list(self._slots.values())
        for below in list(self._below):
            yield from below._all()

    async def _settle(self, *, starting: bool = False) -> None:
        """Bring every plugin of the kernel to the state that the provided
        services call for, and return when nothing is left to do.

        An active plugin is unmounted when it is being removed, or when a
        service that it needs has no provider or another provider than the
        one it was mounted against.  A pending plugin is mounted when every
        service that it needs is provided.  Unmounting comes first, so that
        a plugin is never mounted against a provider that is on its way
        out.  With *starting*, a ``mount`` that raises is raised, as at any
        other point of a start."""
        top = self._top()
        while True:
            doomed = top._doomed()
            if len(doomed) > 0:
                await top._deactivate(doomed)
                continue
            for slot in top._all():
                if slot.state is not State.pending or slot.retired or not slot.group._live:
                    continue
                target = slot.group._target(slot)
                if target is not None:
                    await slot.group._activate(slot, target, starting=starting)
                    break
            else:
                return

    def _doomed(self) -> list[_Slot]:
        """The active plugins to unmount now, in the order in which to
        unmount them: the reverse of the order in which they were mounted.
        A plugin that depends on a plugin in the list is in the list too,
        and comes before it, because it was mounted after it."""
        active = [slot for slot in self._all() if slot.state is State.active]
        doomed = [slot for slot in active if slot.retired or slot.failing or slot.group._target(slot) != slot.committed]
        while True:
            leaving = {(slot, slot.epoch) for slot in doomed}
            more = [slot for slot in active if slot not in doomed and any(provider in leaving for provider in slot.committed.values())]
            if len(more) == 0:
                break
            doomed += more
        return sorted(doomed, key=lambda slot: slot.seq, reverse=True)

    async def _deactivate(self, doomed: list[_Slot]) -> None:
        """Unmount the plugins of *doomed* in order.  The tasks of all of
        them end before any of them is unmounted."""
        for slot in doomed:
            if slot.ctx is not None:
                await slot.group._end_tasks_of(slot.ctx)
        for slot in doomed:
            if slot.ctx is None:
                # It went with the group of a plugin that was unmounted before it.
                continue
            await slot.group._unmount(slot)
        # Logged when all of them are unmounted, because a plugin is unmounted before the provider that it waits for.
        for slot in reversed(doomed):
            if slot.group._live and not slot.retired:
                missing = ", ".join(service.__name__ for service in slot.group._missing(slot))
                logger.info("'%s' is unmounted%s", slot.name, f", and waits for {missing}" if missing else "")
                if slot.state is State.pending:
                    slot.group._tell_of(PluginChanged(slot.group, slot.id, slot.name, State.pending))

    async def _activate(self, slot: _Slot, target: dict[type, object], *, starting: bool) -> None:
        """Mount the plugin of *slot* against the providers of *target*.

        At a start, a ``mount`` that raises is raised here, and the caller
        stops the group.  After the start, the kernel undoes what the
        plugin did, marks it as failed, logs the error and returns."""
        top = self._top()
        handed: dict[type, object] = {}
        ctx = Context(self, slot.id, slot.plugin, handed)
        slot.ctx, slot.committed, slot.error = ctx, target, None
        slot.epoch += 1
        slot.late = set()
        self._mounted.append(ctx)
        try:
            for service in target:
                handed[service] = await self._hand(service, ctx)
            await slot.plugin.mount(ctx)
            for service in slot.plugin.provides:
                if service not in self._services and service not in slot.late:
                    raise NotProvided(f"'{ctx.name}' says that it provides {service.__name__}, and did not")
            if not starting and self.started:
                await self._tell()
        except BaseException as error:
            if starting:
                raise
            await self._unmount(slot)
            if not isinstance(error, Exception):
                raise
            slot.state, slot.error = State.failed, error
            logger.error("'%s' failed to mount, and stays unmounted until it is replaced: %s: %s", slot.name, type(error).__name__, error)
            await self._failed(slot, error, task=False)
            return
        top._clock += 1
        slot.seq = top._clock
        slot.state = State.active
        self._tell_of(PluginChanged(self, slot.id, slot.name, State.active))
        if not starting and self.started:
            self._begin()
            logger.info("'%s' is mounted", slot.name)

    def _tell_of(self, event: Told) -> None:
        """Fire one of the kernel's own events.  A listener that raises is
        logged, and does not stop what the kernel is doing."""
        try:
            self.events.emit(event)
        except Exception:
            logger.exception("a listener of %s raised", type(event).__name__)

    async def _failed(self, slot: _Slot, error: BaseException, *, task: bool) -> bool:
        """Tell that the plugin of *slot* failed, and ask who takes
        responsibility for it.  The result is whether a listener did."""
        self._tell_of(PluginChanged(self, slot.id, slot.name, State.failed, error))
        try:
            answer = await self.events.serial(PluginFailed(self, slot.id, slot.name, error, task), nearest=True)
        except Exception:
            logger.exception("a listener of PluginFailed raised")
            return False
        return answer is True

    def _task_done(self, ctx: Context, task: asyncio.Task[None]) -> None:
        """Called when a task of a plugin ends, however it ends."""
        top = self._top()
        if task in top._ended or task.cancelled():
            return
        error = task.exception()
        if error is None:
            # It ended by itself.  ``Kernel.run`` runs until a task of the start does that.
            if task in top._watched:
                top._request_stop(None)
            return
        chore = asyncio.create_task(self._task_failed(ctx, error))
        top._chores.add(chore)
        chore.add_done_callback(top._chores.discard)

    async def _task_failed(self, ctx: Context, error: BaseException) -> None:
        """A task of the plugin of *ctx* ended with *error*.  The kernel
        unmounts the plugin, after the plugins that depend on it, marks
        it as failed, and asks who takes responsibility.  When nobody
        does, ``Kernel.run`` stops and raises the error."""
        top = self._top()
        async with self._exclusive():
            slot = self._slots.get(ctx.id)
            logger.error("a task of '%s' ended with an error: %s: %s", ctx.name, type(error).__name__, error)
            if slot is None or slot.ctx is not ctx or slot.state is not State.active:
                # The plugin was unmounted in the meantime: there is nothing left to undo.
                top._request_stop(error)
                return
            slot.failing = True
            try:
                await top._deactivate(top._doomed())
            finally:
                slot.failing = False
            slot.state, slot.error = State.failed, error
            await top._settle()
            if not await self._failed(slot, error, task=True):
                top._request_stop(error)

    def _nothing_left(self) -> None:
        """After a change that a caller asked for: when ``Kernel.run`` is
        running and no task is left, there is nothing to run any more."""
        top = self._top()
        if top._stop_request is not None and top.started and len(top.tasks()) == 0:
            top._request_stop(NothingToRun("the kernel ended every task, and no plugin has started another: there is nothing left to run"))

    def _request_stop(self, error: BaseException | None) -> None:
        """Ask ``Kernel.run`` to stop, and to raise *error* when there is one."""
        if self._stop_request is None or self._stop_request.is_set():
            return
        self._stop_error = error
        self._stop_request.set()

    def fail(self, error: BaseException) -> None:
        """End ``Kernel.run`` with *error*: everything is unmounted, and
        the error is raised.  A plugin that gives up on the deployment
        calls this.  Without ``Kernel.run``, nothing happens."""
        self._top()._request_stop(error)

    async def _unmount(self, slot: _Slot) -> None:
        """End the tasks of one plugin, and undo what it did through its context."""
        ctx = slot.ctx
        if ctx is None:
            return
        await self._end_tasks_of(ctx)
        try:
            await ctx.close()
        finally:
            if ctx in self._mounted:
                self._mounted.remove(ctx)
            slot.ctx, slot.committed = None, {}
            if slot.state is State.active:
                slot.state = State.pending

    async def _end_tasks_of(self, ctx: Context) -> None:
        """End the tasks that the plugin of *ctx* spawned, the last one
        first, and drop its tasks and ``ready`` callbacks that have not
        started yet."""
        self._waiting = [entry for entry in self._waiting if entry[0] is not ctx]
        starting = self._starting()
        starting._ready = [entry for entry in starting._ready if entry[0] is not ctx]
        mine = [entry for entry in self._tasks if entry[0] == ctx.name]
        for entry in reversed(mine):
            self._tasks.remove(entry)
            await self._end(*entry)

    def tasks(self) -> list[asyncio.Task[None]]:
        """The tasks of this group and of each group below that run."""
        return [task for _, task, _ in self._tasks] + [task for below in self._below for task in below.tasks()]

    def left(self) -> list[str]:
        """The names of the tasks that the kernel stopped waiting for and
        that are still running.  A task is listed when it did not end
        within the grace period after it was cancelled, in this group or
        in any other group of the same kernel.  It is no longer listed
        once it has ended.

        An event loop cannot be closed while such a task is running:
        ``asyncio.run`` would wait for it without a time limit.  A
        program that runs a kernel itself can read this list after
        ``stop`` and decide how to end the process."""
        top = self._top()
        top._left = [(name, task) for name, task in top._left if not task.done()]
        return [name for name, _ in top._left]

    def _top(self) -> Group:
        """The group with no group above it."""
        return self if self.above is None else self.above._top()

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None) -> None:
        await self.stop()

    # -- services ----------------------------------------------------------------------

    def get[T](self, service: type[T]) -> T:
        """The service that a mounted plugin provides: one of this group,
        or else of the nearest group above."""
        if service in self._services:
            return self._shared(service)
        if self.above is not None:
            return self.above.get(service)
        raise NotProvided(f"no mounted plugin provides {service.__name__}")

    def own[T](self, service: type[T]) -> T:
        """The service that a mounted plugin of this group itself
        provides: never one from above.  Whoever mounted the group asks
        for what the group has of its own this way."""
        if service not in self._services:
            raise NotProvided(f"no mounted plugin of the group '{self.name}' provides {service.__name__}")
        return self._shared(service)

    def _shared[T](self, service: type[T]) -> T:
        held = self._services[service]
        if isinstance(held, _Factory):
            raise NotProvided(f"{service.__name__} is made for each plugin that needs it: there is no shared object to get")
        return cast(T, held)

    def has(self, service: type) -> bool:
        """Whether a mounted plugin of this group or of a group above
        provides *service* now."""
        return service in self._services or (self.above is not None and self.above.has(service))

    def offer(self, service: type, it: object = NOTHING, by: str = "", id: str | None = None, *, factory: Callable[[Consumer], object] | None = None) -> Callable[[], None]:
        """Keep *it* as the service of this group, and give what takes it
        away again.  ``Context.provide`` uses this.  A service that a
        group above has too is this group's own from now on, for its
        plugins and the groups below, and that is said in the log of the
        program."""
        if service in self._services:
            raise Clash(f"{service.__name__} is provided already")
        if self.above is not None and self.above.has(service):
            logger.info("'%s' provides %s for its group, in place of the one above", by or self.name, service.__name__)
        # An object is checked now.  What a factory makes is checked when it is handed to a plugin.
        self._services[service] = _Factory(factory) if factory is not None else fitting(service, it, f"'{by or self.name}'")
        # The provider is the plugin under *id* at its present mount.  A
        # service that is offered without a plugin is its own provider.
        slot = self._slots.get(id) if id is not None else None
        self._providers[service] = (slot, slot.epoch) if slot is not None else object()

        def take_away() -> None:
            self._services.pop(service, None)
            self._providers.pop(service, None)

        return take_away

    def _late(self, id: str, service: type) -> None:
        """The plugin under *id* provides *service* after its ``mount``.  ``Context.later`` uses this."""
        self._slots[id].late.add(service)

    async def _supply(self, service: type, it: object, by: str, id: str, factory: Callable[[Consumer], object] | None) -> Callable[[], None]:
        """Provide *service* after the ``mount`` of its plugin, and mount
        the plugins that were waiting for it.  ``Provision.provide`` uses this."""
        async with self._exclusive():
            take = self.offer(service, it, by, id, factory=factory)
            if self._live:
                await self._settle()
            return take

    async def _withdraw(self, service: type, take: Callable[[], None]) -> None:
        """Stop providing *service*.  The plugins that were mounted
        against it are unmounted first, and only then is the service
        taken away.  ``Provision.withdraw`` uses this."""
        async with self._exclusive():
            self._leaving.add(service)
            try:
                if self._live:
                    await self._settle()
            finally:
                self._leaving.discard(service)
                take()
            if self._live:
                self._nothing_left()

    def intercept(self, service: type, settings: Mapping[str, Any]) -> Callable[[], None]:
        """Attach *settings* to the use of *service* by the plugins of
        this group and of the groups below, and give what takes them away
        again.  ``Context.intercept`` uses this."""
        attached = self._settings.setdefault(service, [])
        attached.append(settings)

        def take_away() -> None:
            if settings in attached:
                attached.remove(settings)

        return take_away

    def _settings_for(self, service: type) -> dict[str, Any]:
        """The settings attached to *service* for a plugin of this group:
        those of the top-level group first, and those of this group last,
        so that the nearest group wins."""
        merged: dict[str, Any] = {} if self.above is None else self.above._settings_for(service)
        for settings in self._settings.get(service, []):
            merged = laid_over(merged, settings)
        return merged

    async def _hand(self, service: type, ctx: Context) -> object:
        """The object that the plugin of *ctx* gets for *service*.

        It is the shared object, or what the provider's factory makes for
        this plugin.  Each listener of ``Providing`` is around that, and
        the result must be an instance of *service*."""
        holder = self
        while service not in holder._services or service in holder._leaving:
            if holder.above is None:
                raise NotProvided(f"no mounted plugin provides {service.__name__}")
            holder = holder.above
        held = holder._services[service]

        async def made(providing: Providing) -> object:
            if not isinstance(held, _Factory):
                return held
            value = held.make(Consumer(ctx.name, self._settings_for(service), ctx.defer))
            return await value if inspect.isawaitable(value) else value

        value = await self.events.waterfall(Providing(service, ctx.name), made)
        return fitting(service, value, f"the factory or a listener of Providing for '{ctx.name}'")

    def task(self, ctx: Context, run: Callable[[], Coroutine[Any, Any, None]], stop: Callable[[], object] | None) -> None:
        """Keep a task to start when every plugin is mounted and told so.
        ``Context.spawn`` uses this."""
        self._waiting.append((ctx, run, stop))

    def when_ready(self, call: Callable[[], object], ctx: Context | None = None) -> None:
        """Keep *call* for when every plugin is mounted: of this group,
        and while a group above still starts, of that one too, so that
        the calls of all are made in the order of mounting.
        ``Context.ready`` uses this."""
        self._starting()._ready.append((ctx, call))

    def _starting(self) -> Group:
        """The topmost group that this one starts with: itself, under a
        group that runs already or under none."""
        return self if self.above is None or self.above.started else self.above._starting()

    async def _end(self, id: str, task: asyncio.Task[None], stop: Callable[[], object] | None) -> None:
        """End one task: ask it when it has a *stop*, and cancel it when
        it has none or does not end in time."""
        self._top()._ended.add(task)
        if task.done():
            if not task.cancelled():
                task.exception()
            return
        if task is asyncio.current_task():
            # The task is the one that asked for this: a plugin that removes or replaces itself.
            # It cannot wait for its own end, and it ends when it returns.
            return
        if stop is None:
            task.cancel()
        else:
            await self._asked(id, task, stop)
        await asyncio.wait({task}, timeout=self.grace)
        if not task.done():
            logger.error("the task of '%s' did not end when it was cancelled: it is left, and the rest is unmounted", id)
            self._top()._left.append((id, task))
        elif not task.cancelled():
            # What the task raised is ``run``'s to report.
            task.exception()

    async def _asked(self, id: str, task: asyncio.Task[None], stop: Callable[[], object]) -> None:
        """Ask the task to end, give it the grace, and cancel it when it
        has not ended by then."""
        try:
            async with asyncio.timeout(self.grace):
                stopped = stop()
                if inspect.isawaitable(stopped):
                    await stopped
                await asyncio.wait({task})
        except TimeoutError:
            logger.warning("the task of '%s' did not end within %s seconds of being asked to: it is cancelled", id, self.grace)
            task.cancel()


class Kernel(Group):
    """The group at the top: the plugins of a deployment.  ``run`` waits
    on their tasks."""

    def __init__(self, plugins: Mapping[str, Plugin[Any]], *, root: str | Path = ".", grace: float = GRACE) -> None:
        super().__init__(plugins, root=root, grace=grace)

    async def run(self) -> None:
        """Start, run until something ends the run, and stop.  Three things
        end it:

        - a task that was started at the start ends by itself without an
          error;
        - a task of any plugin ends with an error, and no listener of
          ``PluginFailed`` takes responsibility: the error is raised after
          everything is unmounted;
        - a plugin calls ``fail``.

        A task that the kernel ended, because its plugin was unmounted
        while the kernel ran, does not end the run.  When the kernel has
        ended every task and none is left, there is nothing to run."""
        self._stop_request = asyncio.Event()
        self._stop_error = None
        try:
            async with self:
                self._watched = set(self.tasks())
                if len(self._watched) == 0:
                    raise NothingToRun("no plugin has a task: there is nothing to run")
                await self._stop_request.wait()
        finally:
            self._stop_request = None
            self._watched = set()
        if self._stop_error is not None:
            raise self._stop_error

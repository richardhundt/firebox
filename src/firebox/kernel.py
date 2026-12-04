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

from firebox.events import Events
from firebox.plugin import Context, Plugin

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
            self._tasks.append((ctx.name, asyncio.create_task(run(), name=ctx.name), stop))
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
            return self.states()[id]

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
        if service in self._services:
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
        doomed = [slot for slot in active if slot.retired or slot.group._target(slot) != slot.committed]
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

    async def _activate(self, slot: _Slot, target: dict[type, object], *, starting: bool) -> None:
        """Mount the plugin of *slot* against the providers of *target*.

        At a start, a ``mount`` that raises is raised here, and the caller
        stops the group.  After the start, the kernel undoes what the
        plugin did, marks it as failed, logs the error and returns."""
        top = self._top()
        ctx = Context(self, slot.id, slot.plugin, {service: self.get(service) for service in target})
        slot.ctx, slot.committed, slot.error = ctx, target, None
        slot.epoch += 1
        self._mounted.append(ctx)
        try:
            await slot.plugin.mount(ctx)
            for service in slot.plugin.provides:
                if service not in self._services:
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
            return
        top._clock += 1
        slot.seq = top._clock
        slot.state = State.active
        if not starting and self.started:
            self._begin()
            logger.info("'%s' is mounted", slot.name)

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
            return cast(T, self._services[service])
        if self.above is not None:
            return self.above.get(service)
        raise NotProvided(f"no mounted plugin provides {service.__name__}")

    def own[T](self, service: type[T]) -> T:
        """The service that a mounted plugin of this group itself
        provides: never one from above.  Whoever mounted the group asks
        for what the group has of its own this way."""
        if service not in self._services:
            raise NotProvided(f"no mounted plugin of the group '{self.name}' provides {service.__name__}")
        return cast(T, self._services[service])

    def has(self, service: type) -> bool:
        """Whether a mounted plugin of this group or of a group above
        provides *service* now."""
        return service in self._services or (self.above is not None and self.above.has(service))

    def offer(self, service: type, it: object, by: str = "", id: str | None = None) -> Callable[[], None]:
        """Keep *it* as the service of this group, and give what takes it
        away again.  ``Context.provide`` uses this.  A service that a
        group above has too is this group's own from now on, for its
        plugins and the groups below, and that is said in the log of the
        program."""
        if service in self._services:
            raise Clash(f"{service.__name__} is provided already")
        if self.above is not None and self.above.has(service):
            logger.info("'%s' provides %s for its group, in place of the one above", by or self.name, service.__name__)
        self._services[service] = it
        # The provider is the plugin under *id* at its present mount.  A
        # service that is offered without a plugin is its own provider.
        slot = self._slots.get(id) if id is not None else None
        self._providers[service] = (slot, slot.epoch) if slot is not None else object()

        def take_away() -> None:
            self._services.pop(service, None)
            self._providers.pop(service, None)

        return take_away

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
        """Start, wait until a task of a plugin ends by itself, and stop.
        An error of that task is raised after everything is unmounted.
        The tasks are the ones that there are when the kernel has started,
        of each group.  A task that the kernel ended, because its plugin
        was unmounted while the kernel ran, does not stop the kernel."""
        async with self:
            watched = set(self.tasks())
            while True:
                if len(watched) == 0:
                    raise NothingToRun("no plugin has a task: there is nothing to run")
                done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
                ended = [task for task in done if task not in self._ended]
                if len(ended) > 0:
                    break
                watched -= done
                if len(watched) == 0:
                    # Every task of the start was ended by the kernel: wait on the tasks that there are now.
                    watched = set(self.tasks())
        for task in ended:
            task.result()

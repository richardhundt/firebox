"""The kernel: it mounts each plugin when the services that it needs are
provided, and unmounts it when one of them goes.

    async with Kernel({"store": Store(...), "app": WebApp()}) as kernel:
        app = kernel.get(App)

    await Kernel(plugins).run()        # until a task of a plugin ends

Each plugin of a group is run as a **fiber**, a state machine of its own,
after Cordis (arXiv 2608.25512, sections 4.2 and 5.1.3; none of Cordis's
code is used):

    inactive  -> loading   every service that it needs has an active provider
    loading   -> active    its ``mount`` returned, and its services are still the same
    loading   -> unloading its services changed while it was mounted
    active    -> unloading a service that it needs has no provider, or another one
    unloading -> inactive  no other plugin reads its services any more, and its inverses have run
    loading   -> failed    its ``mount`` raised; it is not tried again until it is replaced

A fiber runs its own transitions, as a task.  The kernel has no lock: two
plugins that do not depend on each other are mounted and unmounted side by
side, and a change that is asked for while another is under way does not
wait for it.  A transition that has begun runs to its end, and the fiber
then compares its services again.

A plugin reads the services that it was mounted against until its last
inverse has run.  A provider that leaves stops providing first, and is
unmounted after the plugins that read its services.

A plugin can mount a **group** of plugins under itself (``Context.group``).
A plugin of a group is given a service of its own group, or else of the
nearest group above.  The kernel is the group at the top.

At a start the kernel inserts every plugin and waits until nothing is in
transition.  It then calls the ``Context.ready`` callbacks and starts the
tasks.  A plugin that cannot be mounted does not stop the start: it stays
``inactive`` or ``failed``, and the log says why.

When the kernel stops, the tasks end first, the last one first, and only
then is any plugin unmounted.  Stopping does not wait for ever.  A task
that is asked to end has ``grace`` seconds to do so, and is then cancelled;
one that does not end when it is cancelled is left after the same time, and
the rest is unmounted all the same.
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
from firebox.plugin import NOTHING, Applied, Consumer, Context, Plugin, PluginConfig, Providing, WrongService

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


class NotActive(RuntimeError):
    """A strict run found plugins that are not active after the start."""


class Taken(ValueError):
    """A plugin was added under an id that the group already has."""


class NoSuchPlugin(LookupError):
    """A plugin was removed or replaced under an id that the group does not have."""


class State(StrEnum):
    """Where a plugin of a group is in its lifecycle."""

    inactive = "inactive"
    """Not mounted: a service that it needs has no active provider, or it
    is being taken out."""
    loading = "loading"
    """Its ``mount`` is running."""
    active = "active"
    """Mounted, and what it provides is available."""
    unloading = "unloading"
    """It has stopped providing.  It waits for the plugins that read its
    services, and then its inverses run."""
    failed = "failed"
    """Its ``mount`` or a ``ready`` callback raised, or one of its tasks
    ended with an error.  The kernel does not mount it again until it is
    replaced."""


@dataclass(frozen=True)
class Status:
    """The state of one plugin, as ``Group.states`` reports it."""

    state: State
    waits: tuple[type, ...] = ()
    """The services that an inactive plugin needs and that no active plugin provides."""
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
class PluginRevised(Told):
    """A plugin revised its own entry: it gave itself new settings
    (``Context.revise``), or took itself out (``Context.disable``),
    and then ``config`` is ``None``.  Whoever keeps the deployment
    writes the change down: ``python -m firebox run`` does."""

    group: Group
    id: str
    name: str
    config: PluginConfig | None


@dataclass(frozen=True)
class PluginFailed(Asked[bool]):
    """A plugin failed while the kernel runs, and the kernel asks who
    takes responsibility for it.

    ``task`` is false when the plugin's ``mount`` or one of its ``ready``
    callbacks raised, and true when one of its tasks ended with an error.
    In both cases the plugin is unmounted and ``failed`` when the question
    is asked.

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


def declared(plugin: Plugin[Any], root: Path) -> None:
    """Make the plugins of each group that *plugin* declares, at any
    depth.  An entry of such a group that is wrong raises here, before
    anything of a running group is changed."""
    found = plugin.declared_group(root)
    if found is not None:
        inner, within = found
        for one in inner.values():
            declared(one, within)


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


class _Fiber:
    """One plugin of a group, as a state machine of its own.

    ``target`` is the provider of each service that the plugin needs, as
    things stand; ``None`` when the plugin ought not to be mounted.
    ``committed`` is the same for the mount that there is: the plugin reads
    those providers until its last inverse has run.  The fiber is driven
    by comparing the two.  ``inertia`` is the transition in flight: once
    begun, it runs to its end before the fiber looks at its target again."""

    def __init__(self, group: Group, id: str, plugin: Plugin[Any]) -> None:
        self.group = group
        self.id = id
        self.plugin = plugin
        self.state = State.inactive
        self.ctx: Context | None = None
        self.target: dict[type, object] | None = None
        self.committed: dict[type, object] = {}
        self.inertia: asyncio.Task[None] | None = None
        self.epoch = 0
        """How often the plugin was mounted.  A provider is identified by
        its fiber and its epoch, so that a plugin that was mounted again
        is a new provider."""
        self.seq = 0
        """The position of this mount among all mounts of the kernel."""
        self.retired = False
        """Whether the plugin is being taken out."""
        self.private = object()
        """The realm of this plugin's own: a service that its entry isolates with ``True`` is kept under it."""
        self.halted = False
        """Whether the plugin's group is being stopped and has come to this plugin."""
        self.error: BaseException | None = None
        """What the plugin failed with.  A fiber with an error is not
        mounted again: a retry is a revision, which is a new fiber."""

    @property
    def name(self) -> str:
        return self.group.path(self.id)

    def wanted(self) -> dict[type, object] | None:
        """The target as things stand now."""
        group = self.group
        if self.retired or self.halted or self.error is not None or not group._live:
            return None
        return group._target(self)

    def refresh(self) -> None:
        """Compute the target again, and begin a transition when the fiber
        is at rest and the target calls for one."""
        self.target = self.wanted()
        if self.inertia is None and self._due():
            self.inertia = asyncio.create_task(self._drive(), name=f"firebox:{self.name}")

    def _due(self) -> bool:
        if self.state is State.active:
            return self.target != self.committed
        return self.state is State.inactive and self.target is not None

    async def settled(self) -> None:
        """Wait until no transition of this fiber is in flight."""
        while self.inertia is not None and self.inertia is not asyncio.current_task():
            await asyncio.wait({self.inertia})

    async def _drive(self) -> None:
        try:
            while self._due():
                if self.state is State.active:
                    await self._unload()
                else:
                    await self._load()
        finally:
            self.inertia = None

    def _become(self, state: State) -> None:
        self.state = state
        group = self.group
        if group._live and not group._closing and not group._top()._stopping:
            group._tell_of(PluginChanged(group, self.id, self.name, state, self.error if state is State.failed else None))

    async def _load(self) -> None:
        """Mount the plugin against its target."""
        group, top = self.group, self.group._top()
        target = self.target
        assert target is not None
        handed: dict[type, object] = {}
        ctx = Context(group, self.id, self.plugin, handed)
        self.ctx, self.committed = ctx, dict(target)
        self.epoch += 1
        self._become(State.loading)
        try:
            for service in target:
                handed[service] = await group._hand(service, ctx)
            await self.plugin.mount(ctx)
        except Exception as error:
            if isinstance(error, NotProvided) and self.target != self.committed:
                # A service went while the plugin was being mounted: that is no fault of the plugin.
                await self._unload()
                return
            await self._fail(error, task=False)
            return
        if self.target != self.committed:
            # The services changed while ``mount`` ran.  The mount has landed, and is undone.
            await self._unload()
            return
        top._clock += 1
        self.seq = top._clock
        self._become(State.active)
        if top.started:
            logger.info("'%s' is mounted", self.name)
        # What the plugin provides is available from now on.
        top._refresh()
        if group.started:
            # The group runs already: the plugin is told, and its tasks begin, at once.
            for call in group._ready_of(ctx):
                try:
                    done = call()
                    if inspect.isawaitable(done):
                        await done
                except Exception as error:
                    await self._fail(error, task=False)
                    return
            group._begin()

    async def _unload(self) -> None:
        """Stop providing, wait for the plugins that read a service of
        this mount, and then undo what the plugin did."""
        group, top = self.group, self.group._top()
        self._become(State.unloading)
        # The plugins that depend on this one compute their targets again, against a provider that has left.
        top._refresh()
        me = (self, self.epoch)
        while True:
            relying = [fiber for fiber in top._all() if fiber is not self and fiber.ctx is not None and me in fiber.committed.values()]
            if len(relying) == 0:
                break
            for fiber in relying:
                fiber.refresh()
            if all(fiber.inertia is None for fiber in relying):
                logger.error("'%s' is unmounted while %s still read its services", self.name, ", ".join(f"'{fiber.name}'" for fiber in relying))
                break
            await asyncio.gather(*(fiber.settled() for fiber in relying))
        ctx = self.ctx
        if ctx is not None:
            await group._end_tasks_of(ctx)
            try:
                await ctx.close()
            finally:
                self.ctx, self.committed = None, {}
        self._become(State.failed if self.error is not None else State.inactive)
        if group._live and not group._closing and not self.retired and self.error is None and top.started:
            missing = ", ".join(service.__name__ for service in group._missing(self))
            logger.info("'%s' is unmounted%s", self.name, f", and waits for {missing}" if missing else "")

    async def _fail(self, error: Exception, *, task: bool) -> None:
        """The plugin failed: undo what it did, keep the error, and ask
        who takes responsibility."""
        self.error, self.target = error, None
        what = "a task of '%s' ended with an error" if task else "'%s' failed to mount, and stays unmounted until it is replaced"
        logger.error(what + ": %s: %s", self.name, type(error).__name__, error)
        await self._unload()
        self.group._top()._chore(self.group._ask(self, error, task=task))


class Group:
    """Some plugins that are mounted together, each under the id of its
    entry: at the top, where it is the ``Kernel``, or under a plugin of
    the group *above*, by ``Context.group``.

    A need is met by a plugin of the group, or else by one of a group
    above.  Two plugins that provide one service are a ``Clash``, which is
    raised before anything of the group is mounted.  A plugin whose need
    nobody provides is ``inactive`` and waits; a plugin whose mount fails
    is ``failed``, and the others are mounted all the same.
    """

    def __init__(self, plugins: Mapping[str, Plugin[Any]], *, root: str | Path = ".", grace: float = GRACE, above: Group | None = None, name: str = "") -> None:
        self.plugins = dict(plugins)
        self.above = above
        self.owner: Plugin[Any] | None = None
        """The plugin that mounted this group; at the top, none."""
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
        self._fibers: dict[str, _Fiber] = {id: _Fiber(self, id, plugin) for id, plugin in self.plugins.items()}
        self._store: dict[tuple[type, object], object] = {}
        """At the top: each service that is provided, under its type and its realm."""
        self._owners: dict[tuple[type, object], object] = {}
        """At the top: what identifies the provider of each of them."""
        self._leaving: set[tuple[type, object]] = set()
        self._realms: dict[type, object] = {}
        """The realm of each service that this group's entry isolates.  A service that is not here is in the realm of the group above."""
        self._isolate_all = False
        """Whether every service that a plugin of this group provides has a realm of the group's own."""
        self._private = object()
        """The services of this group that are being withdrawn: no plugin is mounted against them any more."""
        self._settings: dict[type, list[Mapping[str, Any]]] = {}
        """The settings that plugins of this group attached to the use of a service."""
        self._ready: list[tuple[Context | None, Callable[[], object]]] = []
        self._waiting: list[tuple[Context, Callable[[], Coroutine[Any, Any, None]], Callable[[], object] | None]] = []
        self._tasks: list[tuple[str, asyncio.Task[None], Callable[[], object] | None]] = []
        self._below: list[Group] = []
        self._left: list[tuple[str, asyncio.Task[None]]] = []
        self._live = False
        """Whether the group is mounted: from its start until its stop."""
        self._closing = False
        """Whether the group is being stopped: none of its plugins is to be mounted."""
        self._stopping = False
        """At the top: whether the kernel is being stopped."""
        self._asking: set[asyncio.Task[Any]] = set()
        """At the top: the tasks that asked for a change and wait for it.
        Such a task is not ended with its plugin: it ends when it returns."""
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

    def _order(self, plugins: Mapping[str, Plugin[Any]], *, unmet: bool = True, circles: bool = True, provided: set[tuple[type, object]] | None = None) -> list[str]:
        """The mount order of *plugins* as the plugins of this group.  It
        reads declarations only, so it also checks a set of plugins that
        the group does not have yet.  With *unmet* false, a need that no
        plugin declares is not an error.  With *circles* false, plugins
        that need each other in a circle are no error either: they come
        last, as they are listed.  *provided* is each service that a
        plugin of the kernel says it provides, with its realm; with none,
        it is read from the kernel as it is."""
        keys = {id: self._keys(id, plugin) for id, plugin in plugins.items()}
        providers: dict[tuple[type, object], str] = {}
        for id, plugin in plugins.items():
            for service in plugin.provides:
                key = keys[id](service)
                if key in providers:
                    raise Clash(f"'{self.path(providers[key])}' and '{self.path(id)}' both provide {service.__name__}")
                providers[key] = id
        after: dict[str, set[str]] = {}
        for id, plugin in plugins.items():
            needs = [service for service in plugin.needed(self.root) if service not in plugin.provides]
            if unmet:
                if provided is None:
                    provided = {key for _, _, key in self._top()._provisions()}
                for service in needs:
                    if keys[id](service) not in providers and keys[id](service) not in provided:
                        raise Unmet(f"'{self.path(id)}' needs {service.__name__}, and no plugin provides it")
            after[id] = {providers[keys[id](service)] for service in needs if keys[id](service) in providers} - {id}
        order: list[str] = []
        while len(order) < len(after):
            ready = [id for id in after if id not in order and after[id] <= set(order)]
            if len(ready) == 0:
                if not circles:
                    return order + [id for id in after if id not in order]
                left = [self.path(id) for id in after if id not in order]
                raise Cycle(f"these plugins need each other in a circle: {', '.join(left)}")
            order.append(ready[0])
        return order

    def check(self) -> None:
        """Read the declarations of this group and of every group below
        it, mounted or declared by an entry, and raise the first ``Clash``,
        ``Unmet`` or ``Cycle``.  Nothing is mounted.  ``plan`` and a strict
        run use this: a start does not, because a plugin that cannot be
        mounted now may be mountable later.

        A group that a plugin builds in its ``mount`` is not declared,
        and is checked only while it is mounted."""
        groups = list(self._tree())
        named: dict[tuple[type, object], str] = {}
        for group in groups:
            for id, fiber in group._fibers.items():
                for service in fiber.plugin.provides:
                    key = group._key(service, fiber.plugin, fiber.private)
                    if key in named:
                        raise Clash(f"'{named[key]}' and '{group.path(id)}' both provide {service.__name__}")
                    named[key] = group.path(id)
        provided = set(named) | {key for _, _, key in self._top()._provisions()}
        for group in groups:
            group._order(group.plugins, provided=provided)

    def _tree(self) -> Iterator[Group]:
        """This group and the groups below it: the mounted group of a
        plugin that has one, and otherwise the group that the plugin
        declares, made for the reading and not mounted."""
        yield self
        for id, fiber in self._fibers.items():
            mounted = [group for group in self._below if group.owner is fiber.plugin]
            if len(mounted) > 0:
                for group in mounted:
                    yield from group._tree()
                continue
            declared = fiber.plugin.declared_group(self.root)
            if declared is not None:
                inner, root = declared
                group = Group(inner, root=root, grace=self.grace, above=self, name=self.path(id))
                group._adopt(fiber.plugin, fiber.private, fiber.plugin.isolate)
                yield from group._tree()

    def _provisions(self) -> Iterator[tuple[str, type, tuple[type, object]]]:
        """Each service that a plugin of this group, or of a group below
        it, says that it provides: the plugin's name, the service, and the
        service with its realm."""
        for group in self._tree():
            for id, fiber in group._fibers.items():
                for service in fiber.plugin.provides:
                    yield group.path(id), service, group._key(service, fiber.plugin, fiber.private)

    def _clashes(self, plugins: Mapping[str, Plugin[Any]]) -> None:
        """Raise ``Clash`` when *plugins*, as the plugins of this group,
        would have two plugins of the kernel provide one service in one
        realm.  A service has one possible provider in a realm."""
        direct = {self.path(id) for id in self._fibers}
        named: dict[tuple[type, object], str] = {}
        trial = Group(plugins, root=self.root, grace=self.grace, above=self.above, name=self.name)
        trial._realms, trial._isolate_all, trial._private, trial.owner = self._realms, self._isolate_all, self._private, self.owner
        for id, fiber in trial._fibers.items():
            held = self._fibers.get(id)
            if held is not None and held.plugin is fiber.plugin:
                fiber.private = held.private
        for name, service, key in trial._provisions():
            if key in named and named[key] != name:
                raise Clash(f"'{named[key]}' and '{name}' both provide {service.__name__}")
            named[key] = name
        # Beside every other plugin of the kernel, as the kernel is: not this group's own, which *plugins* take the place of.
        for name, service, key in self._top()._provisions():
            if name not in direct and key in named and named[key] != name:
                raise Clash(f"'{named[key]}' and '{name}' both provide {service.__name__}")

    # -- realms ------------------------------------------------------------------------

    def realm(self, service: type) -> object:
        """The realm in which a plugin of this group reads and provides
        *service*: the one that this group's entry gave it, or else the
        realm of the group above.  ``None`` is the realm that the whole
        kernel shares."""
        if service in self._realms:
            return self._realms[service]
        if self._isolate_all and self._declares(service):
            return self._private
        return None if self.above is None else self.above.realm(service)

    def _adopt(self, owner: Plugin[Any], private: object, isolate: Mapping[type, bool | str] | bool) -> None:
        """Take *owner* as the plugin that mounts this group, with the
        realms that *isolate* gives the group.  *private* is the realm of
        the owner's own, which the group shares with its owner."""
        self.owner = owner
        if isolate is True:
            self._isolate_all = True
        elif isinstance(isolate, Mapping):
            for service, value in isolate.items():
                if value is True:
                    self._realms[service] = private
                elif isinstance(value, str):
                    self._realms[service] = ("named", value)

    def _key(self, service: type, plugin: Plugin[Any], private: object) -> tuple[type, object]:
        """*service* with the realm in which *plugin*, a plugin of this
        group, reads and provides it: the realm of the plugin's own entry
        when the entry isolates the service, and else the group's."""
        isolate = plugin.isolate
        if isinstance(isolate, Mapping):
            value = isolate.get(service)
            if value is True:
                return service, private
            if isinstance(value, str):
                return service, ("named", value)
        return service, self.realm(service)

    def _keys(self, id: str, plugin: Plugin[Any]) -> Callable[[type], tuple[type, object]]:
        """``_key`` for *plugin* under *id*: with the realm of the plugin's
        own when the group has the plugin, and a new one otherwise."""
        held = self._fibers.get(id)
        private = held.private if held is not None and held.plugin is plugin else object()
        return lambda service: self._key(service, plugin, private)

    # -- starting and stopping ---------------------------------------------------------

    async def start(self, *, strict: bool = False) -> None:
        """Insert every plugin and wait until nothing is in transition;
        then tell each mounted plugin that it is ready, and start the
        tasks that they spawned; with them, the plugins of each group
        that one of them mounts.

        A plugin that cannot be mounted does not stop the start.  It is
        ``inactive`` when a service that it needs has no provider, and
        ``failed`` when its ``mount`` raised.  The log names each.

        With *strict*, such a plugin is an error: no task starts,
        everything is unmounted again, and ``NotActive`` is raised, which
        names each plugin that is not active and why.  Its cause is the
        error of the first plugin that failed."""
        if self.above is None:
            self._ended.clear()
            self._clashes(self.plugins)
        self._live = True
        try:
            self._top()._refresh()
            await self.quiet()
            await self._tell()
            await self.quiet()
            if strict:
                # Before any task starts: a strict start that fails has run nothing.
                self._strict()
        except BaseException:
            await self.stop()
            raise
        self._begin()
        for fiber in self._all():
            if fiber.state is State.inactive and fiber.group._live:
                missing = ", ".join(service.__name__ for service in fiber.group._missing(fiber))
                logger.warning("'%s' is not mounted: it waits for %s", fiber.name, missing or "nothing that the kernel knows of")

    def _strict(self) -> None:
        """Raise ``NotActive`` when a plugin of the kernel is not active."""
        wrong: list[str] = []
        for fiber in self._all():
            if fiber.state is State.active:
                continue
            if fiber.error is not None:
                wrong.append(f"'{fiber.name}' failed: {type(fiber.error).__name__}: {fiber.error}")
            else:
                missing = ", ".join(service.__name__ for service in fiber.group._missing(fiber))
                wrong.append(f"'{fiber.name}' waits for {missing}" if missing else f"'{fiber.name}' is {fiber.state}")
        if len(wrong) > 0:
            first = next((fiber.error for fiber in self._all() if fiber.error is not None), None)
            raise NotActive("not every plugin is active: " + "; ".join(wrong)) from first

    async def quiet(self) -> None:
        """Wait until no plugin of the kernel is in transition.  A call
        from inside a transition does not wait for that one."""
        top, me = self._top(), asyncio.current_task()
        while True:
            running = [fiber.inertia for fiber in top._all() if fiber.inertia is not None and fiber.inertia is not me]
            if len(running) == 0:
                return
            await asyncio.wait(running)

    async def _quiet_below(self) -> None:
        """``quiet`` for the plugins of this group and of the groups below it."""
        me = asyncio.current_task()
        while True:
            running = [fiber.inertia for fiber in self._all() if fiber.inertia is not None and fiber.inertia is not me]
            if len(running) == 0:
                return
            await asyncio.wait(running)

    async def _changed(self) -> None:
        """After a change that somebody asked for: have every fiber compare
        its target, and wait until every plugin that was at rest is at
        rest again.  The task that asked is not ended with its plugin
        meanwhile."""
        top, me = self._top(), asyncio.current_task()
        added = me is not None and me not in top._asking
        if added and me is not None:
            top._asking.add(me)
        # A transition that was under way before this change is another change's: this one does not wait for it.
        before = {fiber.inertia for fiber in top._all() if fiber.inertia is not None}
        try:
            top._refresh()
            while True:
                running = [fiber.inertia for fiber in top._all() if fiber.inertia is not None and fiber.inertia is not me and fiber.inertia not in before]
                if len(running) == 0:
                    break
                await asyncio.wait(running)
            # A task that the change started has its first turn before the caller goes on.
            await asyncio.sleep(0)
        finally:
            if added and me is not None:
                top._asking.discard(me)

    def _refresh(self) -> None:
        """Have every fiber of this group and of the groups below compare its target."""
        for fiber in list(self._all()):
            fiber.refresh()

    async def _tell(self) -> None:
        """Call the ``ready`` callbacks that wait, in the order in which
        they were registered.  A callback that raises fails its plugin."""
        while len(self._ready) > 0:
            ctx, call = self._ready.pop(0)
            try:
                done = call()
                if inspect.isawaitable(done):
                    await done
            except Exception as error:
                if ctx is None:
                    raise
                fiber = ctx._group._fibers.get(ctx.id)
                if fiber is None or fiber.ctx is not ctx:
                    raise
                await ctx._group._fault(fiber, error, task=False)

    def _ready_of(self, ctx: Context) -> list[Callable[[], object]]:
        """The ``ready`` callbacks of the plugin of *ctx* that wait, taken out of the list."""
        mine = [call for owner, call in self._ready if owner is ctx]
        self._ready = [entry for entry in self._ready if entry[0] is not ctx]
        return mine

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

    async def below(self, owner: Context, plugins: Mapping[str, Plugin[Any]], name: str, root: Path, isolate: Mapping[type, bool | str] | bool | None = None) -> Group:
        """Mount *plugins* as a group below this one, for the plugin of
        *owner*.  ``Context.group`` uses this.  It returns when no plugin
        of the new group is in transition: a plugin of it that waits for
        a service is ``inactive`` then."""
        group = Group(plugins, root=root, grace=self.grace, above=self, name=self.path(name))
        mounting = self._fibers.get(owner.id)
        private = mounting.private if mounting is not None and mounting.ctx is owner else object()
        group._adopt(owner._plugin, private, owner._plugin.isolate if isolate is None else isolate)
        group._clashes(group.plugins)
        self._below.append(group)
        group.events.join(self.events)
        # Stopped with the plugin that mounted it, whatever becomes of the mounting below.
        owner.at_close(group.stop)
        group._live = True
        try:
            group._refresh()
            await group._quiet_below()
            if self.started:
                # The group above runs already: this one is told and begins at once.
                await group._tell()
                await group._quiet_below()
                group._begin()
        except BaseException:
            await group.stop()
            raise
        return group

    async def stop(self) -> None:
        """End each task, the last one first, and those of the groups
        below before; then unmount each plugin, the last one first.  A
        group that is stopped is below nothing any more."""
        top = self._top()
        if self.above is None:
            self._stopping = True
            for chore in list(self._chores):
                if chore is not asyncio.current_task():
                    chore.cancel()
        try:
            self._ready.clear()
            await self._end_tasks()
            self._closing = True
            # One after another, in the reverse of the order of mounting: a provider after the plugins that read it.
            for fiber in sorted(self._fibers.values(), key=lambda fiber: fiber.seq, reverse=True):
                fiber.halted = True
                fiber.refresh()
                await fiber.settled()
            # A plugin that was still being mounted when the stop began is unmounted now.
            top._refresh()
            await self._quiet_below()
        finally:
            self.started = False
            self._live = False
            self._closing = False
            if self.above is None:
                self._stopping = False
            for fiber in self._fibers.values():
                fiber.state, fiber.ctx, fiber.committed, fiber.target, fiber.error, fiber.halted = State.inactive, None, {}, None, None, False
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

    async def add(self, id: str, plugin: Plugin[Any]) -> Status:
        """Add *plugin* to the group under *id*, also while the group runs.

        The kernel mounts the plugin if every service that it needs is
        provided.  It then calls the plugin's ``ready`` callbacks, starts
        its tasks, and mounts the plugins that were waiting for its
        services.  The call returns when the kernel is quiet again, with
        the plugin's state then: a ``mount`` that raises does not raise
        here, and makes the plugin ``failed``.

        ``Taken`` and ``Clash`` are raised before anything changes.  A
        plugin whose service no plugin provides is added all the same: it
        is inactive, and the result says what it waits for."""
        if id in self._fibers:
            raise Taken(f"the group has a plugin '{self.path(id)}' already")
        self._admit(id, plugin)
        self.plugins[id] = plugin
        fiber = self._fibers[id] = _Fiber(self, id, plugin)
        if self._live:
            await self._changed()
            if fiber.state is State.inactive and not fiber.retired:
                self._tell_of(PluginChanged(self, id, self.path(id), State.inactive))
            self._nothing_left()
        return self._status(fiber)

    async def remove(self, id: str) -> None:
        """Take the plugin under *id* out of the group.

        The plugins that depend on it are unmounted first, and become
        inactive.  They are mounted again when another plugin provides
        the services."""
        fiber = self._fiber(id)
        fiber.retired = True
        try:
            if self._live:
                await self._changed()
                await fiber.settled()
        finally:
            if self._fibers.get(id) is fiber:
                del self._fibers[id]
                del self.plugins[id]
        if self._live:
            # A plugin that read the removed plugin's service may now read the one of a group above.
            await self._changed()
            self._tell_of(PluginRemoved(self, id, self.path(id)))
            self._nothing_left()

    async def replace(self, id: str, plugin: Plugin[Any]) -> Status:
        """Put *plugin* in the place of the plugin under *id*.

        The kernel unmounts the old plugin after the plugins that depend
        on it, mounts the new one, and mounts the dependents again.
        Replacing a plugin with itself restarts it, and clears a failure.
        The result is the new plugin's state."""
        old = self._fiber(id)
        self._admit(id, plugin)
        old.retired = True
        if self._live:
            await self._changed()
            await old.settled()
        self.plugins[id] = plugin
        fiber = self._fibers[id] = _Fiber(self, id, plugin)
        if self._live:
            await self._changed()
            self._nothing_left()
        return self._status(fiber)

    async def apply(self, plugins: Mapping[str, Plugin[Any]]) -> Applied:
        """Make *plugins* the plugins of the group, also while it runs,
        with as little change as that takes.  The plugins are compared
        with the present ones by id, and each difference gets the least
        disruptive operation:

        - a new id is added, and an id that is gone is removed;
        - a plugin of another class is replaced;
        - a plugin of the same class with other settings is asked to
          take them in place (``Plugin.reconfigure``), and replaced when
          it does not;
        - a plugin that mounts a group takes the new plugins of its group
          in place, by these same rules, so only what changed inside the
          group is unmounted;
        - a plugin whose entry carries other metadata (``intercept``)
          gets the new metadata, and nothing is unmounted.

        The kernel unmounts what goes before it mounts what comes, and
        the plugins that depend on a changed plugin follow as for
        ``add``, ``remove`` and ``replace``.  ``Clash``, and an entry of a
        declared group that is wrong, are raised before anything changes.
        The result says what was done, a plugin inside a group by its
        path."""
        self._clashes(plugins)
        for plugin in plugins.values():
            declared(plugin, self.root)
        final: dict[str, Plugin[Any]] = {}
        kept: set[str] = set()
        result = Applied()
        updated: list[str] = []
        intercepted: list[str] = []
        for id, plugin in plugins.items():
            fiber = self._fibers.get(id)
            held = None if fiber is None else fiber.plugin
            final[id] = plugin
            if fiber is None or held is None or type(held) is not type(plugin) or held.isolate != plugin.isolate:
                # Another class, or other realms: the plugin is replaced.
                continue
            groups = held.declared_group(self.root) is not None
            if held.config == plugin.config and not groups:
                kept.add(id)
            elif fiber.state is State.active:
                took = await held.reconfigure(plugin.config)
                if took is False:
                    continue
                held.config = plugin.config
                kept.add(id)
                if isinstance(took, Applied):
                    result += took.under(id)
                else:
                    updated.append(id)
            elif held.config == plugin.config:
                # A group that is not mounted now: its plugins are compared when it is.
                kept.add(id)
            else:
                continue
            final[id] = held
            if held.intercept != plugin.intercept:
                held.intercept = plugin.intercept
                intercepted.append(id)
        removed = [id for id in self.plugins if id not in plugins]
        replaced = [id for id in plugins if id in self.plugins and id not in kept]
        added = [id for id in plugins if id not in self.plugins]
        going = [self._fibers[id] for id in (*removed, *replaced)]
        for fiber in going:
            fiber.retired = True
        if self._live:
            await self._changed()
            for fiber in going:
                await fiber.settled()
        self._fibers = {id: self._fibers[id] if id in kept else _Fiber(self, id, plugin) for id, plugin in final.items()}
        self.plugins = dict(final)
        if self._live:
            await self._changed()
            for id in removed:
                self._tell_of(PluginRemoved(self, id, self.path(id)))
            for id in (*added, *replaced):
                if self._fibers[id].state is State.inactive:
                    self._tell_of(PluginChanged(self, id, self.path(id), State.inactive))
            self._nothing_left()
        return Applied(tuple(added), tuple(removed), tuple(replaced), tuple(updated), tuple(intercepted)) + result

    async def revise(self, id: str, config: PluginConfig) -> Status:
        """Give the plugin under *id* new settings: it takes them in place
        (``Plugin.reconfigure``), or else a plugin of the same class that
        is made from *config* takes its place.  The kernel then fires
        ``PluginRevised``.  ``Context.revise`` uses this."""
        fiber = self._fiber(id)
        held = fiber.plugin
        took = await held.reconfigure(config) if fiber.state is State.active else False
        if took is False:
            new = type(held)(config)
            new.intercept = held.intercept
            await self.replace(id, new)
        else:
            held.config = config
        self._tell_of(PluginRevised(self, id, self.path(id), config))
        return self._status(self._fiber(id))

    async def disable(self, id: str) -> None:
        """Take the plugin under *id* out of the group, as its own
        decision, and fire ``PluginRevised`` with no settings.
        ``Context.disable`` uses this."""
        await self.remove(id)
        self._tell_of(PluginRevised(self, id, self.path(id), None))

    def states(self) -> dict[str, Status]:
        """The state of each plugin of the group, by id."""
        return {id: self._status(fiber) for id, fiber in self._fibers.items()}

    def _status(self, fiber: _Fiber) -> Status:
        return Status(fiber.state, self._missing(fiber) if fiber.state is State.inactive else (), fiber.error)

    def _fiber(self, id: str) -> _Fiber:
        if id not in self._fibers:
            raise NoSuchPlugin(f"the group has no plugin '{self.path(id)}'")
        return self._fibers[id]

    def _admit(self, id: str, plugin: Plugin[Any]) -> None:
        """Check that *plugin* can join the group under *id*: a service
        has one possible provider in a group, so a second plugin that
        says it provides one is a ``Clash``.  A need that no plugin
        declares, and a circle of needs, are no errors: the plugin is
        inactive until its services are provided."""
        self._clashes({**{other: there for other, there in self.plugins.items() if other != id}, id: plugin})

    def _target(self, fiber: _Fiber) -> dict[type, object] | None:
        """The provider of each service that the plugin needs, as things
        stand now; ``None`` when one of them is not provided."""
        target: dict[type, object] = {}
        for service in fiber.plugin.needed(self.root):
            if service in fiber.plugin.provides:
                continue
            provider = self._provider(service, fiber)
            if provider is None:
                return None
            target[service] = provider
        return target

    def _declares(self, service: type) -> bool:
        """Whether a plugin of this group says that it provides *service*."""
        return any(service in fiber.plugin.provides for fiber in self._fibers.values())

    def _provider(self, service: type, fiber: _Fiber | None = None) -> object | None:
        """What identifies the provider of *service* now, for *fiber*, a
        plugin of this group, or with none for the group itself: whoever
        provides the service in the realm that is read.  A plugin provides
        only while it is active."""
        top = self._top()
        key = (service, self.realm(service)) if fiber is None else self._key(service, fiber.plugin, fiber.private)
        if key not in top._store or key in top._leaving:
            return None
        provider = top._owners[key]
        if isinstance(provider, tuple):
            owner, epoch = cast("tuple[_Fiber, int]", provider)
            if owner.state is not State.active or owner.epoch != epoch:
                return None
        return provider

    def _missing(self, fiber: _Fiber) -> tuple[type, ...]:
        return tuple(service for service in fiber.plugin.needed(self.root) if service not in fiber.plugin.provides and self._provider(service, fiber) is None)

    def _all(self) -> Iterator[_Fiber]:
        """Every plugin of this group and of the groups below it."""
        yield from list(self._fibers.values())
        for below in list(self._below):
            yield from below._all()

    def _chore(self, work: Coroutine[Any, Any, None]) -> None:
        """Do *work* in the background, at the top: it is cancelled when the kernel stops."""
        top = self._top()
        chore = asyncio.create_task(work)
        top._chores.add(chore)
        chore.add_done_callback(top._chores.discard)

    async def _fault(self, fiber: _Fiber, error: Exception, *, task: bool) -> None:
        """A plugin failed outside its own transition: a ``ready``
        callback at a start, or one of its tasks.  The plugin is
        unmounted after the plugins that depend on it, and is ``failed``."""
        what = "a task of '%s' ended with an error" if task else "'%s' failed when it was told that it is ready, and stays unmounted until it is replaced"
        logger.error(what + ": %s: %s", fiber.name, type(error).__name__, error)
        fiber.error = error
        self._top()._refresh()
        await fiber.settled()
        self._chore(self._ask(fiber, error, task=task))

    async def _ask(self, fiber: _Fiber, error: BaseException, *, task: bool) -> None:
        """Ask who takes responsibility for a plugin that failed.  When a
        task failed and nobody does, ``Kernel.run`` stops and raises the
        error."""
        try:
            answer = await self.events.serial(PluginFailed(self, fiber.id, fiber.name, error, task), nearest=True)
        except Exception:
            logger.exception("a listener of PluginFailed raised")
            answer = False
        if task and answer is not True:
            self._top()._request_stop(error)

    def _tell_of(self, event: Told) -> None:
        """Fire one of the kernel's own events.  A listener that raises is
        logged, and does not stop what the kernel is doing."""
        try:
            self.events.emit(event)
        except Exception:
            logger.exception("a listener of %s raised", type(event).__name__)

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
        self._chore(self._task_failed(ctx, error))

    async def _task_failed(self, ctx: Context, error: BaseException) -> None:
        """A task of the plugin of *ctx* ended with *error*.  The kernel
        unmounts the plugin, after the plugins that depend on it, marks
        it as failed, and asks who takes responsibility.  When nobody
        does, ``Kernel.run`` stops and raises the error."""
        top = self._top()
        fiber = self._fibers.get(ctx.id)
        if fiber is None or fiber.ctx is not ctx or fiber.state is not State.active or not isinstance(error, Exception):
            # The plugin was unmounted in the meantime: there is nothing left to undo.
            logger.error("a task of '%s' ended with an error: %s: %s", ctx.name, type(error).__name__, error)
            top._request_stop(error)
            return
        await self._fault(fiber, error, task=True)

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
        """The service that a mounted plugin provides, in the realm in
        which the plugins of this group read it."""
        return self._shared(service, (service, self.realm(service)))

    def own[T](self, service: type[T]) -> T:
        """The service that a mounted plugin of this group itself
        provides.  Whoever mounted the group asks for what the group has
        of its own this way."""
        top = self._top()
        for key, provider in top._owners.items():
            if key[0] is service and isinstance(provider, tuple) and cast("tuple[_Fiber, int]", provider)[0].group is self:
                return self._shared(service, key)
        raise NotProvided(f"no mounted plugin of the group '{self.name}' provides {service.__name__}")

    def _shared[T](self, service: type[T], key: tuple[type, object]) -> T:
        store = self._top()._store
        if key not in store:
            raise NotProvided(f"no mounted plugin provides {service.__name__}")
        held = store[key]
        if isinstance(held, _Factory):
            raise NotProvided(f"{service.__name__} is made for each plugin that needs it: there is no shared object to get")
        return cast(T, held)

    def has(self, service: type) -> bool:
        """Whether a mounted plugin provides *service* now, in the realm
        in which the plugins of this group read it."""
        return (service, self.realm(service)) in self._top()._store

    def offer(self, service: type, it: object = NOTHING, by: str = "", id: str | None = None, *, factory: Callable[[Consumer], object] | None = None) -> Callable[[], None]:
        """Keep *it* as the service, in the realm in which the plugin under
        *id* provides it, and give what takes it away again.
        ``Context.provide`` uses this.  A service that is provided in a
        realm of its own, and not in the one that the whole kernel shares,
        is said in the log of the program."""
        top = self._top()
        fiber = self._fibers.get(id) if id is not None else None
        key = (service, self.realm(service)) if fiber is None else self._key(service, fiber.plugin, fiber.private)
        if key in top._store:
            raise Clash(f"{service.__name__} is provided already")
        realm = key[1]
        if isinstance(realm, tuple):
            logger.info("'%s' provides %s in the realm '%s'", by or self.name, service.__name__, realm[1])
        elif realm is not None:
            logger.info("'%s' provides %s in a realm of its own", by or self.name, service.__name__)
        # An object is checked now.  What a factory makes is checked when it is handed to a plugin.
        top._store[key] = _Factory(factory) if factory is not None else fitting(service, it, f"'{by or self.name}'")
        # The provider is the plugin under *id* at its present mount.  A
        # service that is offered without a plugin is its own provider.
        top._owners[key] = (fiber, fiber.epoch) if fiber is not None else object()

        def take_away() -> None:
            top._store.pop(key, None)
            top._owners.pop(key, None)

        return take_away

    def _late(self, id: str, service: type) -> None:
        """The plugin under *id* provides *service* after its ``mount``.
        ``Context.later`` uses this.  Nothing is kept: a plugin that
        declares a service and does not provide it leaves the plugins
        that need the service inactive."""

    async def _supply(self, service: type, it: object, by: str, id: str, factory: Callable[[Consumer], object] | None) -> Callable[[], None]:
        """Provide *service* after the ``mount`` of its plugin, and mount
        the plugins that were waiting for it.  ``Provision.provide`` uses this."""
        take = self.offer(service, it, by, id, factory=factory)
        if self._live:
            await self._changed()
        return take

    async def _withdraw(self, service: type, take: Callable[[], None], id: str | None = None) -> None:
        """Stop providing *service*.  The plugins that were mounted
        against it are unmounted first, and only then is the service
        taken away.  ``Provision.withdraw`` uses this."""
        top = self._top()
        fiber = self._fibers.get(id) if id is not None else None
        key = (service, self.realm(service)) if fiber is None else self._key(service, fiber.plugin, fiber.private)
        top._leaving.add(key)
        try:
            if self._live:
                await self._changed()
        finally:
            top._leaving.discard(key)
            take()
        if self._live:
            await self._changed()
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

    def _carried(self, service: type) -> dict[str, Any]:
        """The metadata that the contexts carry for *service* for a plugin
        of this group: of the top-level group first and of this group
        last, so that the nearest group wins.  In each group, the entry
        of the plugin that mounted the group comes before what plugins
        attached with ``Context.intercept``."""
        merged: dict[str, Any] = {} if self.above is None else self.above._carried(service)
        if self.owner is not None:
            merged = laid_over(merged, self.owner.intercept.get(service, {}))
        for settings in self._settings.get(service, []):
            merged = laid_over(merged, settings)
        return merged

    def _settings_for(self, service: type, plugin: Plugin[Any]) -> dict[str, Any]:
        """The metadata for the use of *service* by *plugin*, a plugin of
        this group, as it is now: what the plugin declares, then what the
        contexts carry, then what the plugin's own entry carries.  A later
        one wins."""
        merged = laid_over(plugin.declares.get(service, {}), self._carried(service))
        return laid_over(merged, plugin.intercept.get(service, {}))

    async def _hand(self, service: type, ctx: Context) -> object:
        """The object that the plugin of *ctx* gets for *service*.

        It is the shared object, or what the provider's factory makes for
        this plugin.  Each listener of ``Providing`` is around that, and
        the result must be an instance of *service*."""
        top = self._top()
        fiber = self._fibers.get(ctx.id)
        key = (service, self.realm(service)) if fiber is None else self._key(service, fiber.plugin, fiber.private)
        if key not in top._store or key in top._leaving:
            raise NotProvided(f"no mounted plugin provides {service.__name__}")
        held = top._store[key]

        async def made(providing: Providing) -> object:
            if not isinstance(held, _Factory):
                return held
            plugin = ctx._plugin
            value = held.make(Consumer(ctx.name, lambda: self._settings_for(service, plugin), ctx.defer))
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
        if task is asyncio.current_task() or task in self._top()._asking:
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

    async def run(self, *, strict: bool = False) -> None:
        """Start, run until something ends the run, and stop.  With
        *strict*, a plugin that is not active after the start ends the
        run with ``NotActive``, which lists each such plugin and why.
        Three things end a run:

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
            await self.start(strict=strict)
            try:
                self._watched = set(self.tasks())
                if len(self._watched) == 0:
                    raise NothingToRun("no plugin has a task: there is nothing to run")
                await self._stop_request.wait()
            finally:
                await self.stop()
        finally:
            self._stop_request = None
            self._watched = set()
        if self._stop_error is not None:
            raise self._stop_error

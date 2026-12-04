"""The kernel: it mounts plugins in the order of what they need, and
unmounts them in the reverse.

    async with Kernel({"store": Store(...), "app": WebApp()}) as kernel:
        app = kernel.get(App)

    await Kernel(plugins).run()        # until a task of a plugin ends

It mounts when it starts and unmounts when it stops.  No plugin is
replaced while it runs.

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
from collections.abc import Callable, Coroutine, Mapping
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
        self._services: dict[type, object] = {}
        self._mounted: list[Context] = []
        self._ready: list[Callable[[], object]] = []
        self._waiting: list[tuple[Context, Callable[[], Coroutine[Any, Any, None]], Callable[[], object] | None]] = []
        self._tasks: list[tuple[str, asyncio.Task[None], Callable[[], object] | None]] = []
        self._below: list[Group] = []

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
        providers: dict[type, str] = {}
        for id, plugin in self.plugins.items():
            for service in plugin.provides:
                if service in providers:
                    raise Clash(f"'{self.path(providers[service])}' and '{self.path(id)}' both provide {service.__name__}")
                providers[service] = id
        after: dict[str, set[str]] = {}
        for id, plugin in self.plugins.items():
            needs = plugin.needed(self.root)
            for service in needs:
                if service not in providers and not (self.above is not None and self.above.provides(service)):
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

    def provides(self, service: type) -> bool:
        """Whether a plugin of this group or of a group above says that it
        provides *service*."""
        return any(service in plugin.provides for plugin in self.plugins.values()) or (self.above is not None and self.above.provides(service))

    # -- starting and stopping ---------------------------------------------------------

    async def start(self) -> None:
        """Mount each plugin, tell each that every plugin is mounted, and
        then start the tasks that they spawned; with them, the plugins of
        each group that one of them mounts."""
        try:
            await self._mount()
            await self._tell()
        except BaseException:
            await self.stop()
            raise
        self._begin()

    async def _mount(self) -> None:
        for id in self.order():
            plugin = self.plugins[id]
            ctx = Context(self, id, plugin)
            self._mounted.append(ctx)
            await plugin.mount(ctx)
            for service in plugin.provides:
                if service not in self._services:
                    raise NotProvided(f"'{ctx.name}' says that it provides {service.__name__}, and did not")

    async def _tell(self) -> None:
        while len(self._ready) > 0:
            done = self._ready.pop(0)()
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
        self._ready.clear()
        await self._end_tasks()
        while len(self._mounted) > 0:
            await self._mounted.pop().close()
        self.started = False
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

    def tasks(self) -> list[asyncio.Task[None]]:
        """The tasks of this group and of each group below that run."""
        return [task for _, task, _ in self._tasks] + [task for below in self._below for task in below.tasks()]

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

    def offer(self, service: type, it: object, by: str = "") -> Callable[[], None]:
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

        def take_away() -> None:
            self._services.pop(service, None)

        return take_away

    def task(self, ctx: Context, run: Callable[[], Coroutine[Any, Any, None]], stop: Callable[[], object] | None) -> None:
        """Keep a task to start when every plugin is mounted and told so.
        ``Context.spawn`` uses this."""
        self._waiting.append((ctx, run, stop))

    def when_ready(self, call: Callable[[], object]) -> None:
        """Keep *call* for when every plugin is mounted: of this group,
        and while a group above still starts, of that one too, so that
        the calls of all are made in the order of mounting.
        ``Context.ready`` uses this."""
        self._starting()._ready.append(call)

    def _starting(self) -> Group:
        """The topmost group that this one starts with: itself, under a
        group that runs already or under none."""
        return self if self.above is None or self.above.started else self.above._starting()

    async def _end(self, id: str, task: asyncio.Task[None], stop: Callable[[], object] | None) -> None:
        """End one task: ask it when it has a *stop*, and cancel it when
        it has none or does not end in time."""
        if stop is None:
            task.cancel()
        else:
            await self._asked(id, task, stop)
        await asyncio.wait({task}, timeout=self.grace)
        if not task.done():
            logger.error("the task of '%s' did not end when it was cancelled: it is left, and the rest is unmounted", id)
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
        """Start, wait until a task of a plugin ends, and stop.  An error
        of that task is raised after everything is unmounted.  The tasks
        are the ones that there are when it has started, of each group."""
        async with self:
            tasks = self.tasks()
            if len(tasks) == 0:
                raise NothingToRun("no plugin has a task: there is nothing to run")
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()

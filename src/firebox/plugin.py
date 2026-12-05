"""A plugin, and the context that it is handed.

    class WebServer(Plugin[WebServerConfig]):
        needs = (App,)

        async def mount(self, ctx: Context) -> None:
            app = ctx.get(App)
            ctx.spawn(lambda: self.serve(app), stop=self.stop)

A plugin says which services it needs and which it provides, has settings
of a type of its own, and has one step: ``mount``.  Whatever it does there
goes through the context, which remembers it, so that it is all undone
when the plugin is unmounted.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager, AbstractContextManager, AsyncExitStack
from pathlib import Path
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar, cast, get_args, get_origin, overload

from pydantic import BaseModel, ConfigDict

from firebox.events import Around, Asked, Events, Next, Off, Told, kind_of

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from firebox.kernel import Group


class NotDeclared(LookupError):
    """A plugin asked for a service that it does not say it needs, or
    provided one that it does not say it provides."""


class WrongService(TypeError):
    """A plugin provided a value that is not an instance of the service's type."""


class Consumer:
    """The plugin that a factory makes a service for.

    ``name`` is the plugin's name with the names of its groups.

    ``settings`` is the metadata for this plugin's use of the service, as
    it is at the moment of the read.  It is merged from three sources,
    and a later one wins over an earlier one: what the plugin's class
    declares (``Plugin.declares``); what ``Context.intercept`` and the
    entries of the groups attached, from the top-level group down; and
    what the plugin's own entry carries (``Plugin.intercept``).  A provider
    that reads it each time it is called sees a change without the
    consumer being mounted again.

    ``defer`` registers a function that the kernel calls when the
    consuming plugin is unmounted, after the plugin's own undos, so that
    the factory can release what it made for this plugin."""

    def __init__(self, name: str, settings: Callable[[], Mapping[str, Any]] | Mapping[str, Any], defer: Callable[[Callable[[], object]], None]) -> None:
        self.name = name
        self._settings = settings
        self.defer = defer

    @property
    def settings(self) -> Mapping[str, Any]:
        return self._settings() if callable(self._settings) else self._settings


@dataclass(frozen=True)
class Applied:
    """What ``Group.apply`` did.  A plugin is named by its id, and a
    plugin inside a group by its id with the group's before it:
    ``acme/store``."""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()
    """Plugins of another class, or with other settings that they did not take in place."""
    updated: tuple[str, ...] = ()
    """Plugins that took other settings in place (``Plugin.reconfigure``)."""
    intercepted: tuple[str, ...] = ()
    """Plugins whose entry carries other metadata: nothing was unmounted for them."""

    def under(self, id: str) -> Applied:
        """The same, as what happened inside the group of the plugin *id*."""
        return Applied(*(tuple(f"{id}/{inner}" for inner in field) for field in (self.added, self.removed, self.replaced, self.updated, self.intercepted)))

    def __add__(self, other: Applied) -> Applied:
        return Applied(self.added + other.added, self.removed + other.removed, self.replaced + other.replaced, self.updated + other.updated, self.intercepted + other.intercepted)


@dataclass(frozen=True)
class Providing(Around[Any]):
    """The kernel is handing a service to a plugin that it mounts.

    The kernel fires this event once for each service that the plugin
    needs.  A listener receives the event and ``next``.  ``await next()``
    returns the object that the plugin would get, and what the listener
    returns is what the plugin gets: the same object, or a wrapper
    around it.  The result must be an instance of ``service``.

    A listener reaches the plugins that are mounted after it is
    registered.  A plugin that is already mounted keeps the object it
    has, until it is replaced."""

    service: type
    consumer: str
    """The name of the plugin that receives the service."""


NOTHING: Any = object()
"""Stands for an argument that was not given."""


class Provision[T]:
    """A service that a plugin provides, as the plugin holds it.

    ``Context.provide`` and ``Context.later`` return one.  With it a
    plugin withdraws its service while it stays mounted, and provides
    it again:

        await provision.withdraw()        # the plugins that need it are unmounted first
        await provision.provide(store)    # and mounted again
    """

    def __init__(self, ctx: Context, service: type[T], take: Callable[[], None] | None) -> None:
        self._ctx = ctx
        self._service = service
        self._take = take

    @property
    def provided(self) -> bool:
        """Whether the service is provided now."""
        return self._take is not None

    async def provide(self, it: Any = NOTHING, *, factory: Callable[[Consumer], Any] | None = None) -> None:
        """Provide the service now, as an object or through a factory.
        The kernel then mounts the plugins that were waiting for it."""
        if (it is NOTHING) == (factory is None):
            raise TypeError(f"'{self._ctx.name}' must provide {self._service.__name__} as an object or as a factory, and not both")
        self._take = await self._ctx._group._supply(self._service, it, self._ctx.name, self._ctx.id, factory)

    async def withdraw(self) -> None:
        """Stop providing the service.  The kernel first unmounts the
        plugins that need it, which become pending, so that they can
        still use the service while they are unmounted.  Withdrawing a
        service that is not provided does nothing."""
        take, self._take = self._take, None
        if take is not None:
            await self._ctx._group._withdraw(self._service, take, self._ctx.id)

    def _drop(self) -> None:
        take, self._take = self._take, None
        if take is not None:
            take()


class PluginConfig(BaseModel):
    """The settings of a plugin.  A plugin with settings has a subclass; a
    member that is not known is refused."""

    model_config = ConfigDict(extra="forbid")


class Plugin[C: PluginConfig = PluginConfig]:
    """A unit that a kernel mounts.

    ``needs`` are the services that it must be given, and ``provides`` the
    ones that it gives, each named by its type.  The kernel reads both
    before anything is mounted, to find the order.  The type of its
    settings is the one that the class is written with:
    ``class WebServer(Plugin[WebServerConfig])``.  A base of several
    plugins is written with a type parameter for it first, whose default
    is the settings of the base, and a plugin with its own:
    ``class AgentRole(RoleFiller[AgentConfig])``.
    """

    needs: ClassVar[tuple[type, ...]] = ()
    provides: ClassVar[tuple[type, ...]] = ()
    declares: ClassVar[Mapping[type, Mapping[str, Any]]] = {}
    """Declared metadata: how this plugin means to use a service that it
    needs.  A provider that is a factory reads it in ``consumer.settings``.
    What a context carries for the service wins over it."""
    intercept: Mapping[type, Mapping[str, Any]] = {}
    """Carried metadata of this plugin's entry: how the deployment wants
    this plugin to use a service.  For a plugin that mounts a group it
    holds for the plugins of the group.  It is set from the entry's
    ``intercept``, or by whoever makes the plugin, and it can change
    while the plugin is mounted."""
    isolate: Mapping[type, bool | str] | bool = {}
    """The realms of this plugin's entry.  A service that is named with
    ``True`` has a realm of the entry's own: nobody outside the entry
    reads it or provides it there.  A service that is named with a
    string is in the realm of that name, which every entry of the kernel
    that names it shares.  A service that is not named is in the realm
    that the entry inherits, which by default the whole kernel shares.
    For a plugin that mounts a group, the realms hold for the group; and
    ``True`` in place of a mapping gives every service that a plugin of
    the group provides a realm of the group's own."""
    Config: ClassVar[type[PluginConfig]] = PluginConfig
    """The type of the settings, read from the class as it is written."""

    def __init_subclass__(cls, **more: Any) -> None:
        super().__init_subclass__(**more)
        for base in getattr(cls, "__orig_bases__", ()):
            origin, given = get_origin(base), get_args(base)
            # ``Plugin[Settings]``, or a base of plugins that is written with the settings of each: ``RoleFiller[Settings]``.
            if not (isinstance(origin, type) and issubclass(origin, Plugin) and len(given) > 0):
                continue
            settings = given[0]
            if isinstance(settings, TypeVar):
                # The base itself, ``RoleFiller[C: RoleConfig = RoleConfig](Plugin[C])``: the default of its parameter.
                settings = settings.__default__
            if isinstance(settings, type):
                cls.Config = settings

    def __init__(self, config: C | None = None) -> None:
        self.config: C = config if config is not None else cast(C, self.Config())

    def needed(self, root: Path) -> tuple[type, ...]:
        """The services that this plugin must be given, when it is mounted
        with *root* as the directory of its paths.  It is ``needs``, but
        for a plugin whose needs follow from its settings: one that mounts
        a group needs what the plugins of its group need from above."""
        return self.needs

    async def reconfigure(self, config: C) -> bool | Applied:
        """Take new settings while the plugin stays mounted, and return
        ``True`` when the plugin has taken them.  The kernel calls this
        when ``Group.apply`` finds the plugin with other settings, and
        then sets ``self.config`` to *config*.  The default returns
        ``False``: the kernel replaces the plugin with one that is built
        from the new settings.

        A plugin that mounts a group returns what it changed inside the
        group, as an ``Applied``, which the kernel reports with its own."""
        return False

    def declared_group(self, root: Path) -> tuple[Mapping[str, Plugin[Any]], Path] | None:
        """The plugins of the group that this plugin mounts, and the
        group's root, when both are known before the plugin is mounted
        with *root*.  The kernel checks such a group before it mounts
        anything, and ``plan`` prints it.  ``None`` for a plugin that
        mounts no group, or that builds its group in ``mount``."""
        return None

    async def mount(self, ctx: Context) -> None:
        """Take what is needed from *ctx*, and register what this plugin
        adds through it."""
        raise NotImplementedError(f"{type(self).__name__} has no mount")


class Context:
    """What a plugin is handed when it is mounted.

    Everything that a plugin adds goes through here, and is taken away in
    the reverse order when the plugin is unmounted: a service that it
    provided, whatever it entered, each undo that it deferred, each event
    that it listened to, each group that it mounted.  A task that
    it spawned has ended by then: the tasks of every plugin end before any
    plugin is unmounted.
    """

    def __init__(self, group: Group, id: str, plugin: Plugin[Any], committed: Mapping[type, object] | None = None) -> None:
        self._group = group
        self._plugin = plugin
        self._committed: Mapping[type, object] = committed if committed is not None else {}
        """The services that the plugin was mounted against.  ``get``
        returns these for as long as the plugin is mounted, its unmounting
        included, even when another plugin has come to provide a service
        since."""
        self._stack = AsyncExitStack()
        self.id = id
        """The id of the entry that mounted this plugin."""
        self.name = group.path(id)
        """The id with the names of the groups that the plugin is in:
        ``acme/store``.  At the top it is the id."""
        self.root: Path = group.root
        """The directory that a path in the settings is taken from."""
        self.grace: float = group.grace
        """How long a task of this plugin has to end when it is asked to.
        A plugin hands it on to what it runs, so that both give up
        together."""

    def get[T](self, service: type[T]) -> T:
        """The service, which this plugin says it needs: the one of its
        own group, or else of the nearest group above."""
        if service not in self._plugin.needed(self.root):
            raise NotDeclared(f"'{self.name}' asks for {service.__name__} and does not say that it needs it")
        if service in self._committed:
            return cast(T, self._committed[service])
        return self._group.get(service)

    @overload
    def provide[T](self, service: type[T], it: T) -> Provision[T]: ...

    @overload
    def provide[T](self, service: type[T], *, factory: Callable[[Consumer], T | Awaitable[T]]) -> Provision[T]: ...

    def provide(self, service: type, it: Any = NOTHING, *, factory: Callable[[Consumer], Any] | None = None) -> Provision[Any]:
        """Provide the service until this plugin is unmounted, in one of two ways.

        ``provide(Service, it)`` gives one object, *it*, to every plugin
        that needs the service.

        ``provide(Service, factory=make)`` gives each plugin that needs
        the service an object of its own.  The kernel calls
        ``make(consumer)`` when it mounts that plugin; *make* may be a
        coroutine function.  ``consumer`` says who the plugin is, which
        settings its scope attached to the service, and how to register
        cleanup for it (``Consumer``).

        Either way, the object must be an instance of *service*, which
        may be a class or a runtime-checkable protocol (``WrongService``).

        The result is the ``Provision``, with which the plugin can
        withdraw the service later and provide it again."""
        if service not in self._plugin.provides:
            raise NotDeclared(f"'{self.name}' provides {service.__name__} and does not say that it provides it")
        if (it is NOTHING) == (factory is None):
            raise TypeError(f"'{self.name}' must provide {service.__name__} as an object or as a factory, and not both")
        provision: Provision[Any] = Provision(self, service, self._group.offer(service, it, self.name, self.id, factory=factory))
        self._stack.callback(provision._drop)
        return provision

    def later[T](self, service: type[T]) -> Provision[T]:
        """Say in ``mount`` that this plugin provides *service* after its
        ``mount``, and get the ``Provision`` to provide it with.  The
        plugins that need the service are pending until then.  Without
        this call, a plugin that declares a service and does not provide
        it in ``mount`` raises ``NotProvided``."""
        if service not in self._plugin.provides:
            raise NotDeclared(f"'{self.name}' provides {service.__name__} and does not say that it provides it")
        self._group._late(self.id, service)
        provision: Provision[T] = Provision(self, service, None)
        self._stack.callback(provision._drop)
        return provision

    def intercept(self, service: type, settings: Mapping[str, Any]) -> None:
        """Attach *settings* to the use of *service* by the plugins of
        this plugin's group and of the groups below it, until this plugin
        is unmounted.  A factory reads them in ``consumer.settings``.

        ``consumer.settings`` is computed at each read, so the settings
        reach a plugin that is mounted already, when its provider reads
        them again."""
        self._stack.callback(self._group.intercept(service, settings))

    async def revise(self, config: PluginConfig) -> None:
        """Give this plugin new settings, from the plugin itself.  The
        kernel applies them as ``Group.apply`` would: ``reconfigure``,
        or else a plugin of the same class that is made from *config*
        takes this one's place.  It then fires ``PluginRevised``, which
        ``python -m firebox run`` writes to the deployment."""
        await self._group.revise(self.id, config)

    async def disable(self) -> None:
        """Take this plugin out of its group, from the plugin itself.
        The kernel fires ``PluginRevised`` with no settings, which
        ``python -m firebox run`` writes to the deployment as
        ``disabled: true``."""
        await self._group.disable(self.id)

    async def enter[T](self, managed: AbstractAsyncContextManager[T] | AbstractContextManager[T]) -> T:
        """Enter *managed*, and leave it when this plugin is unmounted."""
        if isinstance(managed, AbstractAsyncContextManager):
            return await self._stack.enter_async_context(managed)
        return self._stack.enter_context(managed)

    @property
    def home(self) -> Group:
        """The group that this plugin is in.  A plugin that manages the
        plugins beside it adds, removes and replaces them here while the
        group runs (``Group.add``, ``Group.remove``, ``Group.replace``)."""
        return self._group

    @property
    def events(self) -> Events:
        """The events of this plugin's group: a plugin fires its own
        here.  They are heard in the group, above it and below it."""
        return self._group.events

    @overload
    def on[E: Told | Asked[Any]](self, kind: type[E], listener: Callable[[E], object], *, prepend: bool = False) -> Off: ...

    @overload
    def on[E: Around[Any]](self, kind: type[E], listener: Callable[[E, Next[E]], object], *, prepend: bool = False) -> Off: ...

    def on(self, kind: type, listener: Callable[..., Any], *, prepend: bool = False) -> Off:
        """Have *listener* called for each event of the class *kind*,
        until this plugin is unmounted: after the listeners that are
        there, or with *prepend* before them.  It takes the event, and
        ``next`` as well for an event that it is around (``Events.on``).
        What comes back takes it away sooner.

        It is said in the log of the program, so that whoever starts a
        deployment sees which plugin listens to what, and which is around
        a thing that another part does."""
        events: Any = self._group.events
        off: Off = events.on(kind, listener, prepend=prepend)
        does = {Told: "listens to", Asked: "answers", Around: "is around"}[kind_of(kind)]
        logger.info("'%s' %s %s%s", self.name, does, kind.__name__, ", before the others" if prepend else "")
        self._stack.callback(off)
        return off

    def defer(self, undo: Callable[[], object]) -> None:
        """Call *undo* when this plugin is unmounted.  It may be a
        coroutine function."""

        async def run() -> None:
            done = undo()
            if inspect.isawaitable(done):
                await done

        self._stack.push_async_callback(run)

    def ready(self, call: Callable[[], object]) -> None:
        """Call *call* when every plugin is mounted, before any task
        starts.  It may be a coroutine function.  A plugin does here what
        needs what the others registered: what was offered to it is all
        there, whatever the order of the plugins.  What it does through
        this context then is undone at unmount like the rest, and a call
        that fails is as a mount that fails: nothing starts."""
        self._group.when_ready(call, self)

    def spawn(self, run: Callable[[], Coroutine[Any, Any, None]], *, stop: Callable[[], object] | None = None) -> None:
        """Run the coroutine of *run* as a task, once every plugin is
        mounted and told so.  When the kernel stops, *stop* is called and
        the task has ``grace`` seconds to end before it is cancelled; with
        no *stop*, the task is cancelled at once.  That is before any
        plugin is unmounted, so the task ends on what it started on."""
        self._group.task(self, run, stop)

    async def group(
        self,
        plugins: Mapping[str, Plugin[Any]],
        *,
        name: str | None = None,
        root: str | Path | None = None,
        isolate: Mapping[type, bool | str] | bool | None = None,
    ) -> Group:
        """Mount *plugins* as a group under this plugin, now.  It is
        stopped when this plugin is unmounted, or sooner by its ``stop``.

        A plugin of the group is given a service of the group, or else of
        the nearest group above: so what the group provides is its own,
        and two groups side by side can each have theirs.  *name* is the
        group's, under which its plugins are said in the log; with none,
        the id of this plugin.  *root* is what a path in the settings of
        its plugins is taken from; with none, this plugin's.

        While the kernel starts, the plugins of the group are told and
        their tasks begin with everybody's.  Under a group that runs
        already, they are told and begin at once."""
        return await self._group.below(self, plugins, name if name is not None else self.id, self.root if root is None else Path(root), isolate)

    async def close(self) -> None:
        """Undo what the plugin did through this context, last first."""
        await self._stack.aclose()

    def at_close(self, undo: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Await *undo* when this plugin is unmounted.  The kernel uses
        this for a group that the plugin mounted."""
        self._stack.push_async_callback(undo)

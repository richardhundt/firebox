"""How a service reaches the plugin that needs it (``docs/kernel.md``, KERNEL-29 to KERNEL-32)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

import pytest

from firebox import Consumer, Context, Group, Kernel, Next, NotProvided, Plugin, Providing, State, WrongService

TRACE: list[str] = []
"""What happened, in order."""

SEEN: dict[str, dict[str, Any]] = {}
"""The settings that a factory was given, by the name of the plugin that it made a reader for."""


@runtime_checkable
class Reader(Protocol):
    """A service that is an interface: anything with ``read`` is one."""

    def read(self, key: str) -> str: ...


class Unchecked(Protocol):
    """A protocol that ``isinstance`` cannot check."""

    def read(self, key: str) -> str: ...


class Memory:
    """A reader.  It does not inherit from ``Reader``."""

    def __init__(self, label: str = "memory") -> None:
        self.label = label

    def read(self, key: str) -> str:
        return f"{self.label}:{key}"


class Tapped:
    """A reader around another reader, which notes each key that is read."""

    def __init__(self, inner: Reader, seen: list[str]) -> None:
        self.inner = inner
        self.seen = seen

    def read(self, key: str) -> str:
        self.seen.append(key)
        return self.inner.read(key)


class HasReader(Plugin):
    """Provides one reader for every plugin."""

    provides = (Reader,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Reader, Memory())


class PerPlugin(Plugin):
    """Provides a reader of its own to each plugin that needs one, named after that plugin."""

    provides = (Reader,)

    async def mount(self, ctx: Context) -> None:
        def make(consumer: Consumer) -> Reader:
            TRACE.append(f"made for {consumer.name}")
            SEEN[consumer.name] = dict(consumer.settings)
            consumer.defer(lambda: TRACE.append(f"released for {consumer.name}"))
            return Memory(consumer.name)

        ctx.provide(Reader, factory=make)


class Reads(Plugin):
    """Needs a reader, and keeps the one that it is handed."""

    needs = (Reader,)

    def __init__(self) -> None:
        super().__init__()
        self.reader: Reader | None = None

    async def mount(self, ctx: Context) -> None:
        self.reader = ctx.get(Reader)
        # A plugin is handed one object, however often it asks.
        assert ctx.get(Reader) is self.reader
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))

    def read(self, key: str) -> str:
        assert self.reader is not None
        return self.reader.read(key)


class Idle(Plugin):
    """Has a task that runs until it is stopped, so that a kernel has something to run."""

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            await ended.wait()

        ctx.spawn(run, stop=ended.set)


class Scoped(Plugin):
    """Attaches settings to the use of a reader, for its group and the groups below."""

    def __init__(self, settings: Mapping[str, Any]) -> None:
        super().__init__()
        self.settings = settings

    async def mount(self, ctx: Context) -> None:
        ctx.intercept(Reader, self.settings)


class Owner(Plugin):
    """Mounts one group, and declares what that group needs from above."""

    def __init__(self, name: str, inner: Mapping[str, Plugin[Any]], needs: tuple[type, ...] = ()) -> None:
        super().__init__()
        self.label = name
        self.inner = inner
        self.wanted = needs
        self.group: Group | None = None

    def needed(self, root: Path) -> tuple[type, ...]:
        return self.wanted

    async def mount(self, ctx: Context) -> None:
        self.group = await ctx.group(self.inner, name=self.label)


class Tap(Plugin):
    """Puts a ``Tapped`` around each reader that the kernel hands out while this plugin is mounted."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    async def mount(self, ctx: Context) -> None:
        async def tapped(providing: Providing, next: Next[Providing]) -> object:
            inner = await next()
            if providing.service is not Reader:
                return inner
            TRACE.append(f"tapped for {providing.consumer}")
            return Tapped(inner, self.seen)

        ctx.on(Providing, tapped)


async def test_kernel_29_a_provided_object_must_be_an_instance_of_the_service() -> None:
    # A protocol is a service type like a class: the plugin gets whatever fits it.
    reads = Reads()
    async with Kernel({"reader": HasReader(), "reads": reads}) as kernel:
        assert isinstance(kernel.get(Reader), Memory) and reads.read("k") == "memory:k"

    class Wrong(Plugin):
        provides = (Reader,)

        async def mount(self, ctx: Context) -> None:
            ctx.provide(Reader, object())

    # The mount of the plugin raises ``WrongService``, so the plugin is failed with it.
    async with Kernel({"reader": Wrong()}) as kernel:
        error = kernel.states()["reader"].error
        assert isinstance(error, WrongService) and "'reader' gives an object of type object as Reader, which it is not" in str(error)

    # A protocol that ``isinstance`` cannot check is left to the type checker: the kernel accepts the object.
    class Loose(Plugin):
        provides = (Unchecked,)

        async def mount(self, ctx: Context) -> None:
            ctx.provide(Unchecked, object())

    async with Kernel({"loose": Loose()}) as kernel:
        assert kernel.get(Unchecked) is not None

    # An object, a factory, and never both or neither.
    class Neither(Plugin):
        provides = (Reader,)

        async def mount(self, ctx: Context) -> None:
            cast(Any, ctx).provide(Reader)

    async with Kernel({"neither": Neither()}) as kernel:
        error = kernel.states()["neither"].error
        assert isinstance(error, TypeError) and "'neither' must provide Reader as an object or as a factory, and not both" in str(error)


async def test_kernel_30_a_factory_makes_a_service_for_each_plugin_that_needs_it() -> None:
    TRACE.clear()
    first, second = Reads(), Reads()
    kernel = Kernel({"reader": PerPlugin(), "a": first, "b": second, "idle": Idle()})
    async with kernel:
        # Each plugin has a reader of its own, made when the plugin was mounted, and the factory knew whom it made it for.
        assert first.reader is not second.reader and first.read("k") == "a:k" and second.read("k") == "b:k"
        assert TRACE == ["made for a", "made for b"]
        # No object is shared, so there is none to get without being a plugin.
        with pytest.raises(NotProvided, match="Reader is made for each plugin that needs it"):
            kernel.get(Reader)

        # What the factory registered for a plugin runs when that plugin is unmounted, after the plugin's own undos.
        TRACE.clear()
        await kernel.remove("a")
        assert TRACE == ["a unmounted", "released for a"]

        # When the provider is replaced, the kernel mounts the plugin again and the new factory makes its reader.
        TRACE.clear()
        await kernel.replace("reader", PerPlugin())
        assert TRACE == ["b unmounted", "released for b", "made for b"]

        # A factory can be a coroutine function.
        class Slowly(Plugin):
            provides = (Reader,)

            async def mount(self, ctx: Context) -> None:
                async def make(consumer: Consumer) -> Reader:
                    await asyncio.sleep(0)
                    return Memory(f"slow {consumer.name}")

                ctx.provide(Reader, factory=make)

        await kernel.replace("reader", Slowly())
        assert second.read("k") == "slow b:k"

        # What a factory makes is checked when it is handed over.  After the start, the plugin that would get it is failed.
        class MakesWrong(Plugin):
            provides = (Reader,)

            async def mount(self, ctx: Context) -> None:
                ctx.provide(Reader, factory=lambda consumer: cast(Reader, object()))

        await kernel.replace("reader", MakesWrong())
        status = kernel.states()["b"]
        assert status.state is State.failed and isinstance(status.error, WrongService)
        assert "for 'b' gives an object of type object as Reader, which it is not" in str(status.error)


async def test_kernel_31_settings_are_attached_to_a_service_for_a_group_and_the_groups_below() -> None:
    SEEN.clear()
    inner = Reads()
    owner = Owner("acme", {"scope": Scoped({"level": "debug", "tags": {"b": 2}}), "reads": inner}, needs=(Reader,))
    kernel = Kernel({"reader": PerPlugin(), "top": Scoped({"level": "info", "tags": {"a": 1}}), "tenants": owner, "reads": Reads(), "idle": Idle()})
    async with kernel:
        # The settings of the top-level group reach every plugin.  A group's own settings are merged over them, and win.
        top = {"level": "info", "tags": {"a": 1}}
        assert SEEN == {"tenants": top, "acme/reads": {"level": "debug", "tags": {"a": 1, "b": 2}}, "reads": top}
        # The owner declared the need for its group, so it is a consumer too, and the factory made a reader for it.

        # Settings go when the plugin that attached them is unmounted.  A plugin that is mounted already keeps its object
        # until it is replaced.
        await kernel.remove("top")
        assert SEEN["reads"] == {"level": "info", "tags": {"a": 1}}
        await kernel.replace("reads", Reads())
        assert SEEN["reads"] == {}
        assert owner.group is not None
        await owner.group.replace("reads", inner)
        assert SEEN["acme/reads"] == {"level": "debug", "tags": {"b": 2}}


async def test_kernel_32_a_listener_is_around_the_handing_over_of_a_service() -> None:
    TRACE.clear()
    tap, reads = Tap(), Reads()
    # The tap is listed first and needs nothing, so it is mounted before the plugin that reads.
    async with Kernel({"tap": tap, "reader": HasReader(), "reads": reads}):
        assert isinstance(reads.reader, Tapped) and reads.read("x") == "memory:x" and tap.seen == ["x"]
        assert TRACE == ["tapped for reads"]

    # While the kernel runs: a tap reaches a plugin when that plugin is mounted, so a running plugin is replaced to be tapped.
    TRACE.clear()
    tap, reads = Tap(), Reads()
    kernel = Kernel({"reader": HasReader(), "reads": reads, "idle": Idle()})
    async with kernel:
        await kernel.add("tap", tap)
        assert isinstance(reads.reader, Memory) and TRACE == []
        await kernel.replace("reads", reads)
        assert isinstance(reads.reader, Tapped) and reads.read("y") == "memory:y" and tap.seen == ["y"]
        # The tap is removed.  The plugin keeps the tapped reader until it is replaced again.
        await kernel.remove("tap")
        assert isinstance(reads.reader, Tapped)
        await kernel.replace("reads", reads)
        assert isinstance(reads.reader, Memory)

        # What a listener returns must still be an instance of the service.
        class Breaks(Plugin):
            async def mount(self, ctx: Context) -> None:
                ctx.on(Providing, lambda providing, next: object())

        await kernel.add("breaks", Breaks())
        status = await kernel.add("late", Reads())
        assert status.state is State.failed and isinstance(status.error, WrongService)

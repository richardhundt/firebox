"""Plugins that the tests of the kernel mount.  Each writes what happens
to it in a list, so that a test reads the order."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

from firebox import Context, Plugin, PluginConfig


class Store:
    """A service: something that is opened and closed."""

    def __init__(self, path: str) -> None:
        self.path = path


class Desk:
    """A service that needs a store."""

    def __init__(self, store: Store) -> None:
        self.store = store


class Bell:
    """A service that nobody here provides."""


class Recorded(Plugin):
    """A plugin that writes what happens to it in ``events``."""

    def __init__(self, events: list[str], config: PluginConfig | None = None) -> None:
        super().__init__(config)
        self.events = events


class StoreConfig(PluginConfig):
    path: str = "store.db"
    cache: dict[str, int] = {}
    tags: list[str] = []


EVENTS: list[str] = []
"""What happens to a plugin that a deployment file made: such a plugin is
made with its settings alone, so it writes here."""


class StorePlugin(Plugin[StoreConfig]):
    provides = (Store,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Store, Store(str(ctx.root / self.config.path)))
        EVENTS.append(f"{ctx.id} mounted")
        ctx.defer(lambda: EVENTS.append(f"{ctx.id} unmounted"))


class SaysConfig(PluginConfig):
    word: str = ""
    file: str = ""


class SaysPlugin(Plugin[SaysConfig]):
    """Writes a line into the file of its settings when it is mounted and
    when it is unmounted, and has a task that runs until it is stopped."""

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        def write(line: str) -> None:
            with open(self.config.file, "a", encoding="utf-8") as file:
                file.write(line + "\n")

        async def run() -> None:
            await ended.wait()

        write(f"{ctx.id} says {self.config.word}")
        ctx.spawn(run, stop=ended.set)
        ctx.defer(lambda: write(f"{ctx.id} unmounted"))


class RevisesPlugin(Plugin[SaysConfig]):
    """Writes a line into the file of its settings when it is mounted.  With the word ``one`` it
    then gives itself the word ``two``; with the word ``bye`` it takes itself out."""

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            if self.config.word == "one":
                await ctx.revise(SaysConfig(word="two", file=self.config.file))
            elif self.config.word == "bye":
                await ctx.disable()
            else:
                await ended.wait()

        with open(self.config.file, "a", encoding="utf-8") as file:
            file.write(f"{ctx.id} says {self.config.word}\n")
        ctx.spawn(run, stop=ended.set)


class StubbornPlugin(Plugin):
    """Its task ignores every cancellation, so it never ends."""

    async def mount(self, ctx: Context) -> None:
        async def run() -> None:
            while True:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    pass

        ctx.spawn(run)
        ctx.defer(lambda: print(f"{ctx.id} unmounted", flush=True))


class BriefPlugin(Plugin):
    """Its task does its work at once, and then ends the run."""

    async def mount(self, ctx: Context) -> None:
        async def run() -> None:
            await asyncio.sleep(0)
            ctx.home.finish()

        ctx.spawn(run)
        ctx.defer(lambda: print(f"{ctx.id} unmounted", flush=True))


class FailingPlugin(Plugin):
    """Its task raises at once, which makes a strict ``run`` stop the kernel and report the error."""

    async def mount(self, ctx: Context) -> None:
        async def run() -> None:
            raise ValueError("broken")

        ctx.spawn(run)


class DeskPlugin(Plugin):
    needs = (Store,)
    provides = (Desk,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Desk, Desk(ctx.get(Store)))
        EVENTS.append(f"{ctx.id} mounted")
        ctx.defer(lambda: EVENTS.append(f"{ctx.id} unmounted"))


class Provides(Recorded):
    """Provides a store, and undoes four things in the reverse order."""

    provides = (Store,)

    async def mount(self, ctx: Context) -> None:
        @contextmanager
        def opened() -> Iterator[Store]:
            self.events.append("store opened")
            yield Store("memory")
            self.events.append("store closed")

        @asynccontextmanager
        async def connected() -> AsyncIterator[str]:
            self.events.append("connected")
            yield "connection"
            self.events.append("disconnected")

        async def later() -> None:
            await asyncio.sleep(0)
            self.events.append("async undo")

        store = await ctx.enter(opened())
        assert await ctx.enter(connected()) == "connection"
        ctx.defer(lambda: self.events.append("plain undo"))
        ctx.defer(later)
        ctx.provide(Store, store)
        self.events.append(f"{ctx.id} mounted")


class Needs(Recorded):
    needs = (Store,)
    provides = (Desk,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Desk, Desk(ctx.get(Store)))
        self.events.append(f"{ctx.id} mounted with {ctx.get(Store).path}")
        ctx.defer(lambda: self.events.append(f"{ctx.id} unmounted"))


class NeedsDesk(Recorded):
    needs = (Desk,)

    async def mount(self, ctx: Context) -> None:
        self.events.append(f"{ctx.id} mounted")
        ctx.defer(lambda: self.events.append(f"{ctx.id} unmounted"))


class Fails(Recorded):
    needs = (Store,)

    async def mount(self, ctx: Context) -> None:
        ctx.defer(lambda: self.events.append(f"{ctx.id} undone"))
        raise RuntimeError("this plugin cannot mount")


class NotAPlugin:
    """A class that is no plugin."""


class Kind[C: StoreConfig = StoreConfig](Plugin[C]):
    """A base of several plugins, written with a parameter for the
    settings of each."""


class WideConfig(StoreConfig):
    width: int = 1


class Wide(Kind[WideConfig]):
    """A plugin of that base, with settings of its own."""


def a_function() -> str:
    return "called"

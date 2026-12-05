"""A small application on firebox: three plugins, one service, one event.

    cd examples/greeter
    python -m firebox plan firebox.yml
    python -m firebox run firebox.yml

``Names`` provides a service.  ``Greeter`` needs it, has a task, and fires
an event for each greeting.  ``Counter`` listens to the event, and says
what it counted when it is unmounted.
"""

from __future__ import annotations

from dataclasses import dataclass

from firebox import Context, Plugin, PluginConfig, Told


class NameList:
    """A service: the names that are greeted."""

    def __init__(self, names: list[str]) -> None:
        self.names = names


@dataclass(frozen=True)
class Greeted(Told):
    """Somebody was greeted.  An event is an object, and its class says how
    it is fired: this one tells."""

    name: str


class NamesConfig(PluginConfig):
    names: list[str] = ["world"]


class Names(Plugin[NamesConfig]):
    """Provides the names of its settings."""

    provides = (NameList,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(NameList, NameList(self.config.names))


class GreeterConfig(PluginConfig):
    greeting: str = "Hello"


class Greeter(Plugin[GreeterConfig]):
    """Greets each name once, as its task, tells of each, and then ends
    the run: this deployment has done its work."""

    needs = (NameList,)

    async def mount(self, ctx: Context) -> None:
        names = ctx.get(NameList)

        async def run() -> None:
            for name in names.names:
                print(f"{self.config.greeting}, {name}!")
                await ctx.events.parallel(Greeted(name))
            ctx.home.finish()

        ctx.spawn(run)


class Counter(Plugin):
    """Counts the greetings.  It needs no service: to listen is not to
    need."""

    async def mount(self, ctx: Context) -> None:
        heard: list[str] = []
        ctx.on(Greeted, lambda greeted: heard.append(greeted.name))
        ctx.defer(lambda: print(f"{len(heard)} greeted"))

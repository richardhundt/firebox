"""Metadata that is read at each use, and a plugin that revises its own entry (``docs/kernel.md``, KERNEL-44 and KERNEL-45)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from firebox import Applied, Consumer, Context, Group, Kernel, Plugin, PluginConfig, PluginRevised, State, Status

TRACE: list[str] = []
"""What happened, in order."""

ACTIVE = Status(State.active)


class Meter:
    """A service that is made for each consumer.  It reads the consumer's metadata each time it is asked."""

    def __init__(self, consumer: Consumer) -> None:
        self.consumer = consumer

    def limits(self) -> Mapping[str, Any]:
        return self.consumer.settings


class Meters(Plugin):
    provides = (Meter,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Meter, factory=Meter)


class Reads(Plugin):
    """Needs a meter, and declares how it means to use it."""

    needs = (Meter,)
    declares = {Meter: {"limit": 1, "unit": "s"}}

    def __init__(self) -> None:
        super().__init__()
        self.meter: Meter | None = None

    async def mount(self, ctx: Context) -> None:
        self.meter = ctx.get(Meter)
        TRACE.append(f"{ctx.name} mounted")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Constrains(Plugin):
    """Attaches metadata to the use of the meter in its group."""

    def __init__(self, settings: Mapping[str, Any]) -> None:
        super().__init__()
        self.settings = settings

    async def mount(self, ctx: Context) -> None:
        ctx.intercept(Meter, self.settings)


class Owner(Plugin):
    """Mounts one group."""

    def __init__(self, inner: Mapping[str, Plugin[Any]]) -> None:
        super().__init__()
        self.inner = inner
        self.group: Group | None = None

    async def mount(self, ctx: Context) -> None:
        self.group = await ctx.group(self.inner, name=ctx.id)


class Idle(Plugin):
    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            await ended.wait()

        ctx.spawn(run, stop=ended.set)


class Worded(PluginConfig):
    word: str = ""


class Says(Plugin[Worded]):
    """Is made from its settings, and does not take new ones in place."""

    def __init__(self, config: Worded | None = None) -> None:
        super().__init__(config)
        self.ctx: Context | None = None

    async def mount(self, ctx: Context) -> None:
        self.ctx = ctx
        TRACE.append(f"{ctx.name} says {self.config.word}")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Tunable(Says):
    """Takes new settings in place."""

    async def reconfigure(self, config: Worded) -> bool:
        TRACE.append(f"retuned to {config.word}")
        return True


async def test_kernel_44_the_metadata_of_a_service_is_read_at_each_use() -> None:
    TRACE.clear()
    reads = Reads()
    kernel = Kernel({"meters": Meters(), "reads": reads, "idle": Idle()})
    async with kernel:
        meter = reads.meter
        assert meter is not None
        # With nothing else, the metadata is what the consuming plugin declares.
        assert meter.limits() == {"limit": 1, "unit": "s"}

        # A plugin attaches metadata for its group after the consumer was mounted.  The consumer is not mounted again:
        # the provider reads the metadata when it is asked, and what a context carries wins over what the plugin declares.
        await kernel.add("constrains", Constrains({"limit": 5}))
        assert meter.limits() == {"limit": 5, "unit": "s"} and reads.meter is meter

        # What the consumer's own entry carries wins over what its group carries.
        reads.intercept = {Meter: {"limit": 9}}
        assert meter.limits() == {"limit": 9, "unit": "s"}
        # ``apply`` gives an entry other metadata in place: no plugin is unmounted, and the result says which entry.
        relaxed = Reads()
        relaxed.intercept = {Meter: {"limit": 7, "burst": True}}
        applied = await kernel.apply({"meters": Meters(), "reads": relaxed, "idle": Idle(), "constrains": kernel.plugins["constrains"]})
        assert applied == Applied(intercepted=("reads",)) and kernel.plugins["reads"] is reads
        assert meter.limits() == {"limit": 7, "unit": "s", "burst": True}

        # When the plugin that attached metadata is removed, its metadata is gone at the next read.
        reads.intercept = {}
        await kernel.remove("constrains")
        assert meter.limits() == {"limit": 1, "unit": "s"} and TRACE == ["reads mounted"]

    # What the entry of a plugin that mounts a group carries holds for the plugins of the group, and the group's own
    # plugins can add to it: the nearest wins.
    inner = Reads()
    owner = Owner({"reads": inner, "constrains": Constrains({"unit": "ms"})})
    owner.intercept = {Meter: {"limit": 3, "unit": "min"}}
    async with Kernel({"meters": Meters(), "tenant": owner, "idle": Idle()}):
        assert inner.meter is not None and inner.meter.limits() == {"limit": 3, "unit": "ms"}


async def test_kernel_45_a_plugin_revises_its_own_entry() -> None:
    TRACE.clear()
    heard: list[tuple[str, PluginConfig | None]] = []
    says, tunable = Says(Worded(word="one")), Tunable(Worded(word="one"))
    kernel = Kernel({"says": says, "tunable": tunable, "idle": Idle()})
    kernel.events.on(PluginRevised, lambda revised: heard.append((revised.name, revised.config)))
    async with kernel:
        TRACE.clear()
        assert says.ctx is not None and tunable.ctx is not None
        # A plugin that takes settings in place stays mounted, and has the new ones.
        await tunable.ctx.revise(Worded(word="two"))
        assert TRACE == ["retuned to two"] and kernel.plugins["tunable"] is tunable and tunable.config.word == "two"
        # A plugin that does not is replaced by one of its class that is made from the new settings.
        await says.ctx.revise(Worded(word="two"))
        replaced = kernel.plugins["says"]
        assert TRACE[1:] == ["says unmounted", "says says two"] and replaced is not says and isinstance(replaced, Says) and kernel.states()["says"] == ACTIVE
        # A plugin takes itself out.
        assert replaced.ctx is not None
        await replaced.ctx.disable()
        assert "says" not in kernel.states() and TRACE[-1] == "says unmounted"
    # Each revision is told, with the new settings, or with none for a plugin that took itself out.
    assert heard == [("tunable", Worded(word="two")), ("says", Worded(word="two")), ("says", None)]

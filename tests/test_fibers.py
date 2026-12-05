"""Each plugin runs its own transitions (``docs/kernel.md``, KERNEL-40 to KERNEL-43)."""

from __future__ import annotations

import asyncio
import time

from kernel_plugins import Store

from firebox import Context, Kernel, Plugin, PluginChanged, State, Status

TRACE: list[str] = []
"""What happened, in order."""

ACTIVE = Status(State.active)


class Idle(Plugin):
    """Has a task that runs until it is stopped."""

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            await ended.wait()

        ctx.spawn(run, stop=ended.set)


class Quick(Plugin):
    async def mount(self, ctx: Context) -> None:
        TRACE.append(f"{ctx.name} mounted")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Gated(Plugin):
    """Its ``mount`` waits for *opened*, and its unmounting for *closed*.  It provides a store."""

    provides = (Store,)

    def __init__(self, opened: asyncio.Event, closed: asyncio.Event) -> None:
        super().__init__()
        self.opened, self.closed = opened, closed

    async def mount(self, ctx: Context) -> None:
        await self.opened.wait()
        ctx.provide(Store, Store(ctx.name))
        ctx.defer(self.closed.wait)
        TRACE.append(f"{ctx.name} mounted")


class Uses(Plugin):
    needs = (Store,)

    async def mount(self, ctx: Context) -> None:
        TRACE.append(f"{ctx.name} mounted on {ctx.get(Store).path}")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Hears(Plugin):
    """Writes down each state that a plugin passes through."""

    async def mount(self, ctx: Context) -> None:
        ctx.on(PluginChanged, lambda changed: TRACE.append(f"{changed.name} is {changed.state}"))


class Sleeps(Plugin):
    """Its ``mount`` takes a tenth of a second."""

    async def mount(self, ctx: Context) -> None:
        await asyncio.sleep(0.1)
        TRACE.append(f"{ctx.name} mounted")


class AsksAnother(Plugin):
    """Its ``mount`` waits for another task, which adds a plugin to the same group."""

    async def mount(self, ctx: Context) -> None:
        done = asyncio.Event()

        async def add() -> None:
            await ctx.home.add("helper", Quick())
            done.set()

        task = asyncio.create_task(add())
        async with asyncio.timeout(5):
            await done.wait()
        await task
        TRACE.append(f"{ctx.name} mounted")


async def test_kernel_40_a_plugin_passes_through_five_states_and_each_is_seen_from_outside() -> None:
    TRACE.clear()
    opened, closed = asyncio.Event(), asyncio.Event()
    async with Kernel({"hears": Hears(), "idle": Idle()}) as kernel:
        TRACE.clear()
        adding = asyncio.create_task(kernel.add("store", Gated(opened, closed)))
        await asyncio.sleep(0.01)
        # Its mount runs: it is loading, and it provides nothing yet, so a plugin that needs its service is inactive and waits.
        assert kernel.states()["store"] == Status(State.loading)
        assert await kernel.add("uses", Uses()) == Status(State.inactive, (Store,))
        opened.set()
        assert await adding == ACTIVE and kernel.states()["uses"] == ACTIVE

        removing = asyncio.create_task(kernel.remove("store"))
        await asyncio.sleep(0.01)
        # It is unloading: it has stopped providing, the plugin that read its store is unmounted, and its own inverses run.
        assert kernel.states()["store"] == Status(State.unloading) and kernel.states()["uses"] == Status(State.inactive, (Store,))
        closed.set()
        await removing
        assert "store" not in kernel.states()
    assert TRACE == [
        "store is loading", "uses is inactive", "store mounted", "store is active", "uses is loading", "uses mounted on store", "uses is active",
        "store is unloading", "uses is unloading", "uses unmounted", "uses is inactive", "store is inactive",
    ]


async def test_kernel_41_a_change_does_not_wait_for_a_transition_that_was_under_way_before_it() -> None:
    TRACE.clear()
    opened, closed = asyncio.Event(), asyncio.Event()
    closed.set()
    async with Kernel({"idle": Idle()}) as kernel:
        adding = asyncio.create_task(kernel.add("slow", Gated(opened, closed)))
        await asyncio.sleep(0.01)
        # The slow plugin is still being mounted.  Another plugin is added, mounted and removed meanwhile, and each call returns.
        async with asyncio.timeout(2):
            assert await kernel.add("quick", Quick()) == ACTIVE
            assert await kernel.replace("quick", Quick()) == ACTIVE
            await kernel.remove("quick")
        assert TRACE == ["quick mounted", "quick unmounted", "quick mounted", "quick unmounted"] and kernel.states()["slow"] == Status(State.loading)
        # ``quiet`` waits for every transition, the slow one too.
        waiting = asyncio.create_task(kernel.quiet())
        await asyncio.sleep(0.01)
        assert not waiting.done()
        opened.set()
        await waiting
        assert await adding == ACTIVE


async def test_kernel_42_a_mount_can_wait_for_another_task_that_changes_the_plugins() -> None:
    TRACE.clear()
    async with Kernel({"idle": Idle()}) as kernel:
        assert await kernel.add("asks", AsksAnother()) == ACTIVE
        assert TRACE == ["helper mounted", "asks mounted"] and kernel.states()["helper"] == ACTIVE


async def test_kernel_43_a_start_mounts_plugins_that_do_not_depend_on_each_other_side_by_side() -> None:
    TRACE.clear()
    began = time.monotonic()
    opened, closed = asyncio.Event(), asyncio.Event()
    opened.set()
    closed.set()
    async with Kernel({"uses": Uses(), "a": Sleeps(), "b": Sleeps(), "c": Sleeps(), "store": Gated(opened, closed)}) as kernel:
        # Three mounts of a tenth of a second each take about a tenth together.
        assert time.monotonic() - began < 0.25
        assert all(status == ACTIVE for status in kernel.states().values())
        # The plugin that needs the store is mounted when the store is there, wherever it is listed.
        assert TRACE.index("store mounted") < TRACE.index("uses mounted on store")
        assert sorted(TRACE[-3:]) == ["a mounted", "b mounted", "c mounted"]

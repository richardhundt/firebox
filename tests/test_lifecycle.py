"""Plugins that come and go while the kernel runs (``docs/kernel.md``, KERNEL-22 to KERNEL-28)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from kernel_plugins import Bell, Desk, Store

from firebox import Clash, Context, Cycle, Group, Kernel, NoSuchPlugin, Plugin, Status, State, Taken, Unmet

TRACE: list[str] = []
"""What happened to the plugins below, in order, each by its name with its group's."""

ACTIVE = Status(State.active)
INACTIVE = Status(State.inactive)


class HasStore(Plugin):
    """Provides a store.  The store is named by *label*, or else as the plugin is."""

    provides = (Store,)

    def __init__(self, label: str | None = None) -> None:
        super().__init__()
        self.label = label

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Store, Store(self.label or ctx.name))
        TRACE.append(f"{ctx.name} mounted")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Uses(Plugin):
    """Needs a store, has a ``ready`` callback and a task, and reads the store again when it is unmounted."""

    needs = (Store,)

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            TRACE.append(f"{ctx.name} runs")
            await ended.wait()
            TRACE.append(f"{ctx.name} ends")

        TRACE.append(f"{ctx.name} mounted on {ctx.get(Store).path}")
        ctx.ready(lambda: TRACE.append(f"{ctx.name} ready"))
        ctx.spawn(run, stop=ended.set)
        # The plugin still reads the store that it was mounted against while it is unmounted.
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted from {ctx.get(Store).path}"))


class Idle(Plugin):
    """Has a task that runs until it is stopped, so that a kernel has something to run."""

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            await ended.wait()

        ctx.spawn(run, stop=ended.set)


class HasBell(Plugin):
    provides = (Bell,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Bell, Bell())


class NeedsBell(Plugin):
    needs = (Bell,)


class DeskFromBell(Plugin):
    """Provides a desk, and needs a bell to do so."""

    needs = (Bell,)
    provides = (Desk,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Desk, Desk(Store("of the bell")))


class BellFromDesk(Plugin):
    """Provides a bell, and needs a desk to do so."""

    needs = (Desk,)
    provides = (Bell,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Bell, Bell())


class HasDesk(Plugin):
    provides = (Desk,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Desk, Desk(Store("of the desk")))


class NeedsDesk(Plugin):
    needs = (Desk,)

    async def mount(self, ctx: Context) -> None:
        TRACE.append(f"{ctx.name} mounted")


class Breaks(Plugin):
    """Declares a desk, registers an undo, and then raises."""

    provides = (Desk,)

    async def mount(self, ctx: Context) -> None:
        ctx.defer(lambda: TRACE.append(f"{ctx.name} undone"))
        raise RuntimeError("no desk today")


class Owner(Plugin):
    """Mounts one group, and keeps it."""

    def __init__(self, name: str, inner: Mapping[str, Plugin[Any]], needs: tuple[type, ...] = ()) -> None:
        super().__init__()
        self.label = name
        self.inner = inner
        self.wanted = needs
        self.group: Group | None = None

    def needed(self, root: Path) -> tuple[type, ...]:
        return self.wanted

    async def mount(self, ctx: Context) -> None:
        self.group = await ctx.group(self.inner, name=self.label, isolate=True)
        TRACE.append(f"{ctx.name} mounted")


class Manager(Plugin):
    """Its task removes the store from its own group once, and ends a little later."""

    async def mount(self, ctx: Context) -> None:
        async def run() -> None:
            await ctx.home.remove("store")
            TRACE.append("manager removed the store")
            await asyncio.sleep(0.05)
            TRACE.append("manager ends")

        ctx.spawn(run)


class Quits(Plugin):
    """Its task removes its own plugin from the group."""

    async def mount(self, ctx: Context) -> None:
        async def run() -> None:
            await ctx.home.remove(ctx.id)
            TRACE.append(f"{ctx.name} removed itself")

        ctx.spawn(run)
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


async def settled() -> None:
    """Let the tasks that were just started run up to their first wait."""
    await asyncio.sleep(0)


def said(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records]


async def test_kernel_22_each_plugin_has_a_state_and_a_plugin_waits_for_a_service_that_is_mounted_later() -> None:
    TRACE.clear()
    # The owner does not declare what its group needs, so the kernel mounts it before the store.
    owner = Owner("acme", {"uses": Uses()})
    kernel = Kernel({"tenants": owner, "store": HasStore()})
    assert kernel.states() == {"tenants": INACTIVE, "store": INACTIVE}
    async with kernel:
        await settled()
        assert owner.group is not None
        assert kernel.states() == {"tenants": ACTIVE, "store": ACTIVE} and owner.group.states() == {"uses": ACTIVE}
        # The plugin of the group waited for the store.  Its callback and its task then follow the three steps of a start.
        assert TRACE == ["tenants mounted", "store mounted", "acme/uses mounted on store", "acme/uses ready", "acme/uses runs"]
    assert kernel.states() == {"tenants": INACTIVE, "store": INACTIVE}


async def test_kernel_23_a_plugin_is_added_while_the_group_runs(caplog: pytest.LogCaptureFixture) -> None:
    TRACE.clear()
    kernel = Kernel({"idle": Idle()})
    # A plugin that is added before the start is mounted with the others at the start.
    assert await kernel.add("early", HasStore("early")) == INACTIVE
    await kernel.remove("early")
    # A start does not reject a deployment that leaves a plugin inactive: the plugin waits, as it does when it is added later.
    unmet = Kernel({"idle": Idle()})
    assert await unmet.add("bell", NeedsBell()) == Status(State.inactive, (Bell,))
    async with unmet:
        assert unmet.states() == {"idle": ACTIVE, "bell": Status(State.inactive, (Bell,))}
    with pytest.raises(Unmet, match="'bell' needs Bell, and no plugin provides it"):
        unmet.check()
    caplog.clear()
    async with kernel:
        with caplog.at_level(logging.INFO, logger="firebox.kernel"):
            assert await kernel.add("store", HasStore()) == ACTIVE
            assert await kernel.add("uses", Uses()) == ACTIVE
        await settled()
        # Mounted, then its ready callback, then its task: the three steps of a start, for this plugin alone.
        assert TRACE == ["store mounted", "uses mounted on store", "uses ready", "uses runs"]
        assert said(caplog) == ["'store' is mounted", "'uses' is mounted"]
        assert list(kernel.states()) == ["idle", "store", "uses"] and kernel.get(Store).path == "store"

        # A plugin that cannot join is refused before anything changes.
        before = (kernel.states(), list(TRACE))
        with pytest.raises(Taken, match="the group has a plugin 'store' already"):
            await kernel.add("store", HasStore())
        with pytest.raises(Clash, match="'store' and 'second' both provide Store"):
            await kernel.add("second", HasStore())
        assert (kernel.states(), TRACE) == before

        # A plugin can be added before the plugin that provides its service.  It is pending, and the result says what it waits for.
        assert await kernel.add("clerk", NeedsDesk()) == Status(State.inactive, (Desk,))
        assert await kernel.add("counter", HasDesk()) == ACTIVE
        assert kernel.states()["clerk"] == ACTIVE and TRACE[-1] == "clerk mounted"
        await kernel.remove("counter")
        await kernel.remove("clerk")

        # The desk waits for a bell, and the next plugin would need the desk to provide one.
        assert await kernel.add("bell", HasBell()) == ACTIVE
        assert await kernel.add("desk", DeskFromBell()) == ACTIVE
        await kernel.remove("bell")
        assert kernel.states()["desk"] == Status(State.inactive, (Bell,))
        # A circle is not refused: the two plugins wait for each other and stay inactive.  ``check`` reports it.
        assert await kernel.add("ring", BellFromDesk()) == Status(State.inactive, (Desk,))
        assert kernel.states()["desk"] == Status(State.inactive, (Bell,))
        with pytest.raises(Cycle, match="these plugins need each other in a circle: desk, ring"):
            kernel.check()


async def test_kernel_24_a_plugin_is_removed_after_the_plugins_that_depend_on_it(caplog: pytest.LogCaptureFixture) -> None:
    kernel = Kernel({"store": HasStore(), "uses": Uses(), "idle": Idle()})
    async with kernel:
        await settled()
        TRACE.clear()
        with caplog.at_level(logging.INFO, logger="firebox.kernel"):
            await kernel.remove("store")
        # The dependent's task ends first.  The dependent is unmounted while the store is still there.  Then the store is unmounted.
        assert TRACE == ["uses ends", "uses unmounted from store", "store unmounted"]
        assert kernel.states() == {"uses": Status(State.inactive, (Store,)), "idle": ACTIVE}
        assert said(caplog) == ["'uses' is unmounted, and waits for Store"]

        # The dependent is mounted again when a plugin provides the store.
        TRACE.clear()
        assert await kernel.add("store", HasStore("second")) == ACTIVE
        await settled()
        assert TRACE == ["store mounted", "uses mounted on second", "uses ready", "uses runs"]

        # Removing a plugin that nothing depends on changes nothing else.
        TRACE.clear()
        await kernel.remove("uses")
        assert TRACE == ["uses ends", "uses unmounted from second"] and kernel.states() == {"idle": ACTIVE, "store": ACTIVE}
        with pytest.raises(NoSuchPlugin, match="the group has no plugin 'nobody'"):
            await kernel.remove("nobody")

        # A plugin can remove itself from its own task.  The kernel does not wait for that task: it ends when it returns.
        TRACE.clear()
        began = time.monotonic()
        await kernel.add("quits", Quits())
        await asyncio.sleep(0.01)
        assert TRACE == ["quits unmounted", "quits removed itself"] and "quits" not in kernel.states()
        assert time.monotonic() - began < 1.0 and kernel.left() == []


async def test_kernel_25_a_plugin_is_replaced_and_its_dependents_are_mounted_again() -> None:
    kernel = Kernel({"store": HasStore("first"), "uses": Uses(), "idle": Idle()})
    async with kernel:
        await settled()
        TRACE.clear()
        second = HasStore("second")
        assert await kernel.replace("store", second) == ACTIVE
        await settled()
        assert TRACE == ["uses ends", "uses unmounted from first", "store unmounted", "store mounted", "uses mounted on second", "uses ready", "uses runs"]
        # The plugin keeps its place among the plugins of the group.
        assert list(kernel.states()) == ["store", "uses", "idle"] and kernel.plugins["store"] is second

        # Replacing a plugin with itself restarts it, and its dependents with it.
        TRACE.clear()
        assert await kernel.replace("store", second) == ACTIVE
        await settled()
        assert TRACE == ["uses ends", "uses unmounted from second", "store unmounted", "store mounted", "uses mounted on second", "uses ready", "uses runs"]

        # A replacement that cannot join is refused before the old plugin is touched.
        TRACE.clear()
        with pytest.raises(Clash, match="'store' and 'uses' both provide Store"):
            await kernel.replace("uses", HasStore())
        with pytest.raises(NoSuchPlugin, match="the group has no plugin 'nobody'"):
            await kernel.replace("nobody", HasStore())
        assert TRACE == [] and kernel.plugins["store"] is second


async def test_kernel_26_a_mount_that_fails_while_the_kernel_runs_marks_the_plugin_as_failed(caplog: pytest.LogCaptureFixture) -> None:
    TRACE.clear()
    kernel = Kernel({"idle": Idle()})
    async with kernel:
        with caplog.at_level(logging.ERROR, logger="firebox.kernel"):
            status = await kernel.add("desk", Breaks())
        # The error is kept on the plugin and logged.  What the plugin did is undone, and the rest keeps running.
        assert status.state is State.failed and isinstance(status.error, RuntimeError) and str(status.error) == "no desk today"
        assert TRACE == ["desk undone"] and kernel.states()["idle"] == ACTIVE
        assert said(caplog) == ["'desk' failed to mount, and stays unmounted until it is replaced: RuntimeError: no desk today"]

        # A plugin that needs the failed plugin's service waits for it.
        assert await kernel.add("clerk", NeedsDesk()) == Status(State.inactive, (Desk,))
        # The kernel does not mount a failed plugin again by itself, whatever else changes.
        assert await kernel.add("store", HasStore()) == ACTIVE
        assert kernel.states()["desk"].state is State.failed

        # Replacing the failed plugin clears the failure, and the plugin that waited is mounted.
        TRACE.clear()
        assert await kernel.replace("desk", HasDesk()) == ACTIVE
        assert kernel.states()["clerk"] == ACTIVE and TRACE == ["clerk mounted"]

    # At a start it is the same: the plugin is failed, and the start goes on (KERNEL-5).
    async with Kernel({"desk": Breaks(), "idle": Idle()}) as started:
        assert started.states()["desk"].state is State.failed and started.states()["idle"] == ACTIVE


async def test_kernel_27_a_plugin_is_mounted_again_when_another_plugin_comes_to_provide_its_service(caplog: pytest.LogCaptureFixture) -> None:
    owner = Owner("acme", {"uses": Uses()}, needs=(Store,))
    kernel = Kernel({"store": HasStore("top"), "tenants": owner, "idle": Idle()})
    async with kernel:
        await settled()
        group = owner.group
        assert group is not None
        TRACE.clear()

        # The group gets a store of its own, which shadows the one above.  The plugin is unmounted from the store
        # that it was mounted against, and mounted again against the group's own.
        with caplog.at_level(logging.INFO, logger="firebox.kernel"):
            assert await group.add("store", HasStore("own")) == ACTIVE
        await settled()
        assert TRACE == ["acme/store mounted", "acme/uses ends", "acme/uses unmounted from top", "acme/uses mounted on own", "acme/uses ready", "acme/uses runs"]
        assert said(caplog) == [
            "'acme/store' provides Store in a realm of its own",
            "'acme/store' is mounted",
            "'acme/uses' is unmounted",
            "'acme/uses' is mounted",
        ]

        # When the group's own store is removed, the plugin goes back to the one above.
        TRACE.clear()
        await group.remove("store")
        await settled()
        assert TRACE == ["acme/uses ends", "acme/uses unmounted from own", "acme/store unmounted", "acme/uses mounted on top", "acme/uses ready", "acme/uses runs"]
        assert group.states() == {"uses": ACTIVE}


async def test_kernel_28_run_does_not_stop_when_a_task_ends_or_none_is_left() -> None:
    TRACE.clear()
    kernel = Kernel({"store": HasStore(), "uses": Uses(), "manager": Manager()})
    running = asyncio.create_task(kernel.run())
    async with asyncio.timeout(5):
        while "manager ends" not in TRACE:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.02)
    # The kernel ended the task of ``uses`` when the manager removed the store, and the manager's task ended by itself.
    # Neither ends the run.
    assert TRACE.index("uses ends") < TRACE.index("manager removed the store") < TRACE.index("manager ends") and not running.done()
    # The store is gone for good, so the plugin that needs it waits, and the manager stays mounted without a task.
    assert kernel.states() == {"uses": Status(State.inactive, (Store,)), "manager": ACTIVE}

    # When no plugin with a task is left, the run goes on as well: a plugin can be added to it.
    await kernel.remove("manager")
    await asyncio.sleep(0.02)
    assert kernel.tasks() == [] and not running.done()
    assert await kernel.add("store", HasStore()) == ACTIVE
    await settled()
    assert kernel.states() == {"uses": ACTIVE, "store": ACTIVE}
    kernel.finish()
    await asyncio.wait_for(running, 5)

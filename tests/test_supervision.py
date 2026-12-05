"""The kernel's own events, failed tasks and the supervisor (``docs/kernel.md``, KERNEL-33 to KERNEL-36)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from kernel_plugins import Store

from firebox import (
    Asked,
    Context,
    Events,
    Group,
    Kernel,
    Plugin,
    PluginChanged,
    PluginFailed,
    PluginRemoved,
    RestartWanted,
    State,
    Supervisor,
    SupervisorConfig,
)

TRACE: list[str] = []
"""What happened, in order."""


class HasStore(Plugin):
    provides = (Store,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Store, Store(ctx.name))
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Uses(Plugin):
    needs = (Store,)

    async def mount(self, ctx: Context) -> None:
        ctx.get(Store)
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Idle(Plugin):
    """Has a task that runs until it is stopped."""

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            await ended.wait()

        ctx.spawn(run, stop=ended.set)


class Watches(Plugin):
    """Writes each of the kernel's events about plugins into the trace."""

    async def mount(self, ctx: Context) -> None:
        ctx.on(PluginChanged, lambda changed: TRACE.append(f"{changed.name} is {changed.state}"))
        ctx.on(PluginRemoved, lambda removed: TRACE.append(f"{removed.name} is removed"))


class Breaks(Plugin):
    async def mount(self, ctx: Context) -> None:
        raise RuntimeError("no luck")


class Crashes(Plugin):
    """Provides a store, and has a task that raises when the test says so."""

    provides = (Store,)

    def __init__(self) -> None:
        super().__init__()
        self.go = asyncio.Event()

    async def mount(self, ctx: Context) -> None:
        self.go = asyncio.Event()

        async def run() -> None:
            await self.go.wait()
            raise OSError("the disk is gone")

        ctx.provide(Store, Store(ctx.name))
        ctx.spawn(run)
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Flaky(Plugin):
    """Its task fails at once for the first *failures* mounts, and then runs until it is stopped."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures
        self.mounts = 0

    async def mount(self, ctx: Context) -> None:
        self.mounts += 1
        mount = self.mounts
        ended = asyncio.Event()

        async def run() -> None:
            if mount <= self.failures:
                raise OSError(f"failure {mount}")
            TRACE.append(f"{ctx.name} runs on mount {mount}")
            await ended.wait()

        ctx.spawn(run, stop=ended.set)


class Answers(Plugin):
    """Takes responsibility for every failed plugin that it is asked about, and notes the question."""

    def __init__(self, label: str, answer: bool | None = True) -> None:
        super().__init__()
        self.label = label
        self.answer = answer

    async def mount(self, ctx: Context) -> None:
        def asked(failed: PluginFailed) -> bool | None:
            TRACE.append(f"{self.label} asked about {failed.name}, task={failed.task}")
            return self.answer

        ctx.on(PluginFailed, asked)


class Owner(Plugin):
    """Mounts one group, and keeps it."""

    def __init__(self, name: str, inner: Mapping[str, Plugin[Any]]) -> None:
        super().__init__()
        self.label = name
        self.inner = inner
        self.group: Group | None = None

    def needed(self, root: Path) -> tuple[type, ...]:
        return ()

    async def mount(self, ctx: Context) -> None:
        self.group = await ctx.group(self.inner, name=self.label)


async def until(done: Any, limit: float = 5.0) -> None:
    """Wait until *done* returns true, and fail when it does not within *limit* seconds."""
    async with asyncio.timeout(limit):
        while not done():
            await asyncio.sleep(0.005)


async def test_kernel_33_the_kernel_fires_an_event_when_a_plugin_changes_state(caplog: pytest.LogCaptureFixture) -> None:
    TRACE.clear()
    kernel = Kernel({"watches": Watches(), "idle": Idle()})
    async with kernel:
        # The listener hears the plugins that are mounted after it, at the start as well.
        # It hears each state that a plugin passes through: a plugin is loading while its mount runs.
        assert TRACE == ["watches is active", "idle is loading", "idle is active"]
        TRACE.clear()
        await kernel.add("store", HasStore())
        await kernel.add("uses", Uses())
        await kernel.remove("store")
        # The store stops providing first, and is unmounted after the plugin that reads it.
        assert TRACE == [
            "store is loading", "store is active", "uses is loading", "uses is active",
            "store is unloading", "uses is unloading", "uses unmounted", "uses is inactive", "store unmounted", "store is inactive", "store is removed",
        ]
        TRACE.clear()
        status = await kernel.add("breaks", Breaks())
        assert status.state is State.failed and TRACE == ["breaks is loading", "breaks is unloading", "breaks is failed"]
        # A plugin that is added and has to wait is told of as well.
        TRACE.clear()
        await kernel.remove("uses")
        await kernel.add("uses", Uses())
        assert TRACE == ["uses is removed", "uses is inactive"]

        # A listener that raises is logged, and the kernel goes on.
        class Raises(Plugin):
            async def mount(self, ctx: Context) -> None:
                def raises(changed: PluginChanged) -> None:
                    raise ValueError("a bad listener")

                ctx.on(PluginChanged, raises)

        await kernel.add("raises", Raises())
        with caplog.at_level(logging.ERROR, logger="firebox.kernel"):
            assert (await kernel.add("store", HasStore())).state is State.active
        assert kernel.states()["uses"].state is State.active
        assert "a listener of PluginChanged raised" in caplog.text


async def test_kernel_34_a_task_that_ends_with_an_error_fails_its_plugin() -> None:
    # Nobody takes responsibility: the plugin stays failed, its dependent waits, and the other plugins keep running.
    TRACE.clear()
    crashes = Crashes()
    kernel = Kernel({"store": crashes, "uses": Uses(), "idle": Idle()})
    running = asyncio.create_task(kernel.run())
    await until(lambda: kernel.started)
    crashes.go.set()
    await until(lambda: kernel.states()["store"].state is State.failed)
    await asyncio.sleep(0.02)
    states = kernel.states()
    assert isinstance(states["store"].error, OSError) and states["uses"].state is State.inactive and states["idle"].state is State.active
    # The plugin that depends on the failed plugin was unmounted before it.
    assert TRACE == ["uses unmounted", "store unmounted"] and not running.done()
    # A plugin ends the run without an error.
    kernel.finish()
    await asyncio.wait_for(running, 5)

    # Under ``strict``, the run ends with the error, after everything is unmounted.
    TRACE.clear()
    crashes = Crashes()
    kernel = Kernel({"store": crashes, "uses": Uses(), "idle": Idle()})
    running = asyncio.create_task(kernel.run(strict=True))
    await until(lambda: kernel.started)
    crashes.go.set()
    with pytest.raises(OSError, match="the disk is gone"):
        await asyncio.wait_for(running, 5)
    assert TRACE == ["uses unmounted", "store unmounted"]

    # The same holds for a plugin that was added after the start: for its task, and for a ``mount`` that raises.
    TRACE.clear()
    late = Crashes()
    kernel = Kernel({"idle": Idle()})
    running = asyncio.create_task(kernel.run(strict=True))
    await until(lambda: kernel.started)
    await kernel.add("store", late)
    late.go.set()
    with pytest.raises(OSError, match="the disk is gone"):
        await asyncio.wait_for(running, 5)

    class NeverMounts(Plugin):
        async def mount(self, ctx: Context) -> None:
            raise RuntimeError("no licence")

    kernel = Kernel({"idle": Idle()})
    running = asyncio.create_task(kernel.run(strict=True))
    await until(lambda: kernel.started)
    assert (await kernel.add("never", NeverMounts())).state is State.failed
    with pytest.raises(RuntimeError, match="no licence"):
        await asyncio.wait_for(running, 5)

    # A listener takes responsibility: the plugin is failed and unmounted, its dependent waits, and a strict run goes on.
    TRACE.clear()
    crashes = Crashes()
    kernel = Kernel({"answers": Answers("top"), "store": crashes, "uses": Uses(), "idle": Idle()})
    running = asyncio.create_task(kernel.run(strict=True))
    await until(lambda: kernel.started)
    crashes.go.set()
    await until(lambda: "top asked about store, task=True" in TRACE)
    states = kernel.states()
    assert states["store"].state is State.failed and isinstance(states["store"].error, OSError)
    assert states["uses"].state is State.inactive and states["idle"].state is State.active and not running.done()
    assert TRACE == ["uses unmounted", "store unmounted", "top asked about store, task=True"]
    # A plugin ends the run with an error of its choice.
    kernel.fail(RuntimeError("enough"))
    with pytest.raises(RuntimeError, match="enough"):
        await asyncio.wait_for(running, 5)


async def test_kernel_35_the_nearest_listener_is_asked_about_a_failed_plugin_first() -> None:
    # The events themselves: with ``nearest``, a group's own listeners are asked first, then those above, and none below.
    class Question(Asked[str]):
        pass

    top = Events()
    middle = Events(top)
    bottom = Events(middle)
    asked: list[str] = []
    for name, events, answer in (("top", top, "top"), ("middle", middle, None), ("bottom", bottom, "bottom")):

        def listener(question: Question, name: str = name, answer: str | None = answer) -> str | None:
            asked.append(name)
            return answer

        events.on(Question, listener)
    assert await middle.serial(Question(), nearest=True) == "top" and asked == ["middle", "top"]
    asked.clear()
    # Without it, the topmost group is asked first, as for every other event.
    assert await middle.serial(Question()) == "top" and asked == ["top"]

    # In a kernel: a failure inside a group is put to the group's own listener, and the one at the top is not asked.
    TRACE.clear()
    owner = Owner("acme", {"answers": Answers("acme"), "breaks": Idle()})
    kernel = Kernel({"answers": Answers("top"), "tenants": owner, "idle": Idle()})
    async with kernel:
        assert owner.group is not None
        await owner.group.add("bad", Breaks())
        assert TRACE == ["acme asked about acme/bad, task=False"]
        # A failure at the top is not put to a listener inside a group.
        TRACE.clear()
        await kernel.add("bad", Breaks())
        assert TRACE == ["top asked about bad, task=False"]
        # When the nearest listener does not answer, the next one above is asked.
        TRACE.clear()
        await owner.group.replace("answers", Answers("acme", answer=None))
        await owner.group.replace("bad", Breaks())
        assert TRACE == ["acme asked about acme/bad, task=False", "top asked about acme/bad, task=False"]


async def test_kernel_36_the_supervisor_restarts_failed_plugins_by_a_policy(caplog: pytest.LogCaptureFixture) -> None:

    # A task that fails twice is restarted twice, and then the plugin runs.
    TRACE.clear()
    flaky = Flaky(failures=2)
    kernel = Kernel({"supervisor": Supervisor(SupervisorConfig(restarts=3, delay=0.0)), "flaky": flaky, "idle": Idle()})
    running = asyncio.create_task(kernel.run())
    await until(lambda: "flaky runs on mount 3" in TRACE)
    assert flaky.mounts == 3 and kernel.states()["flaky"].state is State.active and not running.done()

    # A plugin asks to be restarted, and the nearest supervisor does it.
    assert await kernel.events.serial(RestartWanted(kernel, "flaky", "a lost connection"), nearest=True) is True
    await until(lambda: "flaky runs on mount 4" in TRACE)
    kernel.fail(RuntimeError("the test is done"))
    with pytest.raises(RuntimeError, match="the test is done"):
        await asyncio.wait_for(running, 5)

    # When the policy allows no more restarts, the supervisor gives up.  With ``stop``, the run ends with the plugin's error.
    kernel = Kernel({"supervisor": Supervisor(SupervisorConfig(restarts=1, delay=0.0)), "flaky": Flaky(failures=9), "idle": Idle()})
    with caplog.at_level(logging.ERROR, logger="firebox.supervisor"), pytest.raises(OSError, match="failure 2"):
        await asyncio.wait_for(kernel.run(), 5)
    assert "the supervisor 'supervisor' gives up on 'flaky' after 1 restarts within 60.0 seconds" in caplog.text

    # With ``leave``, the plugin stays failed and the rest keeps running.
    flaky = Flaky(failures=9)
    kernel = Kernel({"supervisor": Supervisor(SupervisorConfig(restarts=1, delay=0.0, give_up="leave")), "flaky": flaky, "idle": Idle()})
    running = asyncio.create_task(kernel.run())
    await until(lambda: flaky.mounts == 2 and kernel.states()["flaky"].state is State.failed)
    await asyncio.sleep(0.02)
    assert flaky.mounts == 2 and not running.done()
    kernel.fail(RuntimeError("the test is done"))
    with pytest.raises(RuntimeError, match="the test is done"):
        await asyncio.wait_for(running, 5)

    # A mount that keeps failing is restarted too.  With ``stop``, the supervisor ends the run when it gives up.
    class NeverMounts(Plugin):
        mounts = 0

        async def mount(self, ctx: Context) -> None:
            NeverMounts.mounts += 1
            raise RuntimeError(f"mount {NeverMounts.mounts} failed")

    kernel = Kernel({"supervisor": Supervisor(SupervisorConfig(restarts=2, delay=0.0)), "idle": Idle()})
    running = asyncio.create_task(kernel.run())
    await until(lambda: kernel.started)
    assert (await kernel.add("never", NeverMounts())).state is State.failed
    with pytest.raises(RuntimeError, match="mount 3 failed"):
        await asyncio.wait_for(running, 5)
    assert NeverMounts.mounts == 3

"""The kernel (``docs/kernel.md``, KERNEL-1 to KERNEL-9)."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from kernel_plugins import Bell, Desk, Fails, Needs, NeedsDesk, Provides, Recorded, Store

from firebox import GRACE, Clash, Context, Cycle, Kernel, NotActive, NotDeclared, NotProvided, Plugin, State, Status, Unmet


async def test_kernel_1_plugins_are_mounted_in_the_order_of_what_they_need_and_unmounted_in_the_reverse() -> None:
    events: list[str] = []
    # Listed last first: the order is found from what each needs and provides.
    kernel = Kernel({"front": NeedsDesk(events), "desk": Needs(events), "store": Provides(events)})
    assert kernel.order() == ["store", "desk", "front"]
    async with kernel:
        assert events[-3:] == ["store mounted", "desk mounted with memory", "front mounted"]
        assert kernel.get(Desk).store is kernel.get(Store)
        events.clear()
    assert events[:2] == ["front unmounted", "desk unmounted"] and events[-1] == "store closed"
    with pytest.raises(NotProvided, match="no mounted plugin provides Store"):
        kernel.get(Store)
    # Plugins that need nothing of each other keep the order in which they are listed.
    assert Kernel({"b": Recorded([]), "a": Recorded([]), "c": Recorded([])}).order() == ["b", "a", "c"]


async def test_kernel_2_two_providers_of_one_service_are_refused_and_a_plugin_that_cannot_be_mounted_waits() -> None:
    events: list[str] = []

    class NeedsBell(Recorded):
        needs = (Bell,)

    class DeskNeedsFront(Recorded):
        needs = (Bell,)
        provides = (Desk,)

    class FrontNeedsDesk(Recorded):
        needs = (Desk,)
        provides = (Bell,)

    unmet = {"store": Provides(events), "bell": NeedsBell(events)}
    clash = {"one": Provides(events), "two": Provides(events)}
    circle = {"store": Provides(events), "desk": DeskNeedsFront(events), "front": FrontNeedsDesk(events)}
    # ``check`` reads the declarations and mounts nothing: it raises for each of the three.  ``plan`` and a strict run use it.
    for plugins, kind, said in (
        (unmet, Unmet, "'bell' needs Bell, and no plugin provides it"),
        (clash, Clash, "'one' and 'two' both provide Store"),
        (circle, Cycle, "need each other in a circle: desk, front"),
    ):
        with pytest.raises(kind, match=said):
            Kernel(plugins).check()
    assert events == []
    # A start refuses two providers of one service, before it mounts anything: a service has one possible provider.
    with pytest.raises(Clash, match="'one' and 'two' both provide Store"):
        await Kernel(clash).start()
    assert events == []
    # A plugin whose need nobody provides does not stop the start: it is inactive, and waits.
    async with Kernel(unmet) as kernel:
        assert kernel.states() == {"store": Status(State.active), "bell": Status(State.inactive, (Bell,))}
    # Plugins that need each other in a circle stay inactive, and the others are mounted.
    async with Kernel(circle) as kernel:
        assert {id: status.state for id, status in kernel.states().items()} == {"store": State.active, "desk": State.inactive, "front": State.inactive}
    # A strict run ends for a plugin that is not active, and says which and why.
    with pytest.raises(NotActive, match="not every plugin is active: 'bell' waits for Bell"):
        await Kernel(unmet).run(strict=True)


async def test_kernel_3_a_plugin_gets_and_provides_what_it_says_and_nothing_else() -> None:
    events: list[str] = []

    class Sneaks(Recorded):
        async def mount(self, ctx: Context) -> None:
            ctx.get(Store)

    class Oversteps(Recorded):
        async def mount(self, ctx: Context) -> None:
            ctx.provide(Desk, Desk(Store("x")))

    class Forgets(Recorded):
        provides = (Desk,)

        async def mount(self, ctx: Context) -> None:
            return None

    class Unwritten(Plugin):
        pass

    for plugin, kind, said in (
        (Sneaks(events), NotDeclared, "'it' asks for Store and does not say that it needs it"),
        (Oversteps(events), NotDeclared, "'it' provides Desk and does not say that it provides it"),
        (Unwritten(), NotImplementedError, "Unwritten has no mount"),
    ):
        # The plugin's mount raises: the plugin is failed with that error, and the other plugin is mounted.
        async with Kernel({"store": Provides(events), "it": plugin}) as kernel:
            status = kernel.states()["it"]
            assert status.state is State.failed and isinstance(status.error, kind) and said in str(status.error)
            assert kernel.states()["store"] == Status(State.active) and kernel.get(Store).path == "memory"
        assert events[-1] == "store closed"
    # A plugin that says it provides a service and does not is mounted.  A plugin that needs the service waits.
    async with Kernel({"store": Provides(events), "it": Forgets(events), "front": NeedsDesk(events)}) as kernel:
        assert kernel.states() == {"store": Status(State.active), "it": Status(State.active), "front": Status(State.inactive, (Desk,))}


async def test_kernel_4_what_a_plugin_did_through_its_context_is_undone_last_first() -> None:
    events: list[str] = []
    async with Kernel({"store": Provides(events)}) as kernel:
        assert events == ["store opened", "connected", "store mounted"] and kernel.get(Store).path == "memory"
        events.clear()
    # The service goes first, then each undo, then what was entered: the reverse of the mount.
    assert events == ["async undo", "plain undo", "disconnected", "store closed"]


async def test_kernel_5_a_mount_that_fails_is_undone_and_the_other_plugins_are_mounted() -> None:
    events: list[str] = []
    kernel = Kernel({"store": Provides(events), "desk": Needs(events), "broken": Fails(events), "after": NeedsDesk(events)})
    async with kernel:
        # What the failing plugin did is undone, and the error is kept on it.  The start goes on: the plugins before it and after it are mounted.
        status = kernel.states()["broken"]
        assert status.state is State.failed and isinstance(status.error, RuntimeError) and str(status.error) == "this plugin cannot mount"
        assert "broken undone" in events and "desk mounted with memory" in events
        assert all(kernel.states()[id] == Status(State.active) for id in ("store", "desk", "after"))
    assert events[-1] == "store closed"
    # A strict run ends for it, and says what the plugin failed with.
    with pytest.raises(NotActive, match="'broken' failed: RuntimeError: this plugin cannot mount"):
        await Kernel({"store": Provides([]), "broken": Fails([])}).run(strict=True)
    # A strict start does the same for a program that starts a kernel itself: everything is unmounted again,
    # and the error of the plugin is the cause of what is raised.
    strict = Kernel({"store": Provides(events), "broken": Fails(events)})
    with pytest.raises(NotActive) as refused:
        await strict.start(strict=True)
    assert isinstance(refused.value.__cause__, RuntimeError) and events[-1] == "store closed"
    with pytest.raises(NotProvided):
        strict.get(Store)


async def test_kernel_6_a_task_starts_when_every_plugin_is_mounted_and_ends_before_any_plugin_is_unmounted(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []
    began = time.monotonic()
    asked = asyncio.Event()

    class Serves(Recorded):
        needs = (Store,)

        async def mount(self, ctx: Context) -> None:
            async def serve() -> None:
                # Each plugin is mounted by now, also the ones listed after this one.
                events.append(f"serving after {', '.join(sorted(e for e in events if e.endswith('mounted')))}")
                await asked.wait()
                events.append("served")

            ctx.spawn(serve, stop=asked.set)
            self.events.append(f"{ctx.id} mounted")

    class Watches(Recorded):
        async def mount(self, ctx: Context) -> None:
            async def watch() -> None:
                try:
                    await asyncio.Event().wait()
                finally:
                    events.append("watch cancelled")

            ctx.spawn(watch)
            self.events.append(f"{ctx.id} mounted")

    async with Kernel({"web": Serves(events), "store": Provides(events), "watch": Watches(events), "desk": Needs(events), "front": NeedsDesk(events)}):
        assert "serving after front mounted, store mounted, watch mounted, web mounted" not in events
        await asyncio.sleep(0)
        assert "serving after front mounted, store mounted, watch mounted, web mounted" in events
    # With a stop, the task is asked to end and is waited for; with none, it is cancelled at once.
    assert "served" in events and "watch cancelled" in events and events[-1] == "store closed"
    # Each task has ended before any plugin is unmounted, also a plugin that was mounted after the task's own:
    # a task never runs on what another plugin has taken away.  The task that started last ends first: the web's,
    # because the web was mounted when its store was there, after the plugins that need nothing.
    assert events.index("served") < events.index("watch cancelled") < events.index("front unmounted") < events.index("desk unmounted")
    # Neither had to be given up on, and nothing waited for the grace.
    assert caplog.records == [] and time.monotonic() - began < 2

    # ``run`` lasts until it is ended.  A task that ends by itself does not end it.
    class Ends(Recorded):
        async def mount(self, ctx: Context) -> None:
            async def once() -> None:
                self.events.append("ran")

            ctx.spawn(once)

    class Finishes(Recorded):
        async def mount(self, ctx: Context) -> None:
            async def once() -> None:
                self.events.append("done")
                ctx.home.finish()

            ctx.spawn(once)

    class GivesUp(Recorded):
        async def mount(self, ctx: Context) -> None:
            async def once() -> None:
                ctx.home.fail(OSError("the port is taken"))

            ctx.spawn(once)
            ctx.defer(lambda: self.events.append("gives up unmounted"))

    events.clear()
    running = asyncio.create_task(Kernel({"ends": Ends(events), "watch": Watches(events)}).run())
    await asyncio.sleep(0.05)
    assert events == ["watch mounted", "ran"] and not running.done()
    # The caller ends the run by cancelling it: everything is unmounted.
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert events == ["watch mounted", "ran", "watch cancelled"]
    # A plugin ends the run with ``finish``: ``run`` returns.
    events.clear()
    async with asyncio.timeout(5):
        await Kernel({"finishes": Finishes(events), "watch": Watches(events)}).run()
    assert events == ["watch mounted", "done", "watch cancelled"]
    # A plugin ends the run with ``fail``: ``run`` raises the error, after everything is unmounted.
    events.clear()
    with pytest.raises(OSError, match="the port is taken"):
        await asyncio.wait_for(Kernel({"gives up": GivesUp(events)}).run(), 5)
    assert events == ["gives up unmounted"]
    # A kernel whose plugins have no task runs as well, until it is ended.
    kernel = Kernel({"store": Provides(events)})
    running = asyncio.create_task(kernel.run())
    await asyncio.sleep(0.05)
    assert kernel.started and not running.done()
    kernel.finish()
    await asyncio.wait_for(running, 5)
    assert events[-1] == "store closed"


async def test_kernel_7_a_kernel_can_be_started_again_and_a_service_is_one_at_a_time() -> None:
    events: list[str] = []
    kernel = Kernel({"store": Provides(events), "desk": Needs(events)})
    for _ in range(2):
        async with kernel:
            assert kernel.get(Store).path == "memory"
            with pytest.raises(Clash, match="Store is provided already"):
                kernel.offer(Store, Store("another"))
    assert events.count("store opened") == 2 and events.count("store closed") == 2


async def test_kernel_8_a_task_that_does_not_end_when_it_is_asked_is_cancelled_after_the_grace_and_the_rest_is_unmounted(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []

    class Slow(Recorded):
        """Its stop does not end its task."""

        async def mount(self, ctx: Context) -> None:
            async def wait() -> None:
                try:
                    await asyncio.Event().wait()
                finally:
                    events.append("slow cancelled")

            assert ctx.grace == 0.05
            ctx.spawn(wait, stop=lambda: events.append("slow asked"))

    class Hangs(Recorded):
        """Its stop is a coroutine that never returns."""

        async def mount(self, ctx: Context) -> None:
            async def wait() -> None:
                try:
                    await asyncio.Event().wait()
                finally:
                    events.append("hangs cancelled")

            async def stop() -> None:
                events.append("hangs asked")
                await asyncio.Event().wait()

            ctx.spawn(wait, stop=stop)

    class Stubborn(Recorded):
        """Its task takes no notice of the first time that it is cancelled."""

        async def mount(self, ctx: Context) -> None:
            async def wait() -> None:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    events.append("stubborn refused")
                    await asyncio.Event().wait()

            ctx.spawn(wait)

    kernel = Kernel({"store": Provides(events), "slow": Slow(events), "hangs": Hangs(events), "stubborn": Stubborn(events)}, grace=0.05)
    assert Kernel({}).grace == GRACE == 10.0
    with caplog.at_level(logging.WARNING, logger="firebox.kernel"):
        began = time.monotonic()
        # A kernel that waited for ever would hang here: the limit makes that a failure.
        async with asyncio.timeout(5):
            async with kernel:
                await asyncio.sleep(0)
                [stubborn] = [task for task in kernel.tasks() if task.get_name() == "stubborn"]
        took = time.monotonic() - began
    # Each was given the grace and no more, and the plugin that was mounted first is unmounted all the same.
    assert 0.1 <= took < 1.0
    assert events.index("stubborn refused") < events.index("hangs asked") < events.index("hangs cancelled") < events.index("slow asked") < events.index("slow cancelled")
    assert events[-1] == "store closed"
    said = [(record.levelname, record.getMessage()) for record in caplog.records]
    assert said == [
        ("ERROR", "the task of 'stubborn' did not end when it was cancelled: it is left, and the rest is unmounted"),
        ("WARNING", "the task of 'hangs' did not end within 0.05 seconds of being asked to: it is cancelled"),
        ("WARNING", "the task of 'slow' did not end within 0.05 seconds of being asked to: it is cancelled"),
    ]
    # The kernel names the task that it left running, until that task ends.
    assert kernel.left() == ["stubborn"]
    stubborn.cancel()
    await asyncio.wait({stubborn})
    assert kernel.left() == []


async def test_kernel_9_a_plugin_is_told_when_every_plugin_is_mounted_before_any_task_starts() -> None:
    events: list[str] = []

    class Counter:
        """A service to which other plugins add."""

        def __init__(self) -> None:
            self.added: list[str] = []

    class Counts(Recorded):
        """Reads at ``ready`` what every plugin added, also the ones that are listed after it."""

        provides = (Counter,)

        async def mount(self, ctx: Context) -> None:
            counter = Counter()
            ctx.provide(Counter, counter)

            def ready() -> None:
                events.append(f"{ctx.id} ready with {', '.join(counter.added)}")
                ctx.defer(lambda: events.append(f"{ctx.id} undid what it did when ready"))

            async def run() -> None:
                events.append("task started")
                await asyncio.Event().wait()

            ctx.ready(ready)
            ctx.spawn(run)
            events.append(f"{ctx.id} mounted")

    class Adds(Recorded):
        needs = (Counter,)

        async def mount(self, ctx: Context) -> None:
            ctx.get(Counter).added.append(ctx.id)

            async def ready() -> None:
                await asyncio.sleep(0)
                events.append(f"{ctx.id} ready")

            ctx.ready(ready)
            events.append(f"{ctx.id} mounted")

    async with Kernel({"counts": Counts(events), "one": Adds(events), "two": Adds(events)}):
        # Each is told in the order of mounting, after the last mount and before the first task; a call may be a coroutine.
        assert events == ["counts mounted", "one mounted", "two mounted", "counts ready with one, two", "one ready", "two ready"]
        await asyncio.sleep(0)
        assert events[-1] == "task started"
    # What a plugin did through its context when it was told is undone at unmount, like the rest.
    assert events[-1] == "counts undid what it did when ready"

    # A call that fails is as a mount that fails: its plugin is unmounted and failed.  The others are told, and their tasks start.
    failing = [True]

    class NotReady(Recorded):
        needs = (Counter,)

        async def mount(self, ctx: Context) -> None:
            def ready() -> None:
                events.append(f"{ctx.id} asked whether it is ready")
                if failing[0]:
                    raise ValueError("two fillers for one role")

            ctx.ready(ready)
            ctx.defer(lambda: events.append(f"{ctx.id} unmounted"))

    events.clear()
    kernel = Kernel({"counts": Counts(events), "broken": NotReady(events), "after": Adds(events)})
    async with kernel:
        await asyncio.sleep(0)
        status = kernel.states()["broken"]
        assert status.state is State.failed and isinstance(status.error, ValueError) and str(status.error) == "two fillers for one role"
        assert "broken unmounted" in events and "after ready" in events and "task started" in events
        assert kernel.states()["counts"] == Status(State.active) and kernel.states()["after"] == Status(State.active)
    # A strict run ends for it, and says what the plugin failed with.
    with pytest.raises(NotActive, match="'broken' failed: ValueError: two fillers for one role"):
        await kernel.run(strict=True)
    # A call is made once for each start: one that was kept for a start that failed is not made at the next,
    # and neither is one of a start that went well.
    failing[0] = False
    for _ in range(2):
        events.clear()
        async with kernel:
            await asyncio.sleep(0)
        assert events.count("broken asked whether it is ready") == 1 and events.count("counts ready with after") == 1 and events.count("after ready") == 1
        assert events.count("task started") == 1

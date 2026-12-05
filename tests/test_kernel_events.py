"""The events of the kernel (``docs/kernel.md``, KERNEL-10 to KERNEL-16)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from typing import Any

import pytest

from firebox import Around, Asked, Context, Events, Kernel, Next, Plugin, Told, answered


@dataclass(frozen=True)
class Parked(Told):
    """Something that is told."""

    turn: str


@dataclass(frozen=True)
class Other(Told):
    turn: str


@dataclass(frozen=True)
class Who(Asked[str]):
    """Something that is asked: who takes a turn."""

    turn: str


@dataclass(frozen=True)
class Doing(Around[str]):
    """Something that a listener is around."""

    turn: str


def test_kernel_10_a_listener_hears_the_events_of_one_class_in_the_order_of_listening_until_it_is_taken_away() -> None:
    events, heard = Events(), []
    off_a = events.on(Parked, lambda event: heard.append(("a", event.turn)))
    events.on(Parked, lambda event: heard.append(("b", event.turn)))
    events.on(Other, lambda event: heard.append(("other", event.turn)))
    # Before the ones that are there: it hears first.
    off_c = events.on(Parked, lambda event: heard.append(("c", event.turn)), prepend=True)
    events.emit(Parked("R-1"))
    assert heard == [("c", "R-1"), ("a", "R-1"), ("b", "R-1")] and len(events.listeners(Parked)) == 3
    # Taken away: it hears no more.  What takes it away says whether it was still there.
    assert off_a() is True and off_a() is False and off_c() is True
    heard.clear()
    events.emit(Parked("R-2"))
    events.emit(Other("R-3"))
    assert heard == [("b", "R-2"), ("other", "R-3")]
    # An event with no listener is fired, and nothing happens.
    Events().emit(Parked("R-0"))
    # One function can listen twice, and is taken away once for each time.
    def twice(event: Parked) -> None:
        heard.append(("twice", event.turn))

    first, second = events.on(Parked, twice), events.on(Parked, twice)
    assert first() is True and len(events.listeners(Parked)) == 2 and second() is True and second() is False
    # For the next event alone.
    heard.clear()
    events.once(Parked, lambda event: heard.append(("once", event.turn)))
    events.emit(Parked("R-4"))
    events.emit(Parked("R-5"))
    assert heard == [("b", "R-4"), ("once", "R-4"), ("b", "R-5")]
    # A listener that is taken away while an event is told does not keep the one after it from hearing.
    heard.clear()
    events.once(Parked, lambda event: heard.append(("once", event.turn)))
    off_after = events.on(Parked, lambda event: heard.append(("after", event.turn)))
    events.emit(Parked("R-6"))
    assert heard == [("b", "R-6"), ("once", "R-6"), ("after", "R-6")] and off_after() is True
    # A listener is a function.
    with pytest.raises(TypeError, match="a listener of Parked is a function"):
        events.on(Parked, "tell")  # type: ignore[call-overload]


async def test_kernel_11_emit_tells_each_listener_and_awaits_nothing_and_parallel_awaits_them_together() -> None:
    events, heard = Events(), []

    async def slow(event: Parked) -> None:
        await asyncio.sleep(0.01)
        heard.append(("slow", event.turn))

    def plain(event: Parked) -> None:
        heard.append(("plain", event.turn))

    def broken(event: Parked) -> None:
        raise OSError("the disk is full")

    async def late(event: Parked) -> None:
        await asyncio.sleep(0)
        raise ValueError("too late")

    events.on(Parked, slow)
    events.on(Parked, broken)
    events.on(Parked, late)
    events.on(Parked, plain)
    # Every listener is told, whatever another raised; what was raised comes as one group.
    with pytest.raises(ExceptionGroup, match="2 of the listeners of Parked failed") as raised:
        await events.parallel(Parked("R-1"))
    assert heard == [("plain", "R-1"), ("slow", "R-1")] and sorted(type(error).__name__ for error in raised.value.exceptions) == ["OSError", "ValueError"]
    # With nothing that fails, nothing is raised; with no listener, nothing happens.
    quiet = Events()
    quiet.on(Parked, slow)
    quiet.on(Parked, plain)
    await quiet.parallel(Parked("R-2"))
    await quiet.parallel(Other("R-2"))
    assert heard[-2:] == [("plain", "R-2"), ("slow", "R-2")]

    # ``emit`` awaits nothing: a listener that is a coroutine function is refused, since it would never run.
    with pytest.raises(TypeError, match="Parked is fired with emit, which awaits nothing"):
        quiet.emit(Parked("R-3"))
    # What a listener raises is raised, and the ones after it are not told.
    strict, told = Events(), []
    strict.on(Parked, broken)
    strict.on(Parked, lambda event: told.append(event.turn))
    with pytest.raises(OSError, match="the disk is full"):
        strict.emit(Parked("R-4"))
    assert told == []


async def test_kernel_12_serial_and_bail_ask_in_order_until_one_answers() -> None:
    events, asked = Events(), []

    def nothing(event: Who) -> None:
        asked.append("nothing")

    def no(event: Who) -> bool:
        asked.append("no")
        return False

    async def later(event: Who) -> str:
        asked.append("later")
        await asyncio.sleep(0)
        return f"later:{event.turn}"

    def never(event: Who) -> str:
        asked.append("never")
        return "never"

    for listener in (nothing, no, later, never):
        events.on(Who, listener)
    # Neither ``None`` nor ``False`` is an answer.  The first that answers is the answer, and the rest are not asked.
    assert await events.serial(Who("R-1")) == "later:R-1" and asked == ["nothing", "no", "later"]
    assert await Events().serial(Who("R-1")) is None
    assert answered(0) and answered("") and not answered(None) and not answered(False)
    # ``bail`` is the same with nothing awaited.
    plain, asked_plain = Events(), []
    plain.on(Who, lambda event: asked_plain.append("first"))
    plain.on(Who, lambda event: 0)
    plain.on(Who, lambda event: asked_plain.append("third"))
    assert plain.bail(Who("R-2")) == 0 and asked_plain == ["first"] and Events().bail(Who("R-2")) is None
    with pytest.raises(TypeError, match="Who is fired with bail, which awaits nothing"):
        events.bail(Who("R-3"))
    # A listener that is put before the others answers first.
    events.on(Who, lambda event: "mine", prepend=True)
    assert await events.serial(Who("R-4")) == "mine"


async def test_kernel_13_a_waterfall_puts_each_listener_around_the_next_and_the_last_around_what_would_be_done() -> None:
    events, trace = Events(), []

    def inner(event: Doing) -> str:
        trace.append(f"inner {event.turn}")
        return f"done {event.turn}"

    # With no listener it is what would have been done, and nothing else.
    assert await events.waterfall(Doing("R-1"), inner) == "done R-1" and trace == ["inner R-1"]

    async def outer(event: Doing, next: Next) -> str:
        trace.append("outer in")
        result = await next()
        trace.append("outer out")
        return f"[{result}]"

    async def middle(event: Doing, next: Next) -> str:
        trace.append("middle in")
        # It hands another event on, and changes what comes back.
        result = await next(replace(event, turn=event.turn + "'"))
        return result.upper()

    events.on(Doing, outer)
    events.on(Doing, middle)
    trace.clear()
    assert await events.waterfall(Doing("R-2"), inner) == "[DONE R-2']"
    assert trace == ["outer in", "middle in", "inner R-2'", "outer out"]

    # A listener that does not call ``next`` keeps the rest from running, what would have been done too.
    def instead(event: Doing, next: Next) -> str:
        trace.append("instead")
        return "mine"

    off = events.on(Doing, instead, prepend=True)
    trace.clear()
    assert await events.waterfall(Doing("R-3"), inner) == "mine" and trace == ["instead"]
    off()
    # What would have been done may be a coroutine function, and a listener a plain function that hands on what ``next`` gives.
    async def slow(event: Doing) -> str:
        await asyncio.sleep(0)
        return f"slow {event.turn}"

    plain = Events()
    plain.on(Doing, lambda event, next: next())
    assert await plain.waterfall(Doing("R-4"), slow) == "slow R-4"
    # What a listener or the inner raises is raised to whoever fired, through the listeners around it.
    def fails(event: Doing) -> str:
        raise OSError("no")

    seen: list[str] = []

    async def watches(event: Doing, next: Next) -> Any:
        try:
            return await next()
        except OSError as error:
            seen.append(str(error))
            raise

    plain.on(Doing, watches, prepend=True)
    with pytest.raises(OSError, match="no"):
        await plain.waterfall(Doing("R-5"), fails)
    assert seen == ["no"]


async def test_kernel_14_a_plugin_listens_through_its_context_until_it_is_unmounted(caplog: pytest.LogCaptureFixture) -> None:
    heard: list[str] = []

    class Listens(Plugin):
        async def mount(self, ctx: Context) -> None:
            ctx.on(Parked, lambda event: heard.append(f"{ctx.id} {event.turn}"))

    class First(Plugin):
        async def mount(self, ctx: Context) -> None:
            ctx.on(Parked, lambda event: heard.append(f"{ctx.id} {event.turn}"), prepend=True)
            # What comes back takes the listener away before the plugin is unmounted.
            off = ctx.on(Other, lambda event: heard.append("other"))
            assert off() is True
            ctx.on(Doing, lambda event, next: next())
            ctx.on(Who, lambda event: None)

    class Fires(Plugin):
        async def mount(self, ctx: Context) -> None:
            self.events = ctx.events

    fires = Fires()
    kernel = Kernel({"a": Listens(), "b": Listens(), "first": First(), "fires": fires})
    with caplog.at_level(logging.INFO, logger="firebox.plugin"):
        await kernel.start()
    # Who listens to what is said when a deployment starts, by the id of the entry.
    assert [record.getMessage() for record in caplog.records] == ["'a' listens to Parked", "'b' listens to Parked", "'first' listens to Parked, before the others", "'first' listens to Other", "'first' is around Doing", "'first' answers Who"]
    await kernel.stop()
    async with kernel:
        # One set of events for the plugins of a kernel: a plugin fires, and the others hear, in the order of listening.
        assert fires.events is kernel.events
        fires.events.emit(Parked("R-1"))
        fires.events.emit(Other("R-1"))
        assert heard == ["first R-1", "a R-1", "b R-1"]
    # Unmounted: nobody listens.
    assert kernel.events.listeners(Parked) == [] and kernel.events.listeners(Other) == [] and kernel.events.listeners(Doing) == []
    kernel.events.emit(Parked("R-2"))
    assert len(heard) == 3
    # Started again, they listen again, once each.
    async with kernel:
        kernel.events.emit(Parked("R-3"))
    assert heard[3:] == ["first R-3", "a R-3", "b R-3"]


async def test_kernel_15_a_mount_that_fails_leaves_no_listener() -> None:
    class Listens(Plugin):
        async def mount(self, ctx: Context) -> None:
            ctx.on(Parked, print)

    class Fails(Plugin):
        async def mount(self, ctx: Context) -> None:
            ctx.on(Parked, print)
            raise OSError("no")

    kernel = Kernel({"a": Listens(), "b": Fails()})
    async with kernel:
        # The plugin whose mount raised is failed, and what it did is undone: its listener is gone.  The other plugin's stays.
        assert isinstance(kernel.states()["b"].error, OSError) and len(kernel.events.listeners(Parked)) == 1
    assert kernel.events.listeners(Parked) == []


async def test_kernel_16_the_class_of_an_event_says_how_it_is_fired_and_what_a_listener_takes() -> None:
    events = Events()

    def one(event: Any) -> None: ...

    def two(event: Any, next: Any) -> None: ...

    def any_number(*given: Any) -> None: ...

    def with_more(event: Any, next: Any = None, *, loud: bool = False) -> None: ...

    def needs_a_name(event: Any, *, loud: bool) -> None: ...

    # A listener of what is told or asked takes the event; one of what it is around takes the event and ``next``.
    # It is refused when it is put on, and not when the event is fired.
    for kind, fits, wrong, said in (
        (Parked, one, two, "a listener of Parked takes the event alone"),
        (Who, one, two, "a listener of Who takes the event alone"),
        (Doing, two, one, "a listener of Doing takes the event and next: it is around the event"),
    ):
        events.on(kind, fits)  # type: ignore[call-overload]
        events.on(kind, any_number)  # type: ignore[call-overload]
        events.on(kind, with_more)  # type: ignore[call-overload]
        with pytest.raises(TypeError, match=said):
            events.on(kind, wrong)  # type: ignore[call-overload]
        with pytest.raises(TypeError, match=said):
            events.once(kind, wrong)  # type: ignore[call-overload]
        with pytest.raises(TypeError, match=f"a listener of {kind.__name__} takes"):
            events.on(kind, needs_a_name)  # type: ignore[call-overload]
        assert len(events.listeners(kind)) == 3
    # A function whose arguments cannot be read, as some that are built in, is taken; a method by what it takes beside itself.
    events.on(Parked, vars)
    events.on(Doing, getattr)  # type: ignore[call-overload]

    class Hears:
        def told(self, event: Parked) -> None: ...

        def around(self, event: Doing, next: Next) -> None: ...

    events.on(Parked, Hears().told)
    events.on(Doing, Hears().around)
    with pytest.raises(TypeError, match="a listener of Doing takes the event and next"):
        events.on(Doing, Hears().told)  # type: ignore[call-overload]

    # An event is fired in a way of its class, and in no other.
    quiet = Events()
    for fire, event, said in (
        (quiet.emit, Who("R-1"), "Who is fired with serial or bail, not with emit"),
        (quiet.bail, Parked("R-1"), "Parked is fired with emit or parallel, not with bail"),
        (quiet.emit, Doing("R-1"), "Doing is fired with waterfall, not with emit"),
    ):
        with pytest.raises(TypeError, match=said):
            fire(event)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Doing is fired with waterfall, not with parallel"):
        await quiet.parallel(Doing("R-1"))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Parked is fired with emit or parallel, not with serial"):
        await quiet.serial(Parked("R-1"))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Parked is fired with emit or parallel, not with waterfall"):
        await quiet.waterfall(Parked("R-1"), lambda event: "done")  # type: ignore[arg-type]

    # A class that is none of the three, or two of them, is no event: nothing listens to it, and it is not fired.
    @dataclass(frozen=True)
    class Plain:
        turn: str

    class Both(Told, Asked[str]):
        pass

    with pytest.raises(TypeError, match="Plain is none of them"):
        events.on(Plain, one)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="Both is more than one of them"):
        events.on(Both, one)
    with pytest.raises(TypeError, match="an event is named by its class"):
        events.on(Parked("R-1"), one)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="Plain is none of them"):
        quiet.emit(Plain("R-1"))  # type: ignore[arg-type]

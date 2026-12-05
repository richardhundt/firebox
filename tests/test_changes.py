"""Services that come and go, and a group that is given a new set of plugins (``docs/kernel.md``, KERNEL-37 to KERNEL-39)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from kernel_plugins import Store

from firebox import Applied, Clash, Context, Entry, Kernel, NotDeclared, NotProvided, Plugin, PluginConfig, Provision, Status, State, plugins

TRACE: list[str] = []
"""What happened, in order."""

ACTIVE = Status(State.active)


class Labelled(PluginConfig):
    label: str = ""


class Database(Plugin):
    """Declares a store, and provides it after its ``mount``."""

    provides = (Store,)

    def __init__(self) -> None:
        super().__init__()
        self.store: Provision[Store] | None = None

    async def mount(self, ctx: Context) -> None:
        self.store = ctx.later(Store)
        TRACE.append(f"{ctx.name} mounted")


class Plain(Plugin):
    """Provides a store in its ``mount``, and keeps the provision."""

    provides = (Store,)

    def __init__(self) -> None:
        super().__init__()
        self.store: Provision[Store] | None = None

    async def mount(self, ctx: Context) -> None:
        self.store = ctx.provide(Store, Store("plain"))


class StoreOf(Plugin[Labelled]):
    """Provides a store that is named by its settings."""

    provides = (Store,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Store, Store(self.config.label))
        TRACE.append(f"{ctx.name} mounted as {self.config.label}")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Uses(Plugin):
    needs = (Store,)

    async def mount(self, ctx: Context) -> None:
        TRACE.append(f"{ctx.name} mounted on {ctx.get(Store).path}")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted from {ctx.get(Store).path}"))


class Named(Plugin[Labelled]):
    async def mount(self, ctx: Context) -> None:
        TRACE.append(f"{ctx.name} mounted as {self.config.label}")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Tunable(Plugin[Labelled]):
    """Takes new settings while it stays mounted."""

    async def mount(self, ctx: Context) -> None:
        TRACE.append(f"{ctx.name} mounted as {self.config.label}")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))

    async def reconfigure(self, config: Labelled) -> bool:
        TRACE.append(f"retuned from {self.config.label} to {config.label}")
        return True


class Idle(Plugin):
    """Has a task that runs until it is stopped."""

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            await ended.wait()

        ctx.spawn(run, stop=ended.set)


async def test_kernel_37_a_plugin_provides_and_withdraws_a_service_after_its_mount() -> None:
    TRACE.clear()
    database = Database()
    kernel = Kernel({"db": database, "uses": Uses(), "idle": Idle()})
    async with kernel:
        # The database said that its store comes later, so the start does not fail, and the plugin that needs the store waits.
        assert TRACE == ["db mounted"] and kernel.states()["uses"] == Status(State.inactive, (Store,))
        assert database.store is not None and not database.store.provided
        await database.store.provide(Store("first"))
        assert database.store.provided and kernel.states()["uses"] == ACTIVE and TRACE[-1] == "uses mounted on first"

        # Withdrawing unmounts the plugin first, while it can still read the store.  Then the store is gone.
        TRACE.clear()
        await database.store.withdraw()
        assert TRACE == ["uses unmounted from first"] and kernel.states()["uses"] == Status(State.inactive, (Store,))
        assert not database.store.provided
        with pytest.raises(NotProvided):
            kernel.get(Store)
        # Withdrawing again does nothing.  The service can come back, also through a factory.
        await database.store.withdraw()
        await database.store.provide(factory=lambda consumer: Store(f"for {consumer.name}"))
        assert TRACE[-1] == "uses mounted on for uses"

    # A service that was provided in ``mount`` is withdrawn and provided again in the same way.
    TRACE.clear()
    plain = Plain()
    async with Kernel({"store": plain, "uses": Uses(), "idle": Idle()}):
        assert plain.store is not None and plain.store.provided
        await plain.store.withdraw()
        await plain.store.provide(Store("again"))
        assert TRACE == ["uses mounted on plain", "uses unmounted from plain", "uses mounted on again"]

    # Only a declared service can come later.
    class Undeclared(Plugin):
        async def mount(self, ctx: Context) -> None:
            ctx.later(Store)

    async with Kernel({"bad": Undeclared()}) as kernel:
        error = kernel.states()["bad"].error
        assert isinstance(error, NotDeclared) and "'bad' provides Store and does not say that it provides it" in str(error)


async def test_kernel_38_a_group_is_given_a_new_set_of_plugins(tmp_path: Path) -> None:
    TRACE.clear()
    idle, uses = Idle(), Uses()
    kernel = Kernel({"store": StoreOf(Labelled(label="one")), "uses": uses, "a": Named(Labelled(label="a")), "idle": idle})
    async with kernel:
        TRACE.clear()
        applied = await kernel.apply({"store": StoreOf(Labelled(label="two")), "uses": Uses(), "b": Named(Labelled(label="b")), "idle": Idle()})
        assert applied == Applied(added=("b",), removed=("a",), replaced=("store",))
        # What goes is unmounted first, the plugin that depends on the replaced store with it; then what comes is mounted:
        # the plugins that need nothing in the order of the entries, and the dependent when its store is there.
        assert TRACE == ["a unmounted", "uses unmounted from one", "store unmounted", "store mounted as two", "b mounted as b", "uses mounted on two"]
        # A plugin of the same class with equal settings is left alone: the group keeps the object that it has.
        assert list(kernel.plugins) == ["store", "uses", "b", "idle"] and kernel.plugins["idle"] is idle and kernel.plugins["uses"] is uses
        assert all(status == ACTIVE for status in kernel.states().values())

        # Applying the same set again changes nothing.
        TRACE.clear()
        same = {"store": StoreOf(Labelled(label="two")), "uses": Uses(), "b": Named(Labelled(label="b")), "idle": Idle()}
        assert await kernel.apply(same) == Applied() and TRACE == []

        # A set that cannot work is refused before anything changes.
        with pytest.raises(Clash, match="'store' and 'second' both provide Store"):
            await kernel.apply({**same, "second": StoreOf(Labelled(label="three"))})
        assert TRACE == [] and list(kernel.plugins) == ["store", "uses", "b", "idle"]

    # Before the start, the new set is what the start mounts.
    TRACE.clear()
    kernel = Kernel({"a": Named(Labelled(label="a"))})
    assert await kernel.apply({"b": Named(Labelled(label="b"))}) == Applied(added=("b",), removed=("a",))
    async with kernel:
        assert TRACE == ["b mounted as b"]

    # A plugin that mounts a group takes the new plugins of its group in place, whether a changed entry is in the group's
    # settings, in a file that the group includes, or in a group inside it.
    trace = tmp_path / "trace.txt"
    trace.write_text("")

    def says(id: str, word: str) -> dict[str, object]:
        return {"id": id, "name": "kernel_plugins:SaysPlugin", "config": {"word": word, "file": str(trace)}}

    def written(file: str, *entries: dict[str, object]) -> None:
        (tmp_path / file).write_text(yaml.safe_dump(list(entries)), encoding="utf-8")

    def groups(word: str) -> dict[str, Plugin[Any]]:
        nested = {"id": "nested", "name": "group", "config": {"include": "deep.yml"}}
        return plugins([
            Entry(id="included", name="group", config={"include": "inner.yml"}),
            Entry(id="inline", name="group", config={"entries": [says("c", word)]}),
            Entry(id="outer", name="group", config={"entries": [nested]}),
        ])

    written("inner.yml", says("a", "one"), says("b", "one"))
    written("deep.yml", says("d", "one"))
    kernel = Kernel(groups("one"), root=tmp_path)
    async with kernel:
        assert await kernel.apply(groups("one")) == Applied()
        written("inner.yml", says("a", "two"), says("b", "one"))
        # Each group stays mounted and takes its new plugins in place: the one plugin that changed is replaced, and its
        # neighbour in the group is left alone.  The result names a plugin inside a group by its path.
        assert await kernel.apply(groups("one")) == Applied(replaced=("included/a",))
        assert await kernel.apply(groups("two")) == Applied(replaced=("inline/c",))
        written("deep.yml", says("d", "two"))
        assert await kernel.apply(groups("two")) == Applied(replaced=("outer/nested/d",))
        assert await kernel.apply(groups("two")) == Applied()
        # An entry that is added to a group, or taken out of it, is added and removed inside the group.
        written("inner.yml", says("a", "two"), says("e", "new"))
        assert await kernel.apply(groups("two")) == Applied(added=("included/e",), removed=("included/b",))
        assert trace.read_text().splitlines() == [
            "a says one", "b says one", "c says one", "d says one",
            "a unmounted", "a says two",
            "c unmounted", "c says two",
            "d unmounted", "d says two",
            "b unmounted", "e says new",
        ]
        assert all(status == ACTIVE for status in kernel.states().values())


async def test_kernel_39_a_plugin_takes_new_settings_in_place() -> None:
    TRACE.clear()
    tunable = Tunable(Labelled(label="old"))
    kernel = Kernel({"tunable": tunable, "named": Named(Labelled(label="old")), "idle": Idle()})
    async with kernel:
        TRACE.clear()
        applied = await kernel.apply({"tunable": Tunable(Labelled(label="new")), "named": Named(Labelled(label="new")), "idle": Idle()})
        # The plugin that can take settings in place stays mounted and has the new ones.  The other is replaced.
        assert applied == Applied(replaced=("named",), updated=("tunable",))
        assert TRACE == ["retuned from old to new", "named unmounted", "named mounted as new"]
        assert kernel.plugins["tunable"] is tunable and tunable.config.label == "new"

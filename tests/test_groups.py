"""Groups of plugins (``docs/kernel.md``, KERNEL-17 to KERNEL-21)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from kernel_plugins import EVENTS, Bell, Desk, Store

from firebox import Around, BadEntry, Clash, Context, Entry, Events, Group, GroupOf, Kernel, Next, NotDeclared, NotProvided, Plugin, State, Told, Unmet, plugins
from firebox.__main__ import main

TRACE: list[str] = []
"""What happened to the plugins below, in order, each by its name with its
group's."""


class HasStore(Plugin):
    """Provides a store that is named as the plugin is."""

    provides = (Store,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Store, Store(ctx.name))
        TRACE.append(f"{ctx.name} mounted")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class HasDesk(Plugin):
    """Provides a desk on the store that it is given."""

    needs = (Store,)
    provides = (Desk,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Desk, Desk(ctx.get(Store)))
        TRACE.append(f"{ctx.name} mounted on {ctx.get(Store).path}")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Works(Plugin):
    """Needs a desk, is told, and has a task that runs until it is asked
    to end."""

    needs = (Desk,)

    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()
        self.desk = ctx.get(Desk)

        async def run() -> None:
            TRACE.append(f"{ctx.name} runs")
            await ended.wait()
            TRACE.append(f"{ctx.name} ends")

        TRACE.append(f"{ctx.name} mounted")
        ctx.ready(lambda: TRACE.append(f"{ctx.name} told"))
        ctx.spawn(run, stop=ended.set)
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Owner(Plugin):
    """Mounts a group for each name that it is made with, and keeps its
    context so that a test mounts another while the kernel runs."""

    def __init__(self, groups: Mapping[str, Mapping[str, Plugin[Any]]], needs: tuple[type, ...] = ()) -> None:
        super().__init__()
        self.given = groups
        self.wanted = needs
        self.groups: dict[str, Group] = {}
        self.ctx: Context | None = None

    def needed(self, root: Path) -> tuple[type, ...]:
        return self.wanted

    async def mount(self, ctx: Context) -> None:
        self.ctx = ctx
        for name, inner in self.given.items():
            self.groups[name] = await ctx.group(inner, name=name, isolate=True)
        TRACE.append(f"{ctx.name} mounted")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


def tenant() -> dict[str, Plugin[Any]]:
    return {"works": Works(), "desk": HasDesk()}


async def test_kernel_17_a_plugin_mounts_a_group_under_itself_and_its_plugins_start_and_stop_with_the_rest() -> None:
    TRACE.clear()
    owner = Owner({"acme": tenant()}, needs=(Store,))
    kernel = Kernel({"tenants": owner, "store": HasStore(), "desk": HasDesk(), "works": Works()})
    # The owner says what its group needs from above, and is mounted after what provides it.
    assert kernel.order() == ["store", "tenants", "desk", "works"]
    async with kernel:
        await asyncio.sleep(0)
        # The plugins of the group are mounted in the order of what they need, with the owner; each is named with its group.
        # A plugin is mounted when its services are there: the owner and the desk of the top side by side, once the store is mounted,
        # and the plugins of the group inside the owner's mount.  The owner is mounted when its group is.
        assert TRACE[:6] == ["store mounted", "desk mounted on store", "acme/desk mounted on store", "works mounted", "acme/works mounted", "tenants mounted"]
        # Everybody is told when everybody is mounted, in the order of mounting, and then the tasks begin.
        assert TRACE[6:] == ["works told", "acme/works told", "works runs", "acme/works runs"]
        group = owner.groups["acme"]
        assert kernel.groups() == [group] and (group.name, group.above, group.started) == ("acme", kernel, True)
        # A need is met in the group, or else above: the group's desk is its own, on the store of the top.
        assert group.get(Desk) is not kernel.get(Desk) and group.get(Desk).store is kernel.get(Store) and group.get(Store) is kernel.get(Store)
        inner = group.plugins["works"]
        assert isinstance(inner, Works) and inner.desk is group.get(Desk)
        TRACE.clear()
    # Stopping: each task has ended before any plugin is unmounted, the group's too; then the group goes with its owner.
    ends = [index for index, line in enumerate(TRACE) if line.endswith(" ends")]
    unmounts = [index for index, line in enumerate(TRACE) if line.endswith(" unmounted")]
    assert sorted(TRACE[index] for index in ends) == ["acme/works ends", "works ends"] and max(ends) < min(unmounts)
    assert TRACE.index("acme/desk unmounted") < TRACE.index("store unmounted") and TRACE[-1] == "store unmounted"
    assert kernel.groups() == [] and group.started is False
    with pytest.raises(NotProvided):
        group.get(Desk)
    # Started again, the owner mounts a group again.
    async with kernel:
        assert len(kernel.groups()) == 1 and kernel.groups()[0] is not group

    # ``run`` waits on the tasks of the groups too: a kernel whose one task is in a group runs until that task ends.
    class Once(Plugin):
        async def mount(self, ctx: Context) -> None:
            async def run() -> None:
                TRACE.append(f"{ctx.name} ran")

            ctx.spawn(run)

    TRACE.clear()
    async with asyncio.timeout(5):
        await Kernel({"tenants": Owner({"acme": {"once": Once()}})}).run()
    assert "acme/once ran" in TRACE


async def test_kernel_18_what_a_group_provides_is_its_own(caplog: pytest.LogCaptureFixture) -> None:
    TRACE.clear()
    owner = Owner({"acme": {"store": HasStore(), "desk": HasDesk()}, "globex": {"desk": HasDesk(), "store": HasStore()}})
    with caplog.at_level(logging.INFO, logger="firebox.kernel"):
        async with Kernel({"tenants": owner, "store": HasStore(), "desk": HasDesk()}) as kernel:
            acme, globex = owner.groups["acme"], owner.groups["globex"]
            # Two groups side by side each provide a store and a desk, with no clash, and each plugin is given its own group's.
            assert (acme.get(Store).path, globex.get(Store).path, kernel.get(Store).path) == ("acme/store", "globex/store", "store")
            assert acme.get(Desk).store is acme.get(Store) and globex.get(Desk).store is globex.get(Store) and kernel.get(Desk).store is kernel.get(Store)
            # Each group has its own store and desk in place of the ones above, whichever was mounted first, and that is said.
            assert sorted(record.getMessage() for record in caplog.records) == [
                "'acme/desk' provides Desk in a realm of its own",
                "'acme/store' provides Store in a realm of its own",
                "'globex/desk' provides Desk in a realm of its own",
                "'globex/store' provides Store in a realm of its own",
            ]
    # A group that provides what is provided above has its own in place of that one, and that is said.
    caplog.clear()
    shadowing = Owner({"acme": {"store": HasStore(), "desk": HasDesk()}}, needs=(Store,))
    with caplog.at_level(logging.INFO, logger="firebox.kernel"):
        async with Kernel({"store": HasStore(), "tenants": shadowing, "desk": HasDesk()}) as kernel:
            assert shadowing.groups["acme"].get(Desk).store.path == "acme/store" and kernel.get(Desk).store.path == "store"
    assert [record.getMessage() for record in caplog.records] == [
        "'acme/store' provides Store in a realm of its own",
        "'acme/desk' provides Desk in a realm of its own",
    ]

    # Two plugins of one group that provide one service clash, as at the top.  The group is built in its owner's mount,
    # so the mount raises, and the owner is failed with the clash.
    async with Kernel({"tenants": Owner({"acme": {"a": HasStore(), "b": HasStore()}})}) as clashing:
        error = clashing.states()["tenants"].error
        assert isinstance(error, Clash) and str(error) == "'acme/a' and 'acme/b' both provide Store" and clashing.groups() == []
    # A need that neither the group nor a group above provides: the plugin of the group waits, and the rest is mounted.
    TRACE.clear()

    class NeedsBell(Plugin):
        needs = (Bell,)

    failing = Kernel({"store": HasStore(), "tenants": Owner({"acme": {"x": NeedsBell()}}, needs=(Store,))})
    async with failing:
        (group,) = failing.groups()
        assert {id: status.state for id, status in group.states().items()} == {"x": State.inactive} and group.states()["x"].waits == (Bell,)
        assert all(status.state is State.active for status in failing.states().values())
    with pytest.raises(Unmet, match="'acme/bell' needs Bell, and no plugin provides it"):
        Group({"bell": NeedsBell()}, above=failing, name="acme").order()
    # A plugin of a group waits for a service that a plugin above provides later, and is mounted once the service is there (KERNEL-22).
    TRACE.clear()
    waiting = Owner({"acme": {"desk": HasDesk()}})
    async with Kernel({"tenants": waiting, "store": HasStore()}):
        assert waiting.groups["acme"].get(Desk).store.path == "store"
    assert TRACE[:3] == ["tenants mounted", "store mounted", "acme/desk mounted on store"]

    # A plugin of a group is held to what it says, by its name with the group's.
    class Takes(Plugin):
        async def mount(self, ctx: Context) -> None:
            ctx.get(Store)

    taking = Owner({"acme": {"takes": Takes()}}, needs=(Store,))
    async with Kernel({"store": HasStore(), "tenants": taking}):
        error = taking.groups["acme"].states()["takes"].error
        assert isinstance(error, NotDeclared) and "'acme/takes' asks for Store and does not say that it needs it" in str(error)


async def test_kernel_19_a_group_is_mounted_and_stopped_while_the_kernel_runs() -> None:
    TRACE.clear()
    owner = Owner({})
    async with Kernel({"store": HasStore(), "desk": HasDesk(), "works": Works(), "tenants": owner}) as kernel:
        await asyncio.sleep(0)
        assert owner.ctx is not None and kernel.started
        TRACE.clear()
        # Under a group that runs, a new group is told and begins at once.
        late = await owner.ctx.group({"works": Works(), "desk": HasDesk(), "store": HasStore()}, name="late", isolate=True)
        await asyncio.sleep(0)
        assert TRACE == ["late/store mounted", "late/desk mounted on late/store", "late/works mounted", "late/works told", "late/works runs"]
        assert late.started and kernel.groups() == [late] and late in kernel.groups()
        # A plugin of it mounts a group of its own, below it.
        inner_owner = Owner({"eu": {"desk": HasDesk()}}, needs=(Store,))
        deeper = await owner.ctx.group({"tenants": inner_owner}, name="deep", isolate=True)
        assert inner_owner.groups["eu"].name == "deep/eu" and inner_owner.groups["eu"].get(Desk).store.path == "store" and deeper.groups() == [inner_owner.groups["eu"]]
        await deeper.stop()
        # It is stopped by itself: its task ends, its plugins are unmounted, and nothing else is touched.
        TRACE.clear()
        await late.stop()
        assert TRACE == ["late/works ends", "late/works unmounted", "late/desk unmounted", "late/store unmounted"]
        assert kernel.groups() == [] and not late.started and kernel.started and "works ends" not in TRACE
        await late.stop()

        # A plugin of a group whose mount fails is failed, as at the top; the rest of the group is mounted, and the kernel runs on.
        class Breaks(Plugin):
            needs = (Desk,)

            async def mount(self, ctx: Context) -> None:
                raise OSError("no")

        TRACE.clear()
        bad = await owner.ctx.group({"desk": HasDesk(), "breaks": Breaks()}, name="bad", isolate=True)
        # The group is mounted with the plugin that could be: the other is failed, with its error.
        assert TRACE == ["bad/desk mounted on store"] and kernel.groups() == [bad] and kernel.started
        assert bad.states()["desk"].state is State.active and isinstance(bad.states()["breaks"].error, OSError)
        await bad.stop()
        TRACE.clear()
    assert TRACE[0] == "works ends"


@dataclass(frozen=True)
class Said(Told):
    what: str


@dataclass(frozen=True)
class Doing(Around[str]):
    what: str


async def test_kernel_20_an_event_is_heard_along_its_line_and_never_across() -> None:
    heard: list[str] = []

    class Hears(Plugin):
        async def mount(self, ctx: Context) -> None:
            self.events = ctx.events
            ctx.on(Said, lambda said: heard.append(f"{ctx.name} {said.what}"))

            async def around(doing: Doing, next: Next) -> str:
                return f"{ctx.name}({await next()})"

            ctx.on(Doing, around)

    top, acme, eu, globex = Hears(), Hears(), Hears(), Hears()
    owner = Owner({"acme": {"hears": acme, "more": Owner({"eu": {"hears": eu}})}, "globex": {"hears": globex}})
    async with Kernel({"hears": top, "tenants": owner}):
        # Fired in a group: heard there, above it and below it, the topmost first; not in the group beside it.
        await acme.events.parallel(Said("in acme"))
        assert heard == ["hears in acme", "acme/hears in acme", "acme/eu/hears in acme"]
        heard.clear()
        await eu.events.parallel(Said("in eu"))
        assert heard == ["hears in eu", "acme/hears in eu", "acme/eu/hears in eu"]
        heard.clear()
        await globex.events.parallel(Said("in globex"))
        assert heard == ["hears in globex", "globex/hears in globex"]
        # Fired at the top: heard by all.
        heard.clear()
        top.events.emit(Said("at the top"))
        assert heard == ["hears at the top", "acme/hears at the top", "acme/eu/hears at the top", "globex/hears at the top"]
        # A waterfall: the topmost listener is outermost.
        assert await acme.events.waterfall(Doing("it"), lambda doing: "done") == "hears(acme/hears(acme/eu/hears(done)))"
        assert await globex.events.waterfall(Doing("it"), lambda doing: "done") == "hears(globex/hears(done))"
        # A group that is stopped hears no more, and what is fired with its events is not heard above.
        heard.clear()
        await owner.groups["globex"].stop()
        top.events.emit(Said("after"))
        globex.events.emit(Said("alone"))
        assert heard == ["hears after", "acme/hears after", "acme/eu/hears after"]

    # The same of events alone: one is put below another, and leaves it.
    above, below, beside = Events(), Events(), Events()
    below.join(above)
    beside.join(above)
    below.on(Said, lambda said: heard.append("below"))
    beside.on(Said, lambda said: heard.append("beside"))
    above.on(Said, lambda said: heard.append("above"))
    heard.clear()
    below.emit(Said("x"))
    assert heard == ["above", "below"] and Events(above).above is above
    below.leave()
    heard.clear()
    above.emit(Said("x"))
    below.emit(Said("x"))
    assert heard == ["above", "beside", "below"]


def test_kernel_21_the_plugin_group_mounts_a_list_of_entries_with_services_of_their_own(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "tenant.yml").write_text(
        yaml.safe_dump([{"id": "store", "name": "kernel_plugins:StorePlugin", "config": {"path": "data.db", "tags": ["a"]}}, {"id": "desk", "name": "kernel_plugins:DeskPlugin"}]),
        encoding="utf-8",
    )
    entries = [
        # Written once in a file, and each group says what is its own: its directory, and a setting laid over.
        {"id": "acme", "name": "group", "isolate": True, "config": {"include": "tenant.yml", "root": "tenants/acme"}},
        {"id": "globex", "name": "group", "isolate": True, "config": {"include": "tenant.yml", "root": "tenants/globex", "entries": [{"id": "store", "config": {"path": "other.db"}}]}},
        # Entries of its own, which need the store of the top: the group is mounted after it, though it is listed before.
        {"id": "shared", "name": "group", "config": {"entries": [{"id": "desk", "name": "kernel_plugins:DeskPlugin"}]}},
        {"id": "store", "name": "kernel_plugins:StorePlugin", "config": {"path": "top.db"}},
    ]
    (tmp_path / "firebox.yml").write_text(yaml.safe_dump(entries), encoding="utf-8")

    async def run() -> None:
        EVENTS.clear()
        made = plugins([Entry.model_validate(one) for one in entries])
        acme, globex, shared = made["acme"], made["globex"], made["shared"]
        assert isinstance(acme, GroupOf) and isinstance(globex, GroupOf) and isinstance(shared, GroupOf) and acme.group is None
        kernel = Kernel(made, root=tmp_path)
        # A group needs nothing itself: each of its plugins waits for its own services.
        assert kernel.order() == ["acme", "globex", "shared", "store"]
        assert shared.needed(tmp_path) == () and acme.needed(tmp_path) == ()
        async with kernel:
            assert acme.group is not None and globex.group is not None and shared.group is not None
            assert (acme.group.name, acme.group.root) == ("acme", tmp_path / "tenants/acme")
            # A path in the settings of an entry is taken from the group's own directory.
            assert acme.group.get(Store).path == str(tmp_path / "tenants/acme/data.db")
            assert globex.group.get(Store).path == str(tmp_path / "tenants/globex/other.db")
            assert acme.group.get(Desk).store is acme.group.get(Store)
            # A group with no directory of its own has the one above, and its desk the store of the top.
            assert shared.group.root == tmp_path and shared.group.get(Desk).store is kernel.get(Store) and kernel.get(Store).path == str(tmp_path / "top.db")
            # That group isolates nothing, so its desk is the desk of the whole kernel.  The other two groups keep theirs to themselves.
            assert kernel.get(Desk) is shared.group.get(Desk) and acme.group.get(Desk) is not kernel.get(Desk)
            assert kernel.groups() == [acme.group, globex.group, shared.group]
        assert acme.group is None and kernel.groups() == []

    asyncio.run(run())
    # ``plan`` shows the entries of each group under it, each by its id with the group's.
    assert main(["plan", str(tmp_path / "firebox.yml")]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "acme: GroupOf, needs nothing, provides nothing",
        "    include: tenant.yml",
        "    root: tenants/acme",
        "    isolate: every service that its group provides",
        "acme/store: StorePlugin, needs nothing, provides Store",
        "    path: data.db",
        "    cache: {}",
        "    tags:",
        "    - a",
        "acme/desk: DeskPlugin, needs Store, provides Desk",
        "globex: GroupOf, needs nothing, provides nothing",
        "    include: tenant.yml",
        "    root: tenants/globex",
        "    isolate: every service that its group provides",
        "globex/store: StorePlugin, needs nothing, provides Store",
        "    path: other.db",
        "    cache: {}",
        "    tags:",
        "    - a",
        "globex/desk: DeskPlugin, needs Store, provides Desk",
        "shared: GroupOf, needs nothing, provides nothing",
        "shared/desk: DeskPlugin, needs Store, provides Desk",
        "store: StorePlugin, needs nothing, provides Store",
        "    path: top.db",
        "    cache: {}",
        "    tags: []",
    ]

    # A clash is found before the kernel mounts anything, at any depth.  A group does not hide what its plugins provide:
    # a store inside two groups clashes with the store of the top.
    EVENTS.clear()
    twice = [{"id": one, "name": "kernel_plugins:StorePlugin"} for one in ("a", "b")]

    def nested(**inner: Any) -> Kernel:
        entries = [Entry(id="first", name="kernel_plugins:StorePlugin"), Entry(id="outer", name="group", config={"entries": [{"id": "inner", "name": "group", "config": {"entries": twice}, **inner}]})]
        return Kernel(plugins(entries), root=tmp_path)

    with pytest.raises(Clash, match="'first' and 'outer/inner/a' both provide Store"):
        asyncio.run(nested().start())
    # With a realm of its own, the inner group does not clash with the top, and its two stores clash with each other.
    with pytest.raises(Clash, match="'outer/inner/a' and 'outer/inner/b' both provide Store"):
        asyncio.run(nested(isolate=True).start())
    assert EVENTS == []
    # An entry of a group that is wrong starts nothing: it is said when the order is found.
    wrong = plugins([Entry(id="acme", name="group", config={"entries": [{"id": "store", "name": "kernel_plugins:StorePlugin", "config": {"colour": "red"}}]})])
    with pytest.raises(BadEntry, match="the settings of 'store' .* do not fit"):
        Kernel(wrong, root=tmp_path).order()
    with pytest.raises(BadEntry, match="the settings of 'acme' .* do not fit"):
        plugins([Entry(id="acme", name="group", config={"entries": "all of them"})])

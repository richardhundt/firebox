"""A realm for each service (``docs/kernel.md``, KERNEL-46)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

import pytest
from kernel_plugins import Desk, Store

from firebox import Applied, Clash, Context, Group, Kernel, NotProvided, Plugin, State, Status

TRACE: list[str] = []
"""What happened, in order."""

ACTIVE = Status(State.active)
WAITS = Status(State.inactive, (Store,))


class HasStore(Plugin):
    provides = (Store,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Store, Store(ctx.name))


class HasDesk(Plugin):
    needs = (Store,)
    provides = (Desk,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(Desk, Desk(ctx.get(Store)))


class Uses(Plugin):
    needs = (Store,)

    def __init__(self) -> None:
        super().__init__()
        self.store: Store | None = None

    async def mount(self, ctx: Context) -> None:
        self.store = ctx.get(Store)
        TRACE.append(f"{ctx.name} mounted on {self.store.path}")
        ctx.defer(lambda: TRACE.append(f"{ctx.name} unmounted"))


class Owner(Plugin):
    """Mounts one group, with the realms that it is made with; with none, with those of its entry."""

    def __init__(self, inner: Mapping[str, Plugin[Any]], isolate: Mapping[type, bool | str] | bool | None = None) -> None:
        super().__init__()
        self.inner, self.given = inner, isolate
        self.group: Group | None = None

    async def mount(self, ctx: Context) -> None:
        self.group = await ctx.group(self.inner, name=ctx.id, isolate=self.given)


class Idle(Plugin):
    async def mount(self, ctx: Context) -> None:
        ended = asyncio.Event()

        async def run() -> None:
            await ended.wait()

        ctx.spawn(run, stop=ended.set)


async def test_kernel_46_a_service_is_shared_by_the_whole_kernel_unless_an_entry_gives_it_a_realm(caplog: pytest.LogCaptureFixture) -> None:
    # By default a group hides nothing: what a plugin of a group provides, a plugin of the top and of another group reads.
    TRACE.clear()
    top, beside = Uses(), Uses()
    provider = Owner({"store": HasStore()})
    kernel = Kernel({"acme": provider, "uses": top, "globex": Owner({"uses": beside}), "idle": Idle()})
    async with kernel:
        assert provider.group is not None and kernel.get(Store) is provider.group.get(Store) and kernel.get(Store).path == "acme/store"
        assert top.store is kernel.get(Store) and beside.store is kernel.get(Store)
        # So a second provider of the service anywhere in the kernel is a clash.
        with pytest.raises(Clash, match="'second' and 'acme/store' both provide Store"):
            await kernel.add("second", HasStore())
        clashing = await kernel.add("third", Owner({"store": HasStore()}))
        assert isinstance(clashing.error, Clash) and str(clashing.error) == "'third/store' and 'acme/store' both provide Store"

    # ``True`` for a service gives the entry a realm of its own for it.  A group with such a realm keeps the service to
    # itself and to the groups below it, and other services stay shared.
    private = Owner({"store": HasStore(), "desk": HasDesk(), "uses": Uses()}, isolate={Store: True})
    outside = Uses()
    with caplog.at_level(logging.INFO, logger="firebox.kernel"):
        async with Kernel({"acme": private, "uses": outside, "idle": Idle()}) as kernel:
            assert private.group is not None and private.group.get(Store).path == "acme/store" and private.group.states()["uses"] == ACTIVE
            assert kernel.states()["uses"] == WAITS and not kernel.has(Store)
            with pytest.raises(NotProvided):
                kernel.get(Store)
            # The desk is not isolated: the top has the group's desk, which is over the group's own store.
            assert kernel.get(Desk).store is private.group.get(Store)
            # A store at the top is another one, and no clash: the plugin of the top is mounted on it, and the group keeps its own.
            assert await kernel.add("store", HasStore()) == ACTIVE and outside.store is kernel.get(Store) and kernel.get(Store).path == "store"
            assert private.group.get(Store).path == "acme/store"
    assert [record.getMessage() for record in caplog.records if "provides" in record.getMessage()] == ["'acme/store' provides Store in a realm of its own"]

    # A name for a service gives the realm of that name, which every entry that names it shares, wherever it is.
    eu_store, eu_uses, us_uses, plain = HasStore(), Uses(), Uses(), Uses()
    eu_store.isolate = {Store: "eu"}
    async with Kernel({"acme": Owner({"store": eu_store}), "globex": Owner({"uses": eu_uses}, isolate={Store: "eu"}), "initech": Owner({"uses": us_uses}, isolate={Store: "us"}), "uses": plain, "idle": Idle()}) as kernel:
        assert eu_uses.store is not None and eu_uses.store.path == "acme/store"
        # A group of another realm, and the top, do not see it.
        assert us_uses.store is None and plain.store is None and kernel.states()["uses"] == WAITS

    # A plugin that is no group has realms of its own entry too.
    hidden, seeker = HasStore(), Uses()
    hidden.isolate = {Store: True}
    async with Kernel({"store": hidden, "uses": seeker, "idle": Idle()}) as kernel:
        assert kernel.states() == {"store": ACTIVE, "uses": WAITS, "idle": ACTIVE}
        # ``apply`` replaces a plugin whose realms changed, and the plugins that read the service follow.
        TRACE.clear()
        opened = HasStore()
        applied = await kernel.apply({"store": opened, "uses": seeker, "idle": kernel.plugins["idle"]})
        assert applied == Applied(replaced=("store",)) and kernel.states()["uses"] == ACTIVE and TRACE == ["uses mounted on store"]

    # ``True`` in place of a mapping gives every service that a plugin of the group provides a realm of the group's own.
    one, two = Owner({"store": HasStore(), "uses": Uses()}, isolate=True), Owner({"store": HasStore(), "uses": Uses()}, isolate=True)
    async with Kernel({"acme": one, "globex": two, "idle": Idle()}) as kernel:
        assert one.group is not None and two.group is not None
        assert (one.group.get(Store).path, two.group.get(Store).path) == ("acme/store", "globex/store") and not kernel.has(Store)

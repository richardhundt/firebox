"""Hot module replacement (``docs/kernel.md``, HMR-1 to HMR-9).

Each test writes a small package into a temporary directory, mounts its
plugins, rewrites a source file, and asks the reloader to load it again."""

from __future__ import annotations

import asyncio
import itertools
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import hmr_trace
import pytest
from hmr_trace import TRACE

from firebox import Clash, Entry, Kernel, ModulesReloaded, Reloaded, Reloader, ReloadFailed, ReloadRefused, RestartNeeded, State, Status, plugins

ACTIVE = Status(State.active)
NUMBER = itertools.count(1)

STORES = """
    class Store:
        def __init__(self, label: str) -> None:
            self.label = label
"""

SQLITE = """
    from firebox import Context, Plugin
    from hmr_trace import TRACE
    from .stores import Store

    class SqliteStore(Plugin):
        provides = (Store,)

        async def mount(self, ctx: Context) -> None:
            ctx.provide(Store, Store("sqlite"))
            TRACE.append("store mounted")
            ctx.defer(lambda: TRACE.append("store unmounted"))
"""

WEB = """
    from firebox import Context, Plugin, PluginConfig
    from hmr_trace import TRACE
    from {pkg} import util
    from {pkg}.stores import Store

    class WebConfig(PluginConfig):
        port: int = 80
        {setting}

    class Web(Plugin[WebConfig]):
        needs = (Store,)

        async def mount(self, ctx: Context) -> None:
            TRACE.append(util.plain(f"web {version} on {{ctx.get(Store).label}} port {{self.config.port}}"))
            ctx.defer(lambda: TRACE.append("web unmounted"))
"""

MAIL = """
    from firebox import Context, Plugin
    from hmr_trace import TRACE
    from . import util
    {imports}

    class Mail(Plugin):
        {provides}

        async def mount(self, ctx: Context) -> None:
            {provide}
            TRACE.append(util.plain("mail mounted"))
            ctx.defer(lambda: TRACE.append("mail unmounted"))
"""

UTIL = """
    def plain(text: str) -> str:
        return text
"""

REPORT = """
    import {pkg}.stores

    def late() -> object:
        from . import util
        return util
"""


class Shop:
    """A package of plugins in a directory of its own, which a test rewrites."""

    def __init__(self, src: Path) -> None:
        self.src = src
        self.pkg = f"hmrshop{next(NUMBER)}"
        (src / self.pkg).mkdir(parents=True)
        self.write("__init__", "")
        self.write("stores", STORES)
        self.write("sqlite", SQLITE)
        self.write("util", UTIL)
        self.write("report", REPORT)
        self.web("v1")
        self.mail()

    def write(self, module: str, source: str, **values: str) -> Path:
        path = self.src / self.pkg / f"{module}.py"
        path.write_text(textwrap.dedent(source).format(pkg=self.pkg, **values) if values or "{pkg}" in source else textwrap.dedent(source))
        return path

    def web(self, version: str, setting: str = "") -> Path:
        return self.write("web", WEB, version=version, setting=setting)

    def mail(self, *, provides_store: bool = False) -> Path:
        if not provides_store:
            return self.write("mail", MAIL, imports="", provides="", provide="")
        return self.write("mail", MAIL, imports="from .stores import Store", provides="provides = (Store,)", provide='ctx.provide(Store, Store("mail"))')

    def name(self, module: str) -> str:
        return f"{self.pkg}.{module}"

    def module(self, module: str) -> ModuleType:
        __import__(self.name(module))
        return sys.modules[self.name(module)]

    def three(self) -> dict[str, Any]:
        """The plugins of the package, made from the modules as they are loaded now."""
        return {"store": self.module("sqlite").SqliteStore(), "web": self.module("web").Web(), "mail": self.module("mail").Mail()}


@pytest.fixture
def shop(tmp_path: Path) -> Iterator[Shop]:
    src = tmp_path / "src"
    made = Shop(src)
    sys.path.insert(0, str(src))
    TRACE.clear()
    try:
        yield made
    finally:
        sys.path.remove(str(src))
        for name in [name for name in sys.modules if name == made.pkg or name.startswith(made.pkg + ".")]:
            del sys.modules[name]


def reloader_of(kernel: Kernel, shop: Shop, externals: tuple[str, ...] = ()) -> Reloader:
    return Reloader(kernel, roots=[shop.src], externals=externals)


async def test_hmr_1_the_imports_of_a_module_are_read_from_its_source(shop: Shop) -> None:
    for module in ("sqlite", "web", "mail", "report"):
        shop.module(module)
    reloader = reloader_of(Kernel({}), shop)
    # A relative import, an absolute one, a module that is taken from its package, and one inside a function.
    assert shop.name("stores") in reloader.imports(shop.name("sqlite"))
    assert {shop.pkg, shop.name("util"), shop.name("stores")} <= reloader.imports(shop.name("web"))
    assert {shop.pkg, shop.name("stores"), shop.name("util")} <= reloader.imports(shop.name("report"))
    assert reloader.imports(shop.name("stores")) == set()
    # A module is external when it is not under a root: firebox, the standard library, and a module of the tests.
    for name in ("firebox.kernel", "json", "hmr_trace", "__main__"):
        assert reloader.external(name)
    assert not reloader.external(shop.name("web"))
    assert reloader_of(Kernel({}), shop, externals=(shop.name("web"),)).external(shop.name("web"))


async def test_hmr_2_a_changed_module_and_every_module_that_imports_it_are_loaded_again(shop: Shop) -> None:
    for module in ("sqlite", "web", "mail", "report"):
        shop.module(module)
    reloader = reloader_of(Kernel({}), shop)
    # ``web`` is imported by nobody.
    assert reloader.accepted({shop.name("web")}) == {shop.name("web")}
    # ``stores`` is imported by three modules, and not by ``mail`` or ``util``.
    assert reloader.accepted({shop.name("stores")}) == {shop.name(module) for module in ("stores", "sqlite", "web", "report")}
    # A module that imports ``util`` shares it with the others; ``stores`` does not import it.
    assert reloader.accepted({shop.name("util")}) == {shop.name(module) for module in ("util", "web", "mail", "report")}
    # An external module is never loaded again.
    assert reloader.accepted({"hmr_trace"}) == set()


async def test_hmr_3_a_plugin_is_stale_when_it_names_a_module_that_is_loaded_again(shop: Shop) -> None:
    store = shop.module("stores").Store
    entries = [
        Entry(id="store", name=f"{shop.pkg}.sqlite:SqliteStore"),
        Entry(id="web", name=f"{shop.pkg}.web:Web"),
        Entry(id="mail", name=f"{shop.pkg}.mail:Mail"),
        # A group whose entry names the service type as text, with a plugin of its own that needs the type.
        Entry(id="acme", name="group", intercept={f"{shop.pkg}.stores:Store": {"pool": 2}}, config={"entries": [{"id": "web", "name": f"{shop.pkg}.web:Web"}]}),
    ]
    async with Kernel(plugins(entries)) as kernel:
        reloader = reloader_of(kernel, shop)
        assert store in kernel.plugins["acme"].intercept
        # Only the plugins of the changed module: at the top, and in the group.
        assert [one.path for one in reloader.stale(reloader.accepted({shop.name("web")}))] == ["web", "acme/web"]
        # ``mail`` shares ``util`` with ``web``, and is not stale when ``stores`` changes.  The group's entry is
        # stale, since it names the type, and the plugin inside it is left to the new owner.
        assert [one.path for one in reloader.stale(reloader.accepted({shop.name("stores")}))] == ["store", "web", "acme"]


async def test_hmr_4_a_reload_replaces_the_stale_plugins_and_no_other(shop: Shop) -> None:
    async with Kernel(shop.three()) as kernel:
        reloader = reloader_of(kernel, shop)
        heard: list[ModulesReloaded] = []
        kernel.events.on(ModulesReloaded, heard.append)
        store, mail, old_web = kernel.plugins["store"], kernel.plugins["mail"], type(kernel.plugins["web"])
        assert sorted(TRACE) == ["mail mounted", "store mounted", "web v1 on sqlite port 80"]
        TRACE.clear()

        done = await reloader.reload([shop.web("v2")])

        assert done == Reloaded(modules=(shop.name("web"),), plugins=("web",))
        assert heard == [ModulesReloaded((shop.name("web"),), ("web",))]
        assert TRACE == ["web unmounted", "web v2 on sqlite port 80"]
        assert kernel.plugins["store"] is store and kernel.plugins["mail"] is mail
        assert type(kernel.plugins["web"]) is shop.module("web").Web is not old_web
        TRACE.clear()

        # The service type changes: its provider and its consumer are replaced together, and find each other.
        old_store = shop.module("stores").Store
        done = await reloader.reload([shop.write("stores", STORES + "\n    VERSION = 2\n")])

        assert done.plugins == ("store", "web") and shop.name("stores") in done.modules
        assert shop.module("stores").Store is not old_store
        assert TRACE[-1] == "web v2 on sqlite port 80" and "mail unmounted" not in TRACE
        assert kernel.states() == {"store": ACTIVE, "web": ACTIVE, "mail": ACTIVE}
        assert kernel.plugins["mail"] is mail


async def test_hmr_5_code_that_cannot_be_loaded_changes_nothing(shop: Shop) -> None:
    made = shop.three()
    made["web"] = shop.module("web").Web(shop.module("web").WebConfig(port=8080))
    async with Kernel(made) as kernel:
        reloader = reloader_of(kernel, shop)
        refused: list[ReloadRefused] = []
        kernel.events.on(ReloadRefused, refused.append)
        web, module = kernel.plugins["web"], shop.module("web")
        TRACE.clear()

        # A syntax error.
        with pytest.raises(ReloadFailed, match="SyntaxError"):
            await reloader.reload([shop.write("web", "class Web(:\n")])
        assert TRACE == [] and kernel.plugins["web"] is web and sys.modules[shop.name("web")] is module
        assert len(refused) == 1 and isinstance(refused[0].error.__cause__, SyntaxError)

        # Settings that the new ``Config`` refuses.
        with pytest.raises(ReloadFailed, match="ValidationError"):
            await reloader.reload([shop.web("v2", setting="host: str")])
        assert TRACE == [] and kernel.plugins["web"] is web and sys.modules[shop.name("web")] is module
        assert kernel.states()["web"] == ACTIVE

        # The next save is applied, with the old settings.
        done = await reloader.reload([shop.web("v3")])
        assert done.plugins == ("web",) and TRACE == ["web unmounted", "web v3 on sqlite port 8080"]


async def test_hmr_6_a_swap_that_raises_is_undone(shop: Shop) -> None:
    async with Kernel(shop.three()) as kernel:
        reloader = reloader_of(kernel, shop)
        web, mail = kernel.plugins["web"], kernel.plugins["mail"]
        modules = {name: shop.module(name) for name in ("web", "mail")}
        TRACE.clear()

        # ``web`` is swapped first.  The new ``mail`` provides ``Store``, which ``store`` provides: a ``Clash``.
        with pytest.raises(ReloadFailed, match="Clash") as raised:
            await reloader.reload([shop.web("v2"), shop.mail(provides_store=True)])

        assert isinstance(raised.value.__cause__, Clash)
        assert TRACE == ["web unmounted", "web v2 on sqlite port 80", "web unmounted", "web v1 on sqlite port 80"]
        assert kernel.plugins["web"] is web and kernel.plugins["mail"] is mail
        assert all(sys.modules[shop.name(name)] is module for name, module in modules.items())
        assert kernel.states() == {"store": ACTIVE, "web": ACTIVE, "mail": ACTIVE}


async def test_hmr_7_a_plugin_of_a_group_is_replaced_in_its_group(shop: Shop) -> None:
    entries = [
        Entry(id="store", name=f"{shop.pkg}.sqlite:SqliteStore"),
        Entry(id="acme", name="group", config={"entries": [{"id": "web", "name": f"{shop.pkg}.web:Web"}, {"id": "mail", "name": f"{shop.pkg}.mail:Mail"}]}),
    ]
    async with Kernel(plugins(entries)) as kernel:
        reloader = reloader_of(kernel, shop)
        acme = kernel.plugins["acme"]
        TRACE.clear()

        done = await reloader.reload([shop.web("v2")])

        # The plugin is replaced inside the group, and the group's entry stays mounted.
        assert done.plugins == ("acme/web",) and kernel.plugins["acme"] is acme
        assert TRACE == ["web unmounted", "web v2 on sqlite port 80"]
        TRACE.clear()

        # When the group's entry is mounted again, it mounts the new plugin.
        await kernel.replace("acme", acme)
        assert "web v2 on sqlite port 80" in TRACE and "web v1 on sqlite port 80" not in TRACE


async def test_hmr_7_a_stale_owner_makes_its_group_again(shop: Shop) -> None:
    entries = [
        Entry(id="store", name=f"{shop.pkg}.sqlite:SqliteStore"),
        Entry(id="acme", name="group", intercept={f"{shop.pkg}.stores:Store": {"pool": 2}}, config={"entries": [{"id": "web", "name": f"{shop.pkg}.web:Web"}]}),
    ]
    async with Kernel(plugins(entries)) as kernel:
        reloader = reloader_of(kernel, shop)
        TRACE.clear()

        done = await reloader.reload([shop.write("stores", STORES + "\n    VERSION = 2\n")])

        # The entry of the group names the type, so it is made again, with the new type and its plugins.
        assert done.plugins == ("store", "acme")
        assert list(kernel.plugins["acme"].intercept) == [shop.module("stores").Store]
        assert TRACE.count("web v1 on sqlite port 80") == 1 and TRACE[-1] == "web v1 on sqlite port 80"
        assert kernel.groups()[0].states() == {"web": ACTIVE}


async def test_hmr_8_a_changed_external_module_is_reported_and_not_loaded_again(shop: Shop) -> None:
    async with Kernel(shop.three()) as kernel:
        reloader = reloader_of(kernel, shop)
        needed: list[RestartNeeded] = []
        kernel.events.on(RestartNeeded, needed.append)
        TRACE.clear()

        done = await reloader.reload([Path(hmr_trace.__file__)])

        assert done == Reloaded(skipped=("hmr_trace",)) and needed == [RestartNeeded(("hmr_trace",))]
        assert TRACE == [] and sys.modules["hmr_trace"] is hmr_trace
        # A file that is no loaded module is nothing to reload.
        assert await reloader.reload([shop.src / "nothing.py"]) == Reloaded()


async def test_hmr_9_the_plugin_watches_the_source_files(shop: Shop, tmp_path: Path) -> None:
    entries = [
        Entry(id="hmr", name="hmr", config={"watch": ["src"], "debounce": 0.05}),
        Entry(id="store", name=f"{shop.pkg}.sqlite:SqliteStore"),
        Entry(id="web", name=f"{shop.pkg}.web:Web"),
    ]
    async with Kernel(plugins(entries), root=tmp_path) as kernel:
        assert kernel.has(Reloader)
        await asyncio.sleep(0.5)
        shop.web("v2")
        for _ in range(100):
            if "web v2 on sqlite port 80" in TRACE:
                break
            await asyncio.sleep(0.1)
        assert TRACE[-2:] == ["web unmounted", "web v2 on sqlite port 80"]

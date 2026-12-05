"""Hot module replacement: a changed source file is loaded while the kernel runs.

    - id: hmr
      name: hmr
      config:
        watch: [src]       # directories, taken from the deployment's root
        debounce: 0.1      # seconds without a further change before a reload starts
        externals: []      # modules that must never be replaced, by name

When a source file under a watched directory changes, the plugins whose
code depends on it are replaced by plugins that are made from the new
code, with their old settings.  Every other plugin stays mounted, with its
state and its connections.  A plugin author writes nothing for this: the
kernel already undoes everything that a plugin did through its context.

``Reloader`` is the engine, after the three phases of the Cordis paper
(arXiv 2608.25512, section 5.2.2):

1. *Which modules are loaded again.*  The changed modules, and every
   module that imports one of them, directly or through other modules.
2. *Which plugins are stale.*  Every plugin of the kernel, in every group,
   that names one of those modules: the module of its class, or of a
   service type that it needs, provides, isolates or intercepts.
3. *The reload.*  The engine removes the modules from ``sys.modules`` and
   keeps them as a backup.  It imports every new module and makes every
   new plugin before it unmounts anything.  Then it swaps each stale
   plugin with ``Group.replace``.

A changed file that cannot be loaded changes nothing.  When an import
raises, for example on a syntax error, or the old settings do not fit the
new ``Config``, the engine puts the old modules back and raises
``ReloadFailed``.  No plugin is unmounted.  When a swap itself raises, a
``Clash`` for example, the engine puts the old modules back and gives each
plugin that it had swapped its old plugin again.  So after ``reload``
returns or raises, no plugin runs on new code beside a stale plugin on old
code.

A module is *external* when its source file is not under a watched
directory.  The standard library, installed packages and firebox itself
are external.  The engine never loads an external module again; a change
to one is reported, and applies after a restart of the process.

``Hmr`` is the plugin.  It watches the directories with the package
``watchfiles`` (``pip install 'firebox[hmr]'``) and calls the engine.  It
provides the ``Reloader`` as a service, so a plugin or a program can ask
for a reload itself: ``await ctx.get(Reloader).reload(files)``.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import importlib.util
import logging
import sys
import sysconfig
from collections.abc import AsyncIterator, Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from firebox.events import Told
from firebox.group import GroupOf
from firebox.kernel import Group, declared
from firebox.plugin import Context, Plugin, PluginConfig

logger = logging.getLogger(__name__)


class ReloadFailed(Exception):
    """Changed code could not be loaded, or a plugin could not be made
    from it.  The old modules are back, and every plugin runs on them."""


class WatcherMissing(RuntimeError):
    """The package ``watchfiles`` is not installed: ``pip install 'firebox[hmr]'``."""


@dataclass(frozen=True)
class Reloaded:
    """What a reload did."""

    modules: tuple[str, ...] = ()
    """The modules that were loaded again."""
    plugins: tuple[str, ...] = ()
    """The plugins that were replaced, each by its path: ``acme/store``."""
    skipped: tuple[str, ...] = ()
    """The changed modules that are external: they apply after a restart."""


@dataclass(frozen=True)
class ModulesReloaded(Told):
    """Modules were loaded again, and plugins were replaced."""

    modules: tuple[str, ...]
    plugins: tuple[str, ...]


@dataclass(frozen=True)
class ReloadRefused(Told):
    """A reload failed and was undone."""

    error: ReloadFailed


@dataclass(frozen=True)
class RestartNeeded(Told):
    """External modules changed.  The process must be restarted for them."""

    modules: tuple[str, ...]


@dataclass(frozen=True)
class Stale:
    """A plugin that must be made again from new code."""

    group: Group
    id: str
    plugin: Plugin[Any]

    @property
    def path(self) -> str:
        return self.group.path(self.id)


class Reloader:
    """Replaces changed modules in a running kernel.

    *kernel* is the group at the top.  *roots* are the directories whose
    modules can be replaced.  *externals* are names of modules that must
    never be replaced, in addition to every module outside *roots*.

    Each step is one method, so a subclass can replace a step."""

    def __init__(self, kernel: Group, *, roots: Sequence[str | Path], externals: Collection[str] = ()) -> None:
        self.kernel = kernel
        self.roots = tuple(Path(root).resolve() for root in roots)
        self.externals = frozenset(externals)
        self._installed = tuple({Path(sysconfig.get_path(name)).resolve() for name in ("stdlib", "platstdlib", "purelib", "platlib")})
        self._parsed: dict[Path, tuple[tuple[int, int], frozenset[str]]] = {}
        """The names that each source file imports, with the time and size of the file when it was read."""
        self._busy = asyncio.Lock()

    # -- the modules -------------------------------------------------------------------

    def file(self, module: str) -> Path | None:
        """The source file of a loaded module, when it has one."""
        origin = getattr(sys.modules.get(module), "__file__", None)
        if not isinstance(origin, str) or not origin.endswith(".py"):
            return None
        return Path(origin).resolve()

    def external(self, module: str) -> bool:
        """Whether *module* must not be loaded again: it is named in
        ``externals``, it is part of firebox, it has no source file, or
        its source file is installed or is not under a root."""
        if module in self.externals or module == "__main__" or module == "firebox" or module.startswith("firebox."):
            return True
        path = self.file(module)
        if path is None or "site-packages" in path.parts:
            return True
        if any(path.is_relative_to(installed) for installed in self._installed):
            return True
        return not any(path.is_relative_to(root) for root in self.roots)

    def named(self, files: Collection[Path]) -> set[str]:
        """The loaded modules whose source file is one of *files*."""
        wanted = {Path(file).resolve() for file in files}
        return {name for name in list(sys.modules) if self.file(name) in wanted}

    def imports(self, module: str) -> set[str]:
        """The loaded modules that *module* imports: the paper's
        ``get_imports``.  The names are read from the ``import``
        statements of the module's source, wherever they stand in it.  A
        source that cannot be read gives what it gave when it last could."""
        path = self.file(module)
        if path is None:
            return set()
        held = self._parsed.get(path)
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            if held is None or held[0] != stamp:
                tree = ast.parse(importlib.util.decode_source(path.read_bytes()))
                held = (stamp, frozenset(self._names(tree, module)))
                self._parsed[path] = held
        except (OSError, SyntaxError, ValueError):
            # A file that is gone or half-written: the import in ``reload`` reports it.
            pass
        names = held[1] if held is not None else frozenset()
        return {name for name in names if name != module and name in sys.modules}

    def _names(self, tree: ast.AST, module: str) -> Iterator[str]:
        """Every module that the statements of *tree* may import."""
        package = module if hasattr(sys.modules.get(module), "__path__") else module.rpartition(".")[0]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    # ``import a.b.c`` loads ``a`` and ``a.b`` too, and binds ``a``.
                    parts = alias.name.split(".")
                    for count in range(1, len(parts) + 1):
                        yield ".".join(parts[:count])
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level > 0:
                    above = package.split(".") if package else []
                    above = above[: len(above) - (node.level - 1)]
                    base = ".".join([*above, *([node.module] if node.module else [])])
                if base == "":
                    continue
                yield base
                for alias in node.names:
                    # ``from a import b`` where ``b`` is a module of the package ``a``.
                    yield f"{base}.{alias.name}"

    def accepted(self, changed: Collection[str]) -> set[str]:
        """The modules to load again: *changed*, and every module that
        imports one of them, directly or through other modules.  An
        external module is never among them."""
        importers: dict[str, set[str]] = {}
        for name in list(sys.modules):
            if self.external(name):
                continue
            for imported in self.imports(name):
                importers.setdefault(imported, set()).add(name)
        found: set[str] = set()
        queue = [name for name in changed if not self.external(name)]
        while queue:
            name = queue.pop()
            if name in found:
                continue
            found.add(name)
            queue.extend(importers.get(name, ()))
        return found

    # -- the plugins -------------------------------------------------------------------

    def mounted(self) -> Iterator[Stale]:
        """Every plugin of the kernel, in every group."""

        def of(group: Group) -> Iterator[Stale]:
            for id, plugin in list(group.plugins.items()):
                yield Stale(group, id, plugin)
            for below in group.groups():
                yield from of(below)

        return of(self.kernel)

    def modules_of(self, plugin: Plugin[Any]) -> set[str]:
        """The modules that a plugin names: the module of its class and
        of its settings, and of each service type that it needs,
        provides, declares, isolates or intercepts.  A deployment entry
        names the last two as text, so no ``import`` statement shows them."""
        kind = type(plugin)
        types: list[type] = [kind, kind.Config, type(plugin.config), *plugin.needs, *plugin.provides, *plugin.declares, *plugin.intercept]
        if not isinstance(plugin.isolate, bool):
            types.extend(plugin.isolate)
        return {one.__module__ for one in types}

    def stale(self, accepted: Collection[str]) -> list[Stale]:
        """The plugins that name a module of *accepted*.  A plugin of a
        group whose owner is stale is left out: the new owner makes its
        group again."""
        found = [one for one in self.mounted() if self.modules_of(one.plugin) & set(accepted)]
        owners = {id(one.plugin) for one in found}

        def under_stale_owner(group: Group | None) -> bool:
            while group is not None:
                if group.owner is not None and id(group.owner) in owners:
                    return True
                group = group.above
            return False

        return [one for one in found if not under_stale_owner(one.group)]

    def remade(self, plugin: Plugin[Any], accepted: Collection[str]) -> Plugin[Any]:
        """A plugin like *plugin*, made from the modules as they are
        loaded now: its class is looked up again, its settings are
        validated by the class's ``Config``, and the service types under
        ``intercept`` and ``isolate`` are looked up again."""
        kind = self._current(type(plugin), accepted)
        new = kind(kind.Config.model_validate(plugin.config.model_dump()))
        if plugin.intercept:
            new.intercept = {self._current(service, accepted): settings for service, settings in plugin.intercept.items()}
        if isinstance(plugin.isolate, bool):
            new.isolate = plugin.isolate
        elif plugin.isolate:
            new.isolate = {self._current(service, accepted): realm for service, realm in plugin.isolate.items()}
        return new

    def _current(self, kind: type[Any], accepted: Collection[str]) -> type[Any]:
        """The class that *kind*'s name stands for now.  A class of a
        module that was not loaded again is itself."""
        if kind.__module__ not in accepted:
            return kind
        found: Any = importlib.import_module(kind.__module__)
        for part in kind.__qualname__.split("."):
            found = getattr(found, part)
        if not isinstance(found, type):
            raise TypeError(f"{kind.__module__}:{kind.__qualname__} is not a class any more: {found!r}")
        return found

    # -- the module cache --------------------------------------------------------------

    def evict(self, accepted: Collection[str]) -> dict[str, ModuleType]:
        """Remove the modules of *accepted* from ``sys.modules``, and
        return them as the backup.  The cached bytecode of each goes too:
        Python trusts a ``.pyc`` file by the source's time in whole
        seconds and its size, which two quick saves can share."""
        backup: dict[str, ModuleType] = {}
        for name in accepted:
            path = self.file(name)
            if path is not None:
                Path(importlib.util.cache_from_source(str(path))).unlink(missing_ok=True)
            module = sys.modules.pop(name, None)
            if module is not None:
                backup[name] = module
        importlib.invalidate_caches()
        return backup

    def restore(self, backup: dict[str, ModuleType]) -> None:
        """Put the modules of *backup* back, each in ``sys.modules`` and
        as the attribute of its package."""
        for name, module in backup.items():
            sys.modules[name] = module
        self._bind(backup)

    def _bind(self, names: Collection[str]) -> None:
        """Make each loaded module that has a package among *names*, or
        is itself among them, the attribute of its package again.  A
        package that was loaded again has lost the modules that were not."""
        for name, module in list(sys.modules.items()):
            parent, _, leaf = name.rpartition(".")
            if parent == "" or module is None or parent not in sys.modules:
                continue
            if name in names or parent in names:
                setattr(sys.modules[parent], leaf, module)

    # -- the reload --------------------------------------------------------------------

    async def reload(self, changed: Collection[str | Path]) -> Reloaded:
        """Load the modules of the files *changed* again, and replace the
        plugins that name them.  Raises ``ReloadFailed`` when the new
        code cannot be loaded; the old modules are back then, and every
        plugin runs on them."""
        async with self._busy:
            named = self.named([Path(file) for file in changed])
            skipped = tuple(sorted(name for name in named if self.external(name)))
            if skipped:
                logger.warning("%s changed and cannot be replaced while the kernel runs: restart it", ", ".join(f"'{name}'" for name in skipped))
                self._tell(RestartNeeded(skipped))
            accepted = self.accepted(named)
            if not accepted:
                return Reloaded(skipped=skipped)
            stale = self.stale(accepted)
            backup = self.evict(accepted)
            try:
                made = [(one, self.remade(one.plugin, accepted)) for one in stale]
                for one, new in made:
                    declared(new, one.group.root)
            except Exception as error:
                self.restore(backup)
                raise self._refused(f"the changed code cannot be loaded: {type(error).__name__}: {error}", error) from error
            self._bind(accepted)
            swapped: list[tuple[Stale, Plugin[Any]]] = []
            try:
                for one, new in made:
                    if one.group.plugins.get(one.id) is not one.plugin:
                        # Removed or replaced while the new code was loaded.
                        continue
                    await one.group.replace(one.id, new)
                    self._holds(one.group, one.id, new)
                    swapped.append((one, new))
            except Exception as error:
                self.restore(backup)
                for one, new in reversed(swapped):
                    if one.group.plugins.get(one.id) is new:
                        await one.group.replace(one.id, one.plugin)
                        self._holds(one.group, one.id, one.plugin)
                raise self._refused(f"a plugin could not be replaced: {type(error).__name__}: {error}", error) from error
            result = Reloaded(tuple(sorted(name for name in accepted if name in sys.modules)), tuple(one.path for one, _ in swapped), skipped)
            logger.info("loaded %s again, and replaced %s", ", ".join(result.modules) or "no module", ", ".join(f"'{path}'" for path in result.plugins) or "no plugin")
            self._tell(ModulesReloaded(result.modules, result.plugins))
            return result

    def _refused(self, message: str, error: BaseException) -> ReloadFailed:
        failed = ReloadFailed(f"{message}. The old code keeps running")
        failed.__cause__ = error
        logger.debug("a reload was undone", exc_info=error)
        self._tell(ReloadRefused(failed))
        return failed

    def _holds(self, group: Group, id: str, plugin: Plugin[Any]) -> None:
        """Tell a ``group`` entry that owns *group* which plugin it has under *id* now."""
        if isinstance(group.owner, GroupOf):
            group.owner.holds(id, plugin)

    def _tell(self, event: Told) -> None:
        try:
            self.kernel.events.emit(event)
        except Exception:
            logger.exception("a listener of %s raised", type(event).__name__)


class HmrConfig(PluginConfig):
    watch: list[Path] = [Path(".")]
    """The directories whose modules can be replaced, taken from the deployment's root."""
    debounce: float = 0.1
    """Seconds without a further change before a reload starts."""
    externals: list[str] = []
    """Modules that must never be replaced, by name."""


class Hmr(Plugin[HmrConfig]):
    """Watches source files, and replaces the plugins whose code changed."""

    provides = (Reloader,)

    def __init__(self, config: HmrConfig | None = None) -> None:
        super().__init__(config)
        self.reloader: Reloader | None = None
        self._stop = asyncio.Event()

    async def mount(self, ctx: Context) -> None:
        if importlib.util.find_spec("watchfiles") is None:
            raise WatcherMissing("the plugin 'hmr' watches files with the package watchfiles: pip install 'firebox[hmr]'")
        top = ctx.home
        while top.above is not None:
            top = top.above
        self.reloader = Reloader(top, roots=[ctx.root / path for path in self.config.watch], externals=self.config.externals)
        self._stop = asyncio.Event()
        ctx.provide(Reloader, self.reloader)
        ctx.spawn(self.watch, stop=self._stop.set)

    async def watch(self) -> None:
        """Reload on each batch of changed files, until the plugin stops."""
        assert self.reloader is not None
        async for files in self.changes():
            try:
                await self.reloader.reload(files)
            except ReloadFailed as error:
                logger.error("%s", error)

    async def changes(self) -> AsyncIterator[list[Path]]:
        """The changed Python files under the watched directories, one
        batch after each pause of ``debounce`` seconds, until the plugin
        stops.  A subclass can watch in another way."""
        # The one import of firebox that is optional: only this plugin needs the package.
        from watchfiles import PythonFilter, awatch

        assert self.reloader is not None
        settle = max(1, int(self.config.debounce * 1000))
        async for batch in awatch(*self.reloader.roots, watch_filter=PythonFilter(), step=settle, debounce=max(1600, 10 * settle), stop_event=self._stop):
            yield sorted({Path(path) for _, path in batch})

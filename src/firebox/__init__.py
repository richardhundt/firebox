"""Firebox: a kernel for applications made of plugins.

    class About(Plugin[AboutConfig]):
        needs = (App,)

        async def mount(self, ctx: Context) -> None:
            await ctx.enter(ctx.get(App).include(router))      # taken away again at unmount

    async with Kernel(plugins(load("firebox.yml"))) as kernel:
        ...

    python -m firebox plan firebox.yml      # what would be mounted, in which order
    python -m firebox run firebox.yml       # mount, run until a task ends, unmount

Five things, after Cordis, a plugin framework for JavaScript:

- a **service** is a thing that one plugin provides and others need, named
  by its type;
- a **plugin** says what it needs and provides, has settings, and mounts;
- a **context** is what a plugin is handed: what it does through it is
  undone when the plugin is unmounted;
- a **group** is some plugins that a plugin mounts under itself.  A
  service is shared by the whole kernel unless an entry gives it a realm
  of its own (``isolate``).  The kernel is the group at the top, and the
  plugin ``group`` mounts a list of entries as one;
- an **event** is how the parts signal each other: a plugin listens to the
  events of another, and whoever owns a thing fires its events, to tell,
  to ask, or to let a listener put itself around what it does
  (``Events``; the five ways of firing are Cordis's, and the class of an
  event, ``Told``, ``Asked`` or ``Around``, says which are its own).

A deployment is a YAML list of entries, each a plugin with its settings,
with patches laid over it by id.  A plugin is named by ``module:Class``,
or by a short name that a package gives it as an entry point of the group
``firebox.plugins``.

The kernel mounts when it starts and unmounts when it stops; the tasks of
its plugins end before any plugin is unmounted.  While it runs, a plugin
can be added, removed or replaced, and a group can be mounted and stopped.
It does not keep a plugin from anything: a plugin is code of the
deployment's own choosing, in the same process.

Firebox knows nothing of what is built on it.  ``docs/kernel.md`` has the
rules, the choices and the limits.

It imports Pydantic, for a plugin's settings, PyYAML, and Typer for its
two commands.  The plugin ``hmr`` also needs ``watchfiles``
(``pip install 'firebox[hmr]'``).
"""

from firebox.config import GROUP, BadEntry, Entry, beside, laid_over, load, member, patched, plugins, read, resolve
from firebox.events import Around, Asked, Events, Next, Off, Told, answered
from firebox.group import GroupConfig, GroupOf
from firebox.hmr import Hmr, HmrConfig, ModulesReloaded, Reloaded, Reloader, ReloadFailed, ReloadRefused, RestartNeeded, WatcherMissing
from firebox.kernel import GRACE, Clash, Cycle, Group, Kernel, NoSuchPlugin, NotActive, NothingToRun, NotProvided, PluginChanged, PluginFailed, PluginRemoved, PluginRevised, Status, State, Taken, Unmet
from firebox.plugin import Applied, Consumer, Context, NotDeclared, Plugin, PluginConfig, Providing, Provision, WrongService
from firebox.supervisor import RestartWanted, Supervisor, SupervisorConfig

__all__ = [
    "Applied", "Around", "Asked", "BadEntry", "Clash", "Consumer", "Context", "Cycle", "Entry", "Events", "GRACE", "GROUP", "Group", "GroupConfig", "GroupOf", "Hmr", "HmrConfig", "Kernel", "ModulesReloaded", "Next", "NoSuchPlugin", "NotActive", "NotDeclared", "NotProvided", "NothingToRun", "Off", "Plugin", "PluginChanged", "PluginConfig", "PluginFailed", "PluginRemoved", "PluginRevised", "Providing", "Provision", "ReloadFailed", "ReloadRefused", "Reloaded", "Reloader", "RestartNeeded", "RestartWanted", "Status", "State", "Supervisor", "SupervisorConfig", "Taken", "Told", "Unmet", "WatcherMissing", "WrongService",
    "answered", "beside", "laid_over", "load", "member", "patched", "plugins", "read", "resolve",
]

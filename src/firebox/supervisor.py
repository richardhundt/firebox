"""A plugin that restarts failed plugins by a policy.

    - id: supervisor
      name: supervisor
      config:
        restarts: 3        # of one plugin
        within: 60         # seconds
        delay: 1           # seconds before the first restart
        backoff: 2         # the delay grows by this factor with each restart
        give_up: stop      # or: leave

The kernel does not restart a plugin by itself.  When a plugin fails while
the kernel runs, the kernel asks who takes responsibility for it
(``PluginFailed``): the listeners of the plugin's own group first, and then
those of each group above.  A supervisor answers.  So it supervises the
plugins of its own group and of the groups below it, unless a supervisor
nearer to the plugin answers first.  One entry at the top level covers a
deployment, and an entry inside a group gives that group its own policy.

A restart is ``Group.replace`` with the same plugin: the kernel undoes what
the plugin did through its context, calls ``mount`` again, and mounts the
plugins that depend on it again.

A plugin that knows that it is unhealthy asks for a restart itself:

    await ctx.events.serial(RestartWanted(ctx.home, ctx.id, "lost the connection"), nearest=True)

Erlang's supervisors are the model for the policy.  Cordis has no
counterpart: a component that failed there stays failed until it is
revised.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Literal

from firebox.events import Asked
from firebox.kernel import Group, PluginFailed
from firebox.plugin import Context, Plugin, PluginConfig

logger = logging.getLogger(__name__)


class SupervisorConfig(PluginConfig):
    restarts: int = 3
    """How often one plugin is restarted within ``within`` seconds before the supervisor gives up on it."""
    within: float = 60.0
    delay: float = 1.0
    """Seconds to wait before the first restart of a plugin."""
    backoff: float = 2.0
    """The factor by which the wait grows with each further restart within ``within``."""
    give_up: Literal["stop", "leave"] = "stop"
    """What happens when the supervisor gives up on a plugin: ``stop`` ends
    ``Kernel.run`` with the plugin's error, and ``leave`` leaves the plugin
    failed while the rest keeps running."""


@dataclass(frozen=True)
class RestartWanted(Asked[bool]):
    """A plugin asks to be restarted.  The nearest supervisor answers
    ``True`` when it will restart the plugin."""

    group: Group
    id: str
    reason: str = ""


class Supervisor(Plugin[SupervisorConfig]):
    """Restarts the failed plugins of its group and of the groups below it."""

    def __init__(self, config: SupervisorConfig | None = None) -> None:
        super().__init__(config)
        self._home: Group | None = None
        self._id = ""
        self._restarted: dict[str, list[float]] = {}
        self._waiting: set[asyncio.Task[None]] = set()

    async def mount(self, ctx: Context) -> None:
        self._home, self._id = ctx.home, ctx.id
        self._restarted = {}
        ctx.on(PluginFailed, self.failed)
        ctx.on(RestartWanted, self.wanted)
        ctx.defer(self._forget)

    def failed(self, failed: PluginFailed) -> bool | None:
        """Answer the kernel's question about a failed plugin."""
        if failed.group is self._home and failed.id == self._id:
            return None
        if self.restart(failed.group, failed.id):
            return True
        logger.error("the supervisor '%s' gives up on '%s' after %s restarts within %s seconds", self._id, failed.name, self.config.restarts, self.config.within)
        if self.config.give_up == "leave":
            return True
        if failed.task:
            # Nobody is responsible, so the kernel ends the run with the error.
            return None
        # A failed mount does not end a run by itself, so the supervisor ends it.
        failed.group.fail(failed.error)
        return True

    def wanted(self, wanted: RestartWanted) -> bool | None:
        """Answer a plugin that asks to be restarted."""
        if self.restart(wanted.group, wanted.id):
            logger.info("the supervisor '%s' restarts '%s': %s", self._id, wanted.group.path(wanted.id), wanted.reason or "it asked to be restarted")
            return True
        return None

    def restart(self, group: Group, id: str) -> bool:
        """Schedule a restart of the plugin under *id* in *group*, when
        the policy still allows one.  The result says whether it does."""
        name = group.path(id)
        now = time.monotonic()
        recent = [at for at in self._restarted.get(name, []) if now - at < self.config.within]
        if len(recent) >= self.config.restarts:
            self._restarted[name] = recent
            return False
        wait = self.config.delay * self.config.backoff ** len(recent)
        self._restarted[name] = [*recent, now]
        task = asyncio.create_task(self._restart(group, id, wait))
        self._waiting.add(task)
        task.add_done_callback(self._waiting.discard)
        return True

    async def _restart(self, group: Group, id: str, wait: float) -> None:
        await asyncio.sleep(wait)
        if id not in group.plugins:
            # The plugin was removed while the supervisor waited.
            return
        await group.replace(id, group.plugins[id])

    def _forget(self) -> None:
        for task in list(self._waiting):
            task.cancel()

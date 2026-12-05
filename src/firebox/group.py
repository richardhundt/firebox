"""A group of entries, as a plugin: some plugins that are mounted together
under one entry, with services of their own.

    - id: app
      name: shop:WebApp
    - id: acme
      name: group
      config:
        root: tenants/acme             # what a path in the settings of its entries is taken from
        include: tenant.yml            # a list of entries, as a deployment file is
        entries:                       # laid over the included ones by id, as a patch is
          - id: store
            config: {directory: orders}

A plugin of the group is given a service of the group, or else of the
nearest group above (``Context.group``).  So two such entries can each
have a store and a sign-in of their own, and share the app that is above
them both.  The entries are written once, in the file that is
included, and each group says what is its own.

The plugin needs what the plugins of its group need and do not provide
themselves, so that it is mounted after whatever provides that above.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from firebox.config import Entry, patched, plugins, read
from firebox.kernel import Group
from firebox.plugin import Applied, Context, Plugin, PluginConfig


class GroupConfig(PluginConfig):
    include: Path | None = None
    """A file with a list of entries.  A path that does not start at the
    root is taken from the directory of the group above."""
    entries: list[Entry] = []
    """The entries of the group; with ``include``, laid over the included
    ones by id, as a patch is over a root file."""
    root: Path | None = None
    """What a path in the settings of the group's entries is taken from.
    With none, it is as for the group above."""


class GroupOf[C: GroupConfig = GroupConfig](Plugin[C]):
    """Mounts its entries as a group under itself.

    A subclass can change a step: ``entries`` says which entries there
    are, and ``within`` what their paths are taken from.  One with more
    settings is written with them: ``class MountedGroup(GroupOf[MountConfig])``.
    """

    def __init__(self, config: C | None = None) -> None:
        super().__init__(config)
        self.group: Group | None = None
        """The group, while this plugin is mounted."""
        self._made: dict[Path, dict[str, Plugin[Any]]] = {}
        self._root: Path | None = None

    def entries(self, root: Path) -> list[Entry]:
        """The entries of the group: the included ones, with the entries
        of the settings over them."""
        included = read(root / self.config.include) if self.config.include is not None else []
        return patched(included, self.config.entries)

    def within(self, root: Path) -> Path:
        """What a path in the settings of the group's entries is taken
        from, for a group that is mounted with *root*."""
        return root if self.config.root is None else root / self.config.root

    def plugins(self, root: Path) -> dict[str, Plugin[Any]]:
        """The plugin of each entry of the group, made once."""
        if root not in self._made:
            self._made[root] = plugins(self.entries(root))
        return self._made[root]

    def declared_group(self, root: Path) -> tuple[Mapping[str, Plugin[Any]], Path]:
        return self.plugins(root), self.within(root)

    async def mount(self, ctx: Context) -> None:
        self._root = ctx.root
        self.group = await ctx.group(self.plugins(ctx.root), root=self.within(ctx.root))
        ctx.defer(self._gone)

    def _gone(self) -> None:
        self.group = None

    def holds(self, id: str, plugin: Plugin[Any]) -> None:
        """The group has *plugin* under *id* now, in the place of the one
        that was made from the same entry.  The reloader says so after it
        made a plugin again from changed code, so that this plugin mounts
        the new one when it is mounted again."""
        if self._root is not None and id in self._made.get(self._root, {}):
            self._made[self._root][id] = plugin

    async def reconfigure(self, config: C) -> bool | Applied:
        """Take a new list of entries while the group stays mounted: the
        plugins of the entries are applied to the group, so only what
        changed inside it is unmounted.  A file that the group includes
        is read again.  The result is what changed inside.

        When a setting other than the entries differs, the answer is
        ``False``, and the kernel replaces the plugin with its group."""
        if self.group is None or self._root is None:
            return False
        if config.model_dump(exclude={"entries"}) != self.config.model_dump(exclude={"entries"}):
            return False
        root, held = self._root, self.config
        self.config = config
        try:
            new = plugins(self.entries(root))
        except BaseException:
            self.config = held
            raise
        applied = await self.group.apply(new)
        self._made[root] = dict(self.group.plugins)
        return applied

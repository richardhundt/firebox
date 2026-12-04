"""A deployment from a shell.

    python -m firebox plan firebox.yml          # what would be mounted, in which order
    python -m firebox run firebox.yml           # mount, run until a task ends, unmount
    python -m firebox run firebox.yml --patch local.yml

``run`` writes what the plugins log to the standard error, from the level
``--log`` up: ``info`` when none is given.  The commands are Typer's.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from firebox.config import load, plugins
from firebox.group import GroupOf
from firebox.kernel import GRACE, Group, Kernel

PROGRAM = "python -m firebox"
ERRORS = (OSError, LookupError, ValueError, RuntimeError)
"""What a command says in one line and ends with 1 for."""

app = typer.Typer(help="Mount the plugins of a deployment file.", no_args_is_help=True, add_completion=False, pretty_exceptions_show_locals=False)


class Level(StrEnum):
    """The level from which what the plugins log is written."""

    debug = "debug"
    info = "info"
    warning = "warning"
    error = "error"


File = Annotated[Path, typer.Argument(help="The root file of the deployment, a YAML list of entries.")]
Patches = Annotated[list[Path] | None, typer.Option("--patch", help="A patch to lay over it; can be given more than once.")]
Grace = Annotated[float, typer.Option(help="Seconds that a task has to end when it is asked to, before it is cancelled.")]


def kernel_of(file: str | Path, patches: Sequence[str | Path], grace: float = GRACE) -> Kernel:
    """The kernel of a deployment file.  A path in a plugin's settings is
    taken from the directory of that file."""
    return Kernel(plugins(load(file, *patches)), root=Path(file).resolve().parent, grace=grace)


def planned(group: Group) -> list[str]:
    """A line for each plugin of *group* in the order of mounting, with
    what it needs and provides; under a plugin that mounts a group of
    entries, the same for those, each by its id with the group's name."""
    lines: list[str] = []
    for id in group.order():
        plugin = group.plugins[id]
        needs = ", ".join(one.__name__ for one in plugin.needed(group.root)) or "nothing"
        provides = ", ".join(one.__name__ for one in plugin.provides) or "nothing"
        lines.append(f"{group.path(id)}: {type(plugin).__name__}, needs {needs}, provides {provides}")
        if isinstance(plugin, GroupOf):
            lines += planned(Group(plugin.plugins(group.root), root=plugin.within(group.root), above=group, name=group.path(id)))
    return lines


@app.command()
def plan(file: File, patch: Patches = None, grace: Grace = GRACE) -> None:
    """Print the plugins in the order of mounting, with what each needs and provides."""
    for line in planned(kernel_of(file, patch or [], grace)):
        print(line)


@app.command()
def run(
    file: File,
    patch: Patches = None,
    grace: Grace = GRACE,
    log: Annotated[Level, typer.Option(help="The level from which what the plugins log is written.")] = Level.info,
) -> None:
    """Mount the plugins, run until a task of one ends, and unmount them."""
    kernel = kernel_of(file, patch or [], grace)
    # Does nothing when the program that calls this has set up its logging already.
    logging.basicConfig(level=log.value.upper(), format="%(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(kernel.run())
    except KeyboardInterrupt:
        # Stopped from the keyboard: everything was unmounted on the way out, and that is how a deployment is stopped.
        return


def main(arguments: Sequence[str] | None = None) -> int:
    """Run a command, and give the code that the shell gets: 0; 1, with
    what was wrong in one line on the standard error; or 2, in Typer's own
    words, for a command that is written wrong."""
    try:
        app(args=None if arguments is None else list(arguments), prog_name=PROGRAM)
    except SystemExit as ended:
        return ended.code if isinstance(ended.code, int) else int(ended.code is not None)
    except ERRORS as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

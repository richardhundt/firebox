"""A deployment from a shell.

    python -m firebox plan firebox.yml          # what would be mounted, in which order
    python -m firebox run firebox.yml           # mount, run until it is stopped, unmount
    python -m firebox run firebox.yml --patch local.yml

``run`` writes what the plugins log to the standard error, from the level
``--log`` up: ``info`` when none is given.  ``SIGINT`` and ``SIGTERM`` end the
run: everything is unmounted, and the status is 0.  On ``SIGHUP``, ``run`` reads the
deployment file again and applies it to the running kernel.  When a task ignores
cancellation, ``run`` ends the process itself with status 1 after everything
else is unmounted.  The commands are Typer's.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import traceback
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
import yaml

from firebox.config import beside, load, plugins
from firebox.group import GroupConfig
from firebox.kernel import GRACE, Cycle, Group, Kernel, PluginRevised, Unmet
from firebox.plugin import Plugin, PluginConfig

PROGRAM = "python -m firebox"
logger = logging.getLogger("firebox")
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
Strict = Annotated[bool, typer.Option("--strict", help="Treat a plugin that is not mounted as an error: one that waits for a service, or whose mount failed.")]


def kernel_of(file: str | Path, patches: Sequence[str | Path], grace: float = GRACE) -> Kernel:
    """The kernel of a deployment file.  A path in a plugin's settings is
    taken from the directory of that file."""
    return Kernel(plugins(load(file, *patches)), root=Path(file).resolve().parent, grace=grace)


def settings(plugin: Plugin[Any]) -> list[str]:
    """The settings of *plugin* as indented YAML lines, as the plugin's
    settings class validated them.  A setting that is ``None`` is left
    out, and so are the entries of a group, which ``planned`` prints as
    plugins of their own.  A secret that is declared as a Pydantic
    ``SecretStr`` is masked."""
    shown = plugin.config.model_dump(mode="json", exclude_none=True, exclude={"entries"} if isinstance(plugin.config, GroupConfig) else None)
    if len(shown) == 0:
        return []
    text = yaml.safe_dump(shown, sort_keys=False, default_flow_style=False, allow_unicode=True)
    return [f"    {line}" for line in text.splitlines()]


def written_back(file: Path, name: str, config: PluginConfig | None) -> Path:
    """Write down that the plugin *name* revised its own entry: its new
    settings, or with no *config* that it is disabled.  *name* is the
    plugin's id with the ids of its groups before it, ``acme/store``.

    The change goes into the patch beside the root file *file*, which
    ``load`` reads without being named, and which is made when it is
    not there.  The root file and a named patch are never written.  The
    result is the file that was written."""
    patch = beside(file)
    found = yaml.safe_load(patch.read_text(encoding="utf-8")) if patch.is_file() else None
    entries: list[dict[str, Any]] = found if isinstance(found, list) else []
    *groups, id = name.split("/")
    level = entries
    for group in groups:
        level = entry_of(level, group).setdefault("config", {}).setdefault("entries", [])
    entry = entry_of(level, id)
    if config is None:
        entry["disabled"] = True
    else:
        entry["config"] = config.model_dump(mode="json", exclude_none=True)
        entry.pop("disabled", None)
    patch.write_text(yaml.safe_dump(entries, sort_keys=False, default_flow_style=False, allow_unicode=True), encoding="utf-8")
    return patch


def entry_of(entries: list[dict[str, Any]], id: str) -> dict[str, Any]:
    """The entry *id* of *entries*, added when it is not there."""
    for entry in entries:
        if entry.get("id") == id:
            return entry
    entries.append({"id": id})
    return entries[-1]


def planned(group: Group, waiting: list[str] | None = None) -> list[str]:
    """A line for each plugin of *group* in the order of mounting, with
    what it needs and provides, and its settings under it.  Under a
    plugin that declares a group, the same for the plugins of that
    group, each by its id with the group's name.

    A plugin that cannot be mounted as the declarations stand is listed
    all the same: a need that nobody provides, or a circle of needs,
    leaves it waiting.  What is wrong is added to *waiting*, one line
    for each group."""
    lines: list[str] = []
    try:
        group.order()
    except (Unmet, Cycle) as problem:
        if waiting is not None:
            waiting.append(str(problem))
    for id in group._order(group.plugins, unmet=False, circles=False):
        plugin = group.plugins[id]
        needs = ", ".join(one.__name__ for one in plugin.needed(group.root)) or "nothing"
        provides = ", ".join(one.__name__ for one in plugin.provides) or "nothing"
        lines.append(f"{group.path(id)}: {type(plugin).__name__}, needs {needs}, provides {provides}")
        lines += settings(plugin)
        for service, carried in plugin.intercept.items():
            lines.append(f"    intercept {service.__module__}:{service.__name__}: {carried}")
        isolate = plugin.isolate
        if isolate is True:
            lines.append("    isolate: every service that its group provides")
        elif isinstance(isolate, Mapping):
            for service, realm in isolate.items():
                lines.append(f"    isolate {service.__module__}:{service.__name__}: {'a realm of its own' if realm is True else realm}")
        declared = plugin.declared_group(group.root)
        if declared is not None:
            inner, root = declared
            below = Group(inner, root=root, above=group, name=group.path(id))
            below._adopt(plugin, group._fibers[id].private, plugin.isolate)
            lines += planned(below, waiting)
    return lines


@app.command()
def plan(file: File, patch: Patches = None, grace: Grace = GRACE, strict: Strict = False) -> None:
    """Print the plugins in the order of mounting, with what each needs and provides, and its settings.

    A plugin that would wait, because nobody provides what it needs or because plugins need each other in a circle, is reported after the list."""
    waiting: list[str] = []
    kernel = kernel_of(file, patch or [], grace)
    # Two providers of one service in one realm: a start refuses that, and so does ``plan``.
    kernel._clashes(kernel.plugins)
    for line in planned(kernel, waiting):
        print(line)
    for problem in waiting:
        print(f"would wait: {problem}", file=sys.stderr)
    if strict and len(waiting) > 0:
        raise typer.Exit(1)


@app.command()
def run(
    file: File,
    patch: Patches = None,
    grace: Grace = GRACE,
    log: Annotated[Level, typer.Option(help="The level from which what the plugins log is written.")] = Level.info,
    strict: Strict = False,
) -> None:
    """Mount the plugins, run until the run is stopped, and unmount them.

    Ctrl-C or SIGTERM stops the run.  A plugin ends it with finish() or fail(error).

    A plugin that cannot be mounted does not stop the start: it waits, or it is failed, and the log says so.  With --strict such a plugin ends the run, and so does a plugin that fails later."""
    kernel = kernel_of(file, patch or [], grace)
    # Does nothing when the program that calls this has set up its logging already.
    logging.basicConfig(level=log.value.upper(), format="%(levelname)s %(name)s: %(message)s")
    # ``asyncio.run`` is not used here, because it closes the event loop on
    # the way out, and closing waits for every task without a time limit.
    async def reload() -> None:
        # The deployment file is read again and applied to the running kernel.  A file that is wrong changes nothing.
        try:
            applied = await kernel.apply(plugins(load(file, *(patch or []))))
        except Exception as raised:
            logger.error("the deployment file was not applied: %s: %s", type(raised).__name__, raised)
            return
        parts = [f"{word} {', '.join(ids)}" for word, ids in (("added", applied.added), ("removed", applied.removed), ("replaced", applied.replaced), ("updated", applied.updated)) if ids]
        logger.info("the deployment file was applied: %s", "; ".join(parts) or "nothing changed")

    async def serve() -> None:
        reloads: set[asyncio.Task[None]] = set()

        def reloaded() -> None:
            task = asyncio.get_running_loop().create_task(reload())
            reloads.add(task)
            task.add_done_callback(reloads.discard)

        def revised(change: PluginRevised) -> None:
            # A plugin revised its own entry: the change is written down, so that the next start and the next reload have it.
            try:
                where = written_back(Path(file), change.name, change.config)
            except Exception as raised:
                logger.error("what '%s' changed of its own entry was not written: %s: %s", change.name, type(raised).__name__, raised)
                return
            logger.info("'%s' %s: written to %s", change.name, "disabled itself" if change.config is None else "revised its settings", where)

        kernel.events.on(PluginRevised, revised)
        loop = asyncio.get_running_loop()
        hangup = getattr(signal, "SIGHUP", None)
        if hangup is not None:
            loop.add_signal_handler(hangup, reloaded)
        # A process manager stops a process with SIGTERM: the run ends as on Ctrl-C, and everything is unmounted.
        terminated = True
        try:
            loop.add_signal_handler(signal.SIGTERM, kernel.finish)
        except NotImplementedError:
            # An event loop without signal handlers (Windows): SIGTERM ends the process as before.
            terminated = False
        try:
            await kernel.run(strict=strict)
        finally:
            if hangup is not None:
                loop.remove_signal_handler(hangup)
            if terminated:
                loop.remove_signal_handler(signal.SIGTERM)
            for task in list(reloads):
                task.cancel()

    runner = asyncio.Runner()
    error: Exception | None = None
    try:
        runner.run(serve())
    except KeyboardInterrupt:
        # Stopped from the keyboard: everything was unmounted on the way out, and that is how a deployment is stopped.
        pass
    except Exception as raised:
        error = raised
    left = kernel.left()
    if len(left) > 0:
        exit_with_tasks_left(left, error)
    runner.close()
    if error is not None:
        raise error


def exit_with_tasks_left(left: Sequence[str], error: Exception | None) -> NoReturn:
    """End the process at once with status 1, because the tasks named in
    *left* ignored cancellation and are still running.

    Everything else is already unmounted.  Closing the event loop would
    wait for those tasks without a time limit, so the process ends with
    ``os._exit``, which skips the interpreter's normal shutdown: no
    ``atexit`` handler runs and no other thread is joined.  The log and
    the standard streams are flushed first, and an *error* that ``run``
    raised is written as ``main`` would have written it."""
    if isinstance(error, ERRORS):
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
    elif error is not None:
        traceback.print_exception(error)
    print(f"{PROGRAM}: ending the process, because these tasks did not end when they were cancelled: {', '.join(left)}", file=sys.stderr)
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(1)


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

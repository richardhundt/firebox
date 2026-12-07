# Firebox

[![Docs](https://img.shields.io/badge/docs-GitHub%20Pages-d97706?logo=materialformkdocs&logoColor=white)](https://richardhundt.github.io/firebox/)
[![PyPI](https://img.shields.io/pypi/v/firebox?logo=pypi&logoColor=white)](https://pypi.org/project/firebox/)
[![Tests](https://github.com/richardhundt/firebox/actions/workflows/tests.yml/badge.svg)](https://github.com/richardhundt/firebox/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-16a34a)](LICENSE)

Firebox is a lightweight plugin microkernel for long-running Python applications (~3,500 lines over `asyncio`, Pydantic, and PyYAML). Declare what each plugin needs and provides in Python, compose deployments in layered YAML, and let the kernel handle dependency ordering, leak-free teardown, live reloads, supervision, and multi-tenant isolation.

- **Typed dependency injection:** Services are keyed by Python class or `typing.Protocol`—no string registries, full type-checker support, and upfront dependency validation (`python -m firebox plan`).
- **Automatic reverse teardown:** Every service, event listener, context manager, and background task registered on `ctx` is undone in reverse order when a plugin unmounts or fails.
- **Live updates, supervision & HMR:** Add, remove, or replace plugins at runtime (`SIGHUP` reload or API), auto-restart crashing plugins with `supervisor`, and hot-reload changed Python modules with `hmr`.
- **Multi-tenant isolation:** Mount recursive plugin groups at runtime and isolate an entire tenant's services and stores with one line: `isolate: true`.

Typical fits: long-running servers, multi-tenant control planes, and modular applications assembled from reusable capabilities (auth, persistence, HTTP surfaces, agent runtimes).

## Install

Requires Python 3.13+.

```bash
pip install firebox
```

## Quickstart

```python
# greeter.py
from dataclasses import dataclass
from firebox import Context, Plugin, PluginConfig, Told

@dataclass(frozen=True)
class NameList:
    names: list[str]

@dataclass(frozen=True)
class Greeted(Told):
    name: str

class NamesConfig(PluginConfig):
    names: list[str] = ["world"]

class Names(Plugin[NamesConfig]):
    provides = (NameList,)

    async def mount(self, ctx: Context) -> None:
        ctx.provide(NameList, NameList(self.config.names))

class Greeter(Plugin):
    needs = (NameList,)

    async def mount(self, ctx: Context) -> None:
        names = ctx.get(NameList).names
        ctx.on(Greeted, lambda e: print(f"Hello, {e.name}!"))
        ctx.defer(lambda: print("Greeter unmounted cleanly."))

        async def run() -> None:
            for name in names:
                await ctx.events.parallel(Greeted(name))
            ctx.home.finish()

        ctx.spawn(run)
```

```yaml
# firebox.yml — entry order does not matter; Firebox resolves mount order from needs/provides
- {id: greeter, name: greeter:Greeter}
- id: names
  name: greeter:Names
  config:
    names: [Ada, Grace]
```

```console
$ python -m firebox plan firebox.yml
names: Names, needs nothing, provides NameList
    names:
    - Ada
    - Grace
greeter: Greeter, needs NameList, provides nothing

$ python -m firebox run firebox.yml
Hello, Ada!
Hello, Grace!
Greeter unmounted cleanly.
```

See [`examples/greeter`](https://github.com/richardhundt/firebox/tree/main/examples/greeter) for the full example with a YAML patch overlay.

## How it works

1. **Dependencies are declared in code.** Each `Plugin` declares `needs` and `provides`. The kernel resolves mount order from those declarations and rejects unsatisfiable deployments (including nested groups) before mounting anything. `python -m firebox plan` runs the same validation dry-run.
2. **Services are keyed by Python type.** Plugins import the service class or `typing.Protocol` directly—no string keys to keep in sync. `ctx.get(App)` returns a statically typed `App`, and a plugin can only retrieve services it declared in `needs`.
3. **Every effect is reversible.** Services (`ctx.provide`), context managers (`ctx.enter`), cleanup callbacks (`ctx.defer`), event listeners (`ctx.on`), and tasks (`ctx.spawn`) are tracked on the plugin context and reversed automatically on unmount.
4. **Tasks stop before any plugin unmounts.** Tasks start only after all plugins mount, and on shutdown the kernel stops every task before unmounting the first plugin—preventing tasks from touching torn-down services. If a task ignores cancellation past its grace period, the kernel logs an error, unmounts the remaining plugins, and `python -m firebox run` exits with status `1`.
5. **Decoupled typed events.** Event base classes select the dispatch semantics: notify (`Told`), query (`Asked`), or wrap an operation (`Around`). Publishers and listeners never import each other.

Full specification, rules, tests, and Cordis comparison: [docs/kernel.md](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md).

## The plugin context

A plugin subclasses `Plugin` (or `Plugin[MyConfig]` for Pydantic-validated settings; unknown config keys are rejected) and implements `async def mount(self, ctx: Context) -> None`:

| Method / Attribute | Behaviour |
|---|---|
| `ctx.get(Service)` | Retrieve a declared dependency. Shared across the kernel by default unless isolated into a realm via `isolate`. |
| `ctx.provide(Service, value)` | Register a singleton service until unmount. |
| `ctx.provide(Service, factory=make)` | Register a per-consumer factory (receives consumer metadata and intercepted settings). |
| `ctx.later(Service)` | Declare that a provided service will be registered after `mount()` returns. |
| `ctx.intercept(Service, settings)` | Attach scoped configuration to uses of `Service` within this group and its descendants (passed to factories). |
| `await ctx.enter(cm)` | Enter a sync or async context manager; exit automatically on unmount. |
| `ctx.defer(fn)` | Register a sync or async cleanup callback to run on unmount. |
| `ctx.ready(fn)` | Run a callback after all plugins have mounted and before tasks start. |
| `ctx.spawn(run, stop=...)` | Start a background task after mount. On shutdown, calls `stop` and allows `ctx.grace` seconds before cancelling. |
| `ctx.on(Event, listener)` | Register an event listener until unmount (`prepend=True` inserts first). |
| `ctx.events` | Event bus for the plugin's group. |
| `await ctx.group(plugins)` | Mount a child plugin group dynamically. |
| `ctx.home` | Handle to the enclosing group for adding, removing, or replacing sibling plugins, or calling `ctx.home.finish()`. |
| `ctx.id`, `ctx.name`, `ctx.root`, `ctx.grace` | Entry ID, group-qualified name (`acme/store`), base directory for relative config paths, and shutdown grace period. |

## Events

Plugins subscribe with `ctx.on(Event, listener)` (or `ctx.events.once(Event, listener)` for a single delivery). Five dispatch methods are enforced by the event's base class:

| Event class | Dispatch method | Behaviour | Listener signature |
|---|---|---|---|
| `Told` | `emit` | Calls sync listeners sequentially without awaiting. | `(event)` |
| `Told` | `parallel` | Runs all listeners concurrently; failures do not block siblings and are raised together as an `ExceptionGroup`. | `(event)` |
| `Asked[R]` | `serial` | Awaits listeners in order until one returns a truthy non-`None` result. | `(event)` |
| `Asked[R]` | `bail` | Calls sync listeners in order until one returns a truthy non-`None` result. | `(event)` |
| `Around[R]` | `waterfall` | Middleware chain wrapping the owner's operation. | `(event, next)` |

Listener signatures are checked at registration (`TypeError` on mismatch) and statically by type checkers.

`Around` events let third-party plugins wrap or short-circuit operations without the owner knowing they exist:

```python
@dataclass(frozen=True)
class Charging(Around[Receipt]):
    order: Order

# Operation owner: with no listeners, runs charge(order) directly
receipt = await ctx.events.waterfall(Charging(order), lambda e: charge(e.order))

# Third-party plugin
async def check_fraud(event: Charging, next: Next) -> Receipt:
    if suspicious(event.order):
        return Receipt.refused()  # short-circuits charge()
    return await next()

ctx.on(Charging, check_fraud)
```

Every listener registration is logged for operator auditing (e.g. `'fraud' is around Charging`, `'mailer' listens to OrderPlaced`).

## Groups & isolation

- **Recursive composition:** Plugins can be bundled into groups at the top level or mounted dynamically by other plugins.
- **Shared by default, isolated on demand:** Services are visible across the kernel unless an entry sets `isolate` to create a private or named realm. Setting `isolate: true` on a group isolates every service that group provides—ideal for multi-tenant stacks where each tenant gets its own stores and directories.
- **Scoped events:** Events propagate through the emitting group, its ancestors, and its descendants—never across sibling groups.
- **Atomic teardown:** Stopping a group shuts down its tasks and unmounts its plugins cleanly without affecting the rest of the application.

See [docs/kernel.md#groups](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md#groups).

## Live updates, supervision & HMR

Plugins can be mutated in a running deployment:

```python
await kernel.add("tap", Tap())             # mount and start tasks
await kernel.replace("store", Store2())    # remount dependent plugins
await kernel.remove("tap")                 # stop tasks and reverse effects
```

- **Per-plugin state machine:** Each plugin transitions through `inactive`, `loading`, `active`, `unloading`, and `failed` (inspectable via `kernel.states()`). Independent plugins mount concurrently; if a dependency withdraws its service, dependents unmount and remount automatically when it returns.
- **Minimal-diff reloads:** `await kernel.apply(plugins)` reconciles a running deployment against a new config with minimal churn (unchanged plugins inside groups stay mounted). `python -m firebox run` triggers `apply()` on `SIGHUP`. Plugins can also update or disable their own entries via `ctx.revise` / `ctx.disable`, persisting changes to the local patch file.
- **Service wrapping & factories:** Providers can expose singleton objects or consumer-aware factories (`ctx.intercept`), and plugins can wrap third-party services by listening to `Providing`.
- **Fault isolation & supervision:** By default, a failing plugin unmounts without crashing the rest of the process (`--strict` exits on unhandled failures). Add the built-in `supervisor` plugin for automatic restarts:

```yaml
- id: supervisor
  name: supervisor
  config: {restarts: 3, within: 60, give_up: stop}
```

- **Hot module replacement (`pip install 'firebox[hmr]'`):** Reloads modified Python source files at runtime and remounts only the plugins whose modules depend on the change. Syntax or import errors leave running plugins untouched on the previous code:

```yaml
- id: hmr
  name: hmr
  config: {watch: [src]}
```

Deployments run until `SIGINT`/`SIGTERM`, an unhandled failure under `--strict`, or a plugin calling `ctx.home.finish()`. See [docs/kernel.md#changing-a-running-group](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md#changing-a-running-group) and [docs/kernel.md#services](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md#services).

## Deployment files & patches

A deployment file is a YAML list of entries, each with `id`, `name` (`module:Class` or a short name registered under the `firebox.plugins` entry-point group), and `config`.

Layered patch files override or append entries by `id` (dicts deep-merge key by key; scalars and lists replace). A `firebox.patch.yml` file beside the root file is applied automatically—handy for machine-local ports and paths without CLI flags. Run `python -m firebox plan` to inspect the merged configuration and resolved mount order before starting.

Convention: reference secrets by environment variable name or file path in `config`, never inline.

## Design lineage

Firebox is inspired by [Cordis](https://github.com/cordiverse/paper) (*spatiotemporal composability* for plugin systems):

- **Temporal composability (revertible effects):** Unmounting a plugin reverses every effect it registered, returning the process to its prior state without leaks.
- **Spatial composability (reactive coeffects):** Plugins access only declared dependencies within their resolved realm, allowing whole subtrees to mount, isolate, and unmount while the application runs.

## Limitations

- **No sandboxing:** Plugins execute in-process with full Python permissions.
- **No state persistence across reloads:** Replacing or remounting a plugin discards its in-memory state.
- **Mount-time binding:** Factories, intercepted settings, and service wrappers apply at mount time; running plugins retain their bound instance until replaced.
- **Patch semantics:** YAML patches can add or override config keys, not delete them.
- **Dynamic group tasks:** `run` waits for tasks started during initial mount; tasks spawned by groups mounted later are not awaited on exit unless stopped explicitly.
- **No ABI version check:** Firebox does not validate plugin compatibility against the installed Firebox version.

## Develop

```bash
python -m venv .venv && .venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest
```

Tests run against real mounted plugins with no mocks; every numbered rule in the specification maps to a corresponding test.

## Licence

Apache License 2.0. See [LICENSE](LICENSE).

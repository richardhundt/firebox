# Firebox

Firebox is a plugin microkernel for Python applications inspired by [Cordis](https://github.com/cordiverse/paper): the kernel reads one YAML deployment file, mounts each plugin when the services that it needs are there, lets them meet through typed services and events, and reverses every effect on shutdown. In the terms of the [Cordis paper](https://github.com/cordiverse/paper), it is a meta-framework for spatiotemporal composability, focusing on two main guarantees:

- **Temporal composability (revertible effects).** When a plugin is disabled or unmounted, the changes it made (event listeners, services, started servers, opened connections) are undone in reverse order, so the application returns to its prior state with no leftover leaks.
- **Spatial composability (reactive coeffects).** A plugin reaches only the services it declared. A service is shared by the whole kernel unless an entry gives it a realm of its own, so a tenant's group keeps its stores to itself with one word, `isolate: true`. Whole groups mount and unmount while the application runs — one tenant's stack, a REST server brought up and taken down, a component replaced without downtime.

The kernel is about 3,500 lines over `asyncio`, Pydantic and PyYAML, and it has no knowledge of what is built on it. Typical fits: long-running servers, multi-tenant control planes, applications assembled from pluggable capabilities.

# Everything is a Plugin

Firebox lets you assemble your application through a layered YAML plugin configuration. You write a component once and re-use it across your different projects: role-based access control layer, persistent log, agent runtime, knowledge base, etc.

The kernel works as follows:

1. **A plugin declares its dependencies in code.** Each plugin lists the services it needs and the ones it provides. The kernel resolves the mount order from these declarations. If the declarations cannot be satisfied, the kernel rejects the deployment before any plugin is mounted. The check covers the groups that the deployment file declares (see Groups). `python -m firebox plan` runs the same check without mounting anything.
2. **Services are identified by type.** The registry key is the service's Python class, so there is no separate table that maps names to classes, and no string key to keep in step with the code. A plugin refers to a service by importing its class, so type checkers and linters check every reference: `ctx.get(App)` returns an `App`. A plugin can retrieve only what it declared, so the resolved order is always the real dependency order.
3. **All effects are reversible.** Services provided, context managers entered, listeners registered and tasks spawned all go through the plugin context, and each is undone when the plugin unmounts.
4. **Tasks stop before anything unmounts.** Tasks start after every plugin is mounted, and the kernel stops every task before the first plugin unmounts, so a running task does not touch a service another plugin has torn down. The one exception is a task that ignores cancellation: the kernel logs an error, leaves that task running, and unmounts the rest. `python -m firebox run` then exits with status 1.
5. **Plugins interact through typed events.** The event's class defines how it is dispatched: tell (`Told`), ask (`Asked`), or wrap an owner's operation (`Around`). The plugin firing an event and the plugins listening to it never reference each other.

The full reference is [docs/kernel.md](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md): each part, the rules and their tests, the design choices, a comparison with Cordis, and the limitations.

## Example

```python
from dataclasses import dataclass

from firebox import Context, Plugin, PluginConfig, Told


class NameList:
    """A service: the names that are greeted."""

    def __init__(self, names: list[str]) -> None:
        self.names = names


@dataclass(frozen=True)
class Greeted(Told):
    """An event; its class selects the dispatch method (this one tells)."""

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
        names = ctx.get(NameList)

        async def run() -> None:
            for name in names.names:
                print(f"Hello, {name}!")
                await ctx.events.parallel(Greeted(name))

        ctx.spawn(run)


class Counter(Plugin):
    async def mount(self, ctx: Context) -> None:
        heard: list[str] = []
        ctx.on(Greeted, lambda greeted: heard.append(greeted.name))
        ctx.defer(lambda: print(f"{len(heard)} greeted"))
```

```yaml
# firebox.yml: the order of the list does not matter
- {id: greeter, name: greeter:Greeter}
- {id: counter, name: greeter:Counter}
- id: names
  name: greeter:Names
  config:
    names: [Ada, Grace]
```

```console
$ python -m firebox plan firebox.yml
counter: Counter, needs nothing, provides nothing
names: Names, needs nothing, provides NameList
    names:
    - Ada
    - Grace
greeter: Greeter, needs NameList, provides nothing

$ python -m firebox run firebox.yml
Hello, Ada!
Hello, Grace!
2 greeted
```

The full code is in [`examples/greeter`](https://github.com/richardhundt/firebox/tree/main/examples/greeter), along with a patch that overrides it.

## Install

```bash
pip install firebox
```

Python 3.13 or later.

## The plugin context

A plugin is a subclass of `Plugin` with `needs` and `provides` on the class and one lifecycle method, `async mount(ctx)`. Its configuration is a Pydantic model, declared as `Plugin[MyConfig]` and validated against the entry's `config`; unknown keys are rejected. `mount()` receives a `Context`:

| | |
|---|---|
| `ctx.get(Service)` | Retrieve a service the plugin declared. By default the whole kernel shares each service; an entry's `isolate` gives a service a realm of its own. |
| `ctx.provide(Service, value)` | Register a service the plugin declared, until it unmounts. Every consumer gets `value`. |
| `ctx.provide(Service, factory=make)` | Register a factory: each consumer gets an object of its own, made for it. |
| `ctx.later(Service)` | Say that a declared service is provided after `mount`. |
| `ctx.intercept(Service, settings)` | Attach settings to the use of a service in the plugin's group and below. A factory receives them. |
| `await ctx.enter(cm)` | Enter a sync or async context manager; exit it at unmount. |
| `ctx.defer(fn)` | Call a function (sync or async) at unmount. |
| `ctx.ready(fn)` | Register a callback that runs after every plugin has mounted, before tasks start. Use it for work that depends on other plugins' registrations. |
| `ctx.spawn(run, stop=...)` | Start a task once the deployment is fully mounted. On shutdown, `stop` is called and the task gets the grace period to finish before it is cancelled. |
| `ctx.on(Event, listener)` | Register an event listener until unmount; `prepend=True` puts it first. |
| `ctx.events` | The event bus of the plugin's group. A plugin fires its own events here. |
| `await ctx.group(plugins)` | Mount a child group of plugins (see Groups). |
| `ctx.home` | The group that the plugin is in, to add, remove or replace the plugins beside it. |
| `ctx.id`, `ctx.name`, `ctx.root`, `ctx.grace` | Entry id; group-qualified name (`acme/store`); base directory for relative config paths; the configured grace period. |

## Events

A plugin listens with `ctx.on`; whoever owns an operation fires its events. There are five dispatch methods, and the event's class selects which apply:

| Event class | Fire with | Behaviour | Listener takes |
|---|---|---|---|
| `Told` | `emit` | Calls every listener in order and awaits nothing, so its listeners must be sync functions. | `(event)` |
| `Told` | `parallel` | Runs every listener and awaits their results together; a failing listener does not stop the others, and the errors are re-raised to the caller as one `ExceptionGroup`. | `(event)` |
| `Asked[R]` | `serial` | Awaits listeners in order until one returns an answer (anything other than `None` or `False`). | `(event)` |
| `Asked[R]` | `bail` | Calls listeners in order, without awaiting, until one returns an answer. Its listeners must be sync functions. | `(event)` |
| `Around[R]` | `waterfall` | Each listener wraps the next; the innermost call runs the owner's own operation. | `(event, next)` |

A listener's signature is fixed by the event class it listens to. `ctx.on` raises `TypeError` for a listener with the wrong signature, and a type checker reports the same mistake earlier in typed code. A firing method raises `TypeError` for an event of a class that it cannot fire. `ctx.events.once(Event, listener)` registers a listener for the next event of that class only.

An `Around` event lets a plugin wrap an operation owned elsewhere, without the owner knowing the plugin:

```python
@dataclass(frozen=True)
class Charging(Around[Receipt]):
    order: Order

# the owner of the operation: with no listener this is charge(order) and nothing else
receipt = await ctx.events.waterfall(Charging(order), lambda charging: charge(charging.order))

# a third-party plugin
async def checked(charging: Charging, next: Next) -> Receipt:
    if suspicious(charging.order):
        return Receipt.refused()              # short-circuits: charge() is not called
    return await next()

ctx.on(Charging, checked)
```

A waterfall listener may modify the event it passes on, modify the result, or short-circuit and skip the owner's operation entirely. Firebox does not sandbox plugins: a listener runs with the full rights of the process, and whoever writes such a listener or deploys it is responsible for what it does. The kernel logs every listener when it is registered, so that an operator can audit them: `'fraud' is around Charging`, `'mailer' listens to OrderPlaced`.

## Groups

Plugins can be bundled into a group. A group can be mounted at the top level, or by another plugin, so a subtree of functionality composes into your application recursively: a group's own members can mount groups in turn. A group does not hide what its plugins provide: a service is shared by the whole kernel. An entry's `isolate` gives a service a realm of the entry's own, or a realm that entries share by name, and `isolate: true` on a group does so for every service that the group provides. An event reaches the group that fired it, the groups above it and the groups below it, and never a sibling group. A group stops as a unit: its tasks end, its plugins unmount, and nothing else is touched. Groups suit multi-tenant deployments (one group per tenant, each with its own stores and directories) and components that start and stop while the rest of the application runs. Groups are declared in the deployment file like any other plugin; see [docs/kernel.md](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md#groups) for the rules.

## Changing a running deployment

A plugin can be added, removed or replaced while the deployment runs:

```python
await kernel.add("tap", Tap())           # mounted, its tasks started
await kernel.replace("store", Store2())   # the plugins that need the store are mounted again
await kernel.remove("tap")
```

Each plugin is a state machine of its own: `inactive`, `loading`, `active`, `unloading` or `failed`. The kernel mounts an inactive plugin when the services it needs are provided, and unmounts an active plugin, after the plugins that depend on it, when one of those services goes away. Plugins that do not depend on each other are mounted side by side. A `mount` that raises marks that plugin as failed and leaves the rest running, at a start too; `python -m firebox run --strict` ends the run when a plugin is not active after the start, or fails later. `kernel.states()` reports the state of every plugin. `await kernel.apply(plugins)` makes a whole new set of plugins the running one with as little change as that takes, and `python -m firebox run` does this with the deployment file when it receives `SIGHUP`. A `group` entry takes its changed entries in place, so only the plugins that changed are unmounted. A plugin can revise its own entry with `ctx.revise` and `ctx.disable`, and `run` writes that change into the patch beside the root file. See [docs/kernel.md](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md#changing-a-running-group) for the rules.

## Services, failures and supervision

A service type is a class or a `typing.Protocol`, so a plugin can depend on an interface. A provider gives every consumer one object, or makes one for each consumer through a factory that knows who asks and which settings its scope attached with `ctx.intercept`. A plugin can wrap a service that it does not own by listening to the event `Providing`. A provider can withdraw its service and provide it again while it stays mounted, and the plugins that need it follow.

When a plugin fails in a running deployment, the kernel unmounts it and asks who takes responsibility, the nearest group first. The built-in `supervisor` plugin answers and restarts the plugin by a policy:

```yaml
- id: supervisor
  name: supervisor
  config: {restarts: 3, within: 60, give_up: stop}
```

The built-in `hmr` plugin loads a changed source file while the deployment runs, and replaces only the plugins whose code depends on it (`pip install 'firebox[hmr]'`):

```yaml
- id: hmr
  name: hmr
  config: {watch: [src]}
```

A file that cannot be loaded, for example one with a syntax error, changes nothing: every plugin keeps running on the old code.

A deployment runs until it is stopped: with Ctrl-C or `SIGTERM`, or by a plugin that calls `ctx.home.finish()` when the work is done. A plugin that fails does not stop the others. With `--strict`, a plugin that fails and has no supervisor stops the deployment with its error. See [docs/kernel.md](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md#services) for both.

## The deployment file

A deployment is a YAML list of entries in a root file. Each entry has an `id`, a plugin `name`, and `config` for the plugin's settings. The `name` is `module:Class`, or a short name that resolves through an entry point in the entry-point group `firebox.plugins`.

Patches are additional YAML files applied over the list by id: an entry in a patch with an existing id overrides that entry, and an entry with a new id adds one. In an override, mappings merge key by key, and any other value, including a list, replaces the existing value. The patch next to the root file (`firebox.patch.yml`) is applied automatically, so machine-specific ports and directories need no flags. `python -m firebox plan` composes the list and prints its plugins in the resolved mount order, each with what it needs and provides and with its settings, without mounting anything. It therefore shows what a patch changed.

Convention: `config` should reference secrets by environment variable or file path, never inline. Nothing in the kernel enforces this.

## Limitations

- It is not a sandbox. A plugin runs with full access to the process, and nothing restricts what it reads or changes.
- A plugin that is replaced or mounted again starts from nothing: its in-memory state is lost.
- A factory, a setting and a wrapper reach a plugin when it is mounted. A running plugin keeps the object it has until it is replaced.
- A patch can add and override config keys, not remove them.
- `run` waits for the tasks that exist when the kernel has started; a task spawned by a group mounted later is not waited on.
- It does not check that a plugin is compatible with this version of firebox.

## Develop

```bash
python -m venv .venv && .venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest
```

The tests use no mocks: each mounts real plugins. Every rule in the reference has a test of the same number.

## Licence

Apache License 2.0. See [LICENSE](https://github.com/richardhundt/firebox/blob/main/LICENSE).

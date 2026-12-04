# Firebox

Firebox is a plugin microkernel for Python applications inspired by [Cordis](https://github.com/cordiverse/paper): the kernel reads one YAML deployment file, mounts the plugins in dependency order, lets them meet through typed services and events, and reverses every effect on shutdown. In the terms of the [Cordis paper](https://github.com/cordiverse/paper), it is a meta-framework for spatiotemporal composability, focusing on two main guarantees:

- **Temporal composability (revertible effects).** When a plugin is disabled or unmounted, the changes it made (event listeners, services, started servers, opened connections) are undone in reverse order, so the application returns to its prior state with no leftover leaks.
- **Spatial composability (reactive coeffects).** Plugins compose in scoped groups: a plugin reaches only the services it declared, in its own group or an ancestor; sibling groups never see each other, and whole groups mount and unmount while the application runs — one tenant's stack, a REST server brought up and taken down, a component replaced without downtime.

The kernel is about 1,300 lines over `asyncio`, Pydantic and PyYAML, and it has no knowledge of what is built on it. Typical fits: long-running servers, multi-tenant control planes, applications assembled from pluggable capabilities.

# Everything is a Plugin

Firebox lets you assemble your application through a layered YAML plugin configuration. You write a component once and re-use it across your different projects: role-based access control layer, persistent log, agent runtime, knowledge base, etc.

The kernel works as follows:

1. **A plugin declares its dependencies in code.** Each plugin lists the services it needs and the ones it provides. The kernel resolves the mount order from these declarations and rejects the deployment up front if they cannot be satisfied, before any plugin is mounted.
2. **Services are identified by type.** The service key is the Python class itself, so code that holds the class can instantiate the service directly; service references are ordinary imports, and type checkers and linters keep working on them. A plugin can retrieve only what it declared, so the resolved order is always the real dependency order.
3. **All effects are reversible.** Services provided, context managers entered, listeners registered and tasks spawned all go through the plugin context, and each is undone when the plugin unmounts.
4. **Tasks stop before anything unmounts.** Tasks start after every plugin is mounted, and every task has stopped before the first plugin unmounts, so a running task can never touch a service another plugin has torn down.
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

A plugin is a subclass of `Plugin` with `needs` and `provides` on the class and one step, `async mount(ctx)`. Its configuration is a Pydantic model, declared as `Plugin[MyConfig]` and validated against the entry's `config`; unknown keys are rejected. `mount()` receives a `Context`:

| | |
|---|---|
| `ctx.get(Service)` | Retrieve a service the plugin declared, from its own group or the nearest group above. |
| `ctx.provide(Service, value)` | Register a service the plugin declared, until it unmounts. |
| `await ctx.enter(cm)` | Enter a sync or async context manager; exit it at unmount. |
| `ctx.defer(fn)` | Call a function (sync or async) at unmount. |
| `ctx.ready(fn)` | Register a callback that runs after every plugin has mounted, before tasks start. Use it for work that depends on other plugins' registrations. |
| `ctx.spawn(run, stop=...)` | Start a task once the deployment is fully mounted. On shutdown, `stop` is called and the task gets the grace period to finish before it is cancelled. |
| `ctx.on(Event, listener)` | Register an event listener until unmount; `prepend=True` puts it first. |
| `ctx.events` | The event bus of the plugin's group. A plugin fires its own events here. |
| `await ctx.group(plugins)` | Mount a child group of plugins (see Groups). |
| `ctx.id`, `ctx.name`, `ctx.root`, `ctx.grace` | Entry id; group-qualified name (`acme/store`); base directory for relative config paths; the configured grace period. |

## Events

A plugin listens with `ctx.on`; whoever owns an operation fires its events. There are five dispatch methods, and the event's class selects which apply:

| Event class | Fire with | Behaviour | Listener takes |
|---|---|---|---|
| `Told` | `emit` | Calls every listener in order; awaits nothing. | `(event)` |
| `Told` | `parallel` | Runs every listener and awaits their results together; a failing listener does not stop the others, and the errors are re-raised to the caller as one `ExceptionGroup`. | `(event)` |
| `Asked[R]` | `serial` | Awaits listeners in order until one returns an answer (anything other than `None` or `False`). | `(event)` |
| `Asked[R]` | `bail` | Same, without awaiting results. | `(event)` |
| `Around[R]` | `waterfall` | Each listener wraps the next; the innermost call runs the owner's own operation. | `(event, next)` |

A listener's signature is fixed by the event class it listens to. The check runs at type-check time where the code is typed, and at mount time via `ctx.on`; a listener of the wrong shape is refused, as is an event fired in a way its class does not define. `ctx.events.once(Event, listener)` registers a listener for the next event of that class alone.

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

A waterfall listener may modify the event it passes on, modify the result, or short-circuit and skip the owner's operation entirely. Firebox does not sandbox plugins: a listener runs with the full rights of the process, and whoever writes such a listener or deploys it is responsible for what it does. To keep this auditable, the deployment logs every listener when it starts: `'fraud' is around Charging`, `'mailer' listens to OrderPlaced`.

## Groups

Plugins can be bundled into a group. A group can be mounted at the root, or by another plugin, so a subtree of functionality composes into your application recursively: a group's own members can mount groups in turn. A group has its own services: a plugin resolves a service in its own group first, then in the groups above, and sibling groups are never visible to each other. Events travel along the group's line, up and down, never sideways. A group stops as a unit: its tasks end, its plugins unmount, and nothing else is touched. Groups suit multi-tenant deployments (one group per tenant, each with its own stores and directories) and components that start and stop while the rest of the application runs. Groups are declared in the deployment file like any other plugin; see [docs/kernel.md](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md#groups) for the rules.

## The deployment file

A deployment is a YAML list of entries. Each entry has an `id`, a plugin `name` (`module:Class`, or a short name resolved through an entry point in the `firebox.plugins` group), and `config` for the plugin's settings.

Patches are additional YAML files applied over the list by id: an entry in a patch with an existing id overrides it (dicts merge member by member; everything else replaces), a new id adds an entry. The patch next to the root file (`firebox.patch.yml`) is applied automatically, so machine-specific ports and directories need no flags. `python -m firebox plan` prints the composed list and the resolved mount order without mounting anything.

Convention: `config` should reference secrets by environment variable or file path, never inline. Nothing in the kernel enforces this.

## Limitations

- It is not a sandbox. A plugin runs with full access to the process, and nothing restricts what it reads or changes.
- It does not hot-swap individual plugins in a running deployment. Groups come and go as a whole.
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

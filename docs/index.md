# Firebox

Firebox is a lightweight plugin microkernel for long-running Python applications (~3,500 lines over `asyncio`, Pydantic, and PyYAML). Declare what each plugin needs and provides in Python, compose deployments in layered YAML, and let the kernel handle dependency ordering, leak-free teardown, live reloads, supervision, and multi-tenant isolation.

<div class="fb-grid">
  <a class="fb-card" href="kernel/">
    <span class="fb-card__label">Reference</span>
    <span class="fb-card__title">Kernel Specification</span>
    <span class="fb-card__body">Lifecycle rules, services and realms, typed event dispatch, live updates, supervision, HMR, and deployment YAML semantics.</span>
  </a>
  <a class="fb-card" href="changelog/">
    <span class="fb-card__label">Releases</span>
    <span class="fb-card__title">Changelog</span>
    <span class="fb-card__body">Version history from 0.1.0 through 0.6.1, including realms, hot module replacement, and per-plugin state machines.</span>
  </a>
  <a class="fb-card" href="https://github.com/richardhundt/firebox/tree/main/examples/greeter">
    <span class="fb-card__label">Example</span>
    <span class="fb-card__title">Greeter Deployment</span>
    <span class="fb-card__body">Runnable end-to-end example with typed services, events, tasks, and a YAML patch overlay.</span>
  </a>
</div>

## Install

Requires **Python 3.13+**.

```bash
pip install firebox
```

For hot module replacement (`hmr`):

```bash
pip install 'firebox[hmr]'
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

## Core capabilities

| Capability | Summary |
|---|---|
| <span class="fb-dot"></span>**Typed dependency injection** | Services are keyed by Python class or `typing.Protocol`—no string registries, full type-checker support, and upfront validation via `python -m firebox plan`. |
| <span class="fb-dot"></span>**Automatic reverse teardown** | Every service, event listener, context manager, and task registered on `ctx` is undone in reverse order when a plugin unmounts or fails. |
| <span class="fb-dot"></span>**Typed event bus** | Five dispatch semantics enforced by base class: `Told` (`emit`, `parallel`), `Asked[R]` (`serial`, `bail`), and `Around[R]` (`waterfall`). |
| <span class="fb-dot"></span>**Live updates & supervision** | Mutate running deployments (`add`, `remove`, `replace`, `apply`, `SIGHUP`), auto-restart failing plugins with `supervisor`, and hot-reload changed source files with `hmr`. |
| <span class="fb-dot"></span>**Multi-tenant isolation** | Mount recursive plugin groups and isolate an entire tenant's services and stores with one line: `isolate: true`. |

## The plugin context

A plugin subclasses `Plugin` (or `Plugin[MyConfig]` for Pydantic-validated settings; unknown config keys are rejected) and implements `async def mount(self, ctx: Context) -> None`:

| Method / Attribute | Behaviour |
|---|---|
| `ctx.get(Service)` | Retrieve a declared dependency. Shared across the kernel by default unless isolated into a realm via `isolate`. |
| `ctx.provide(Service, value)` | Register a singleton service until unmount. |
| `ctx.provide(Service, factory=make)` | Register a per-consumer factory (receives consumer metadata and intercepted settings). |
| `ctx.later(Service)` | Declare that a provided service will be registered after `mount()` returns. |
| `ctx.intercept(Service, settings)` | Attach scoped configuration to uses of `Service` within this group and its descendants. |
| `await ctx.enter(cm)` | Enter a sync or async context manager; exit automatically on unmount. |
| `ctx.defer(fn)` | Register a sync or async cleanup callback to run on unmount. |
| `ctx.ready(fn)` | Run a callback after all plugins have mounted and before tasks start. |
| `ctx.spawn(run, stop=...)` | Start a background task after mount; stops cleanly with `ctx.grace` before any plugin unmounts. |
| `ctx.on(Event, listener)` | Register an event listener until unmount (`prepend=True` inserts first). |
| `ctx.events` | Event bus for the plugin's group. |
| `await ctx.group(plugins)` | Mount a child plugin group dynamically. |
| `ctx.home` | Handle to the enclosing group (`add`, `remove`, `replace`, `apply`, `finish`, `fail`). |

See the full [Kernel Reference](kernel.md) for event dispatch rules, groups and realms, live updates, supervision, HMR, deployment files, and design lineage.

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](../LICENSE) for the full text.

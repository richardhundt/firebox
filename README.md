# Firebox

A small kernel for Python applications that are made of plugins.

A plugin says which services it needs and which it provides. Firebox finds the order, mounts each plugin, and undoes what each did when it is unmounted. Plugins signal each other by typed events, a plugin can mount a group of plugins with services of their own, and a deployment is a YAML list of entries with patches over it.

It is about 1,300 lines over `asyncio`, Pydantic and PyYAML, and it knows nothing of what is built on it.

## Install

```bash
pip install firebox
```

Python 3.13 or later.

## A plugin, a service, an event

```python
from dataclasses import dataclass

from firebox import Context, Plugin, PluginConfig, Told


class NameList:
    """A service: the names that are greeted."""

    def __init__(self, names: list[str]) -> None:
        self.names = names


@dataclass(frozen=True)
class Greeted(Told):
    """An event is an object, and its class says how it is fired: this one tells."""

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
# firebox.yml: the order does not matter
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

The same is in [`examples/greeter`](https://github.com/richardhundt/firebox/tree/main/examples/greeter), with a patch to lay over it.

## What there is

| | |
|---|---|
| **Service** | A thing that one plugin provides and others need, named by its type |
| **Plugin** | Says what it needs and provides, has settings that are a Pydantic model, and mounts |
| **Context** | What a plugin is handed. What it does through it is undone when the plugin is unmounted: a service provided, a context manager entered, a listener, a task. |
| **Task** | `ctx.spawn(run, stop=...)`. Tasks start when every plugin is mounted, and each has ended before any plugin is unmounted. |
| **Event** | A plugin listens with `ctx.on`. An owner fires to tell (`Told`), to ask (`Asked`), or to let a listener put itself around what it does (`Around`). The class of an event says which, and a listener of the wrong shape is refused when it is put on. |
| **Group** | Some plugins that a plugin mounts under itself, with services of their own: a need is met in the group, or else above. The means for a bundle, a tenant with stores of its own, or a part that comes and goes while the rest runs. |
| **Deployment file** | A YAML list of entries, each a plugin with its settings, with patches laid over it by id. A plugin is named `module:Class`, or by an entry point of the group `firebox.plugins`. |

[docs/kernel.md](https://github.com/richardhundt/firebox/blob/main/docs/kernel.md) is the reference: each part, the rules that the tests hold, the design choices, a comparison with Cordis, and the limits.

## Around another part

An event that is `Around` lets a plugin change what another part does, without that part knowing the plugin:

```python
@dataclass(frozen=True)
class Charging(Around[Receipt]):
    order: Order

# the owner of the event: with no listener this is charge(order) and nothing else
receipt = await ctx.events.waterfall(Charging(order), lambda charging: charge(charging.order))

# a plugin of somebody else's
async def checked(charging: Charging, next: Next) -> Receipt:
    if suspicious(charging.order):
        return Receipt.refused()              # does not go on: the charge is not made
    return await next()

ctx.on(Charging, checked)
```

Firebox keeps a plugin from nothing. Whoever writes such a listener, and whoever names its plugin in a deployment, answers for what it does. A deployment says in its log who listens to what when it starts.

## Develop

```bash
python -m venv .venv && .venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest
```

The tests use no mocks: each mounts real plugins. A rule in the reference has a test of the same number.

## Where it comes from

Firebox was written as the kernel of a larger system, and was made a project of its own when it turned out to be general. It follows Cordis, a plugin framework for JavaScript, in its vocabulary and in the five ways of firing an event; none of Cordis's code is used.

## Licence

Apache License 2.0. See [LICENSE](https://github.com/richardhundt/firebox/blob/main/LICENSE).

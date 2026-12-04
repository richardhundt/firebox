# The kernel

In Firebox everything is a plugin. The kernel is the entry point of your application. The kernel's job is to compose your application by reading a YAML config file, mount and life-cycle plugins defined therein. It supports both spatial and temporal composition, so that components can be mounted and unmounted at runtime. This makes it suitable for implementing control planes that can host and run resources or evolving a running system without downtime.

This is the reference: what each part does, the rules and their tests, the design choices, and the limitations. [The README](../README.md) is the shorter way in, and `examples/greeter` is a deployment to run.

## What it is

```python
class Routes(Plugin[RoutesConfig]):
    needs = (App,)

    async def mount(self, ctx: Context) -> None:
        await ctx.enter(ctx.get(App).include(router))      # taken away again at unmount
```

```yaml
# firebox.yml
- id: store
  name: shop:Store
  config:
    directory: data
- id: app
  name: shop:WebApp
- id: routes
  name: shop:Routes
- id: server
  name: shop:Server
  config:
    port: 8765
```

```bash
python -m firebox plan firebox.yml     # what would be mounted, in which order
python -m firebox run firebox.yml      # mount, run until a task ends, unmount
```

| Concept | What it is |
|---|---|
| **Service** | A thing that one plugin provides and others need. It is named by its type. |
| **Plugin** | A class that says what it needs and what it provides. Its settings have a type of their own, and its one step is `mount`. |
| **Context** | What a plugin is handed. Everything the plugin does through it is undone when it is unmounted. |
| **Group** | Some plugins that a plugin mounts under itself, with services of their own. The kernel is the group at the top. |
| **Event** | How the parts of a deployment signal each other. A plugin listens; whoever owns a thing fires its events, to tell, to ask, or to let a listener put itself around what it does. |
| **Kernel** | Mounts the plugins in the order of what they need, notifies each plugin when all are mounted, and starts their tasks. Stopping is the reverse: first the tasks end, then the plugins are unmounted. |
| **Deployment file** | A YAML list of entries: `id`, `name`, `config`. A root file, plus patch files applied over it by id. |

Firebox knows nothing of what is built on it. A library becomes mountable by a plugin *beside* it: the library itself need not know that there is a kernel.

## Starting and stopping

| | Starting, in this order | Stopping, in this order |
|---|---|---|
| 1 | Each plugin is mounted, in the order of what it needs. | The tasks end, the last one first. |
| 2 | Each plugin is notified that every plugin is mounted: `ctx.ready`. | Each plugin is unmounted, the last one first. That undoes what it did when it was mounted, and what it did when it was notified. |
| 3 | The tasks start. | |

**The tasks end before any plugin is unmounted.** A task never runs on what another plugin has taken away already. A server does not serve a route whose plugin closed what the route reads.

**The grace period.** `Kernel(plugins, grace=10.0)`, or `--grace` from a shell. When the kernel stops, a task is asked to end and has the grace to do so. Then it is cancelled, and has the grace again. A task that still has not ended is left behind, with an error in the log, and the rest is unmounted all the same. Without a limit, one task whose `stop` call never returns would keep every store open for ever.

## A plugin and its context

| Member | What |
|---|---|
| `needs`, `provides` | The services that it must be given, and the ones that it gives, each a type. The kernel reads both before anything is mounted. |
| `Plugin[SomeConfig]` | The type of its settings: a subclass of `PluginConfig`, which is a Pydantic model. The kernel makes the settings from the entry's `config`, and refuses a member that is not known. A base shared by several plugins takes a parameter for the settings, defaulting to the base's own. So: `class Role[C: RoleConfig = RoleConfig](Plugin[C])`, and then `class Agent(Role[AgentConfig])`. |
| `async mount(ctx)` | Its one step. |
| `ctx.get(Service)` | A service that it says it needs: the one of its own group, or else the one of the nearest group above. |
| `ctx.provide(Service, it)` | Give a service that it says it provides, until it is unmounted. |
| `await ctx.enter(managed)` | Enter a context manager, plain or async; leave it at unmount. |
| `ctx.defer(undo)` | Call a function, plain or async, at unmount. |
| `ctx.ready(call)` | Call a function, plain or async, when every plugin is mounted and before any task starts. This is where a plugin uses what the others registered. What it does through its context there is undone at unmount, like the rest. |
| `ctx.spawn(run, stop=...)` | Run a coroutine as a task. Tasks start when every plugin is mounted and notified. When the kernel stops, `stop` is called and the task has the grace to end before it is cancelled; with no `stop` it is cancelled at once. Every task ends before any plugin is unmounted. |
| `ctx.on(Event, listener)` | Register a listener for one event class until unmount; `prepend` puts it first ("Events"). |
| `ctx.events` | The events of the plugin's group. A plugin fires its own events here. |
| `await ctx.group(plugins)` | Mount some plugins as a group under this one ("Groups"). |
| `ctx.id`, `ctx.name`, `ctx.root` | The id of its entry; the id with the names of its groups, `acme/store`; and the directory that a path in the settings is taken from. |
| `ctx.grace` | How long a task has to end when it is asked to. A plugin hands it on to what it runs, so that both give up together. |

## Groups

Plugins can be bundled into a group. A group can be mounted at the root, or by another plugin, so a subtree of functionality composes into the application recursively: a group's own members can mount groups in turn. What a group provides is its own, and the group mounts and stops as a unit. Use a group for a tenant with its own stores, and for a component that starts and stops while the rest of the application runs.

```yaml
- {id: app, name: shop:WebApp}
- id: acme
  name: group
  config:
    root: tenants/acme            # what a path in the settings of its entries is taken from
    include: tenant.yml           # a list of entries, written once
    entries:                      # applied over the included ones by id, as a patch is
      - {id: store, config: {directory: orders}}
- id: globex
  name: group
  config: {root: tenants/globex, include: tenant.yml}
```

```python
class Tenants(Plugin[TenantsConfig]):
    async def mount(self, ctx: Context) -> None:
        for name in self.config.names:
            self.groups[name] = await ctx.group(plugins(self.entries(name)), name=name, root=ctx.root / name)
```

| | The rule |
|---|---|
| **Needs** | A plugin finds a service in its own group first, and in the nearest group above if its own has none. |
| **Collisions** | Two plugins of one group that provide one service are a `Clash`. Two groups side by side are not. |
| **Shadowing** | When a group provides a service that a group above also provides, the group's own takes its place: for its plugins, and for the groups below it. The log says so: `'acme/store' provides Store for its group, in place of the one above`. |
| **Events** | An event is heard along its line: in the group that fired it, in the groups above it, and in the groups below it, the topmost first. Never in a group beside it. So a listener at the top hears every group, and a plugin in a group hears what is fired at the top. |
| **Lifetime** | A group mounted while the kernel is starting is part of the start: every plugin of every group is mounted before any is notified, and notified before any task begins. A group mounted while the kernel runs is notified at once, and its tasks begin at once. A group is stopped with the plugin that mounted it, or sooner by `group.stop()`: its tasks end, its plugins are unmounted, and nothing else is touched. |
| **Names** | A plugin of a group is named with its group, in the log and in what is refused: `acme/store`, `acme/eu/store`. |

**The kernel is the group at the top.** `Kernel` is a `Group` with nothing above it, and with `run`. Every rule of the kernel holds within a group as it holds at the top.

**Groups as tenants.** A group whose plugins keep their stores under the group's own directory is a tenant: no row of any store records an owner, and no query filters by one.

**A plugin that mounts a group must declare what the group needs from above,** so that the kernel mounts it after whatever provides that. `Plugin.needed(root)` is `needs` unless a plugin says otherwise. The plugin `group` says it from its entries by itself; a plugin of your own that mounts groups names it in `needs`.

**The plugin `group`** mounts a list of entries: the `entries` of its settings, or those of the file that `include` names, with `entries` applied over them by id. `root` is the directory that a path in the settings of its entries is taken from; with none, it is as for the group above. `GroupOf` is its class, and a plugin that does more with its group is a subclass.

## Events

How the parts of a deployment signal each other.

```python
@dataclass(frozen=True)
class OrderPlaced(Told):               # an event is an object; its class names it,
    order: Order                       # and says how it is fired

class Mailer(Plugin):
    async def mount(self, ctx: Context) -> None:
        ctx.on(OrderPlaced, self.mail) # until this plugin is unmounted

await ctx.events.parallel(OrderPlaced(order))      # whoever owns the event fires it
```

Whoever owns a thing fires its events. There are five ways of firing, and the class of an event says which are its own:

| An event that is | Is fired with | What that does | A listener takes |
|---|---|---|---|
| `Told` | `emit` | Every listener, in order. Nothing is awaited. | The event |
| | `parallel` | Every listener, in order; what they return is awaited together. A listener that raises does not stop the others; the errors are raised to the caller as one `ExceptionGroup`. | |
| `Asked[R]` | `serial` | In order, each awaited, until one answers | The event |
| | `bail` | In order, nothing awaited, until one answers | |
| `Around[R]` | `waterfall` | Each listener is around the next, and the last is around what the owner would have done | The event and `next` |

A listener's signature is fixed by the event class it listens to. The check runs at two points: by a type checker where the code is statically typed, and by `on` when a plugin is mounted. A listener of the wrong shape is refused, and so is an event fired in a way its class does not define (KERNEL-16). `R` is the answer or the result: `class Charging(Around[Receipt])`.

`ctx.events.once(Event, listener)` registers a listener for the next event of that class alone.

A listener of a waterfall is handed the event and `next`:

```python
async def around(charging: Charging, next: Next) -> Receipt:
    receipt = await next()                       # the rest, and at last what the owner would have done
    return receipt                               # or something else; or do not call next at all
```

`next()` hands on the event unchanged, and `next(another)` hands on a new event instead; an event is never changed in place.

**Interception.** An event that is `Told` only tells: the owner waits on nothing. A waterfall is different: there a plugin changes what another part does. It may change what is handed on, change what comes back, or not go on at all — and then what the owner would have done is not done. Firebox protects a plugin against none of this. Whoever writes such a listener, and whoever names its plugin in a deployment, answers for what it does.

**Startup logging.** The program's log has a line for each listener, by the name of its plugin: `'mailer' listens to OrderPlaced`, `'fraud' is around Charging`, `'tax' answers RateFor`.

## A deployment file

A list of entries, composed from a root and patches.

| Member of an entry | |
|---|---|
| `id` | The name of the entry. A patch finds an entry by it, and a plugin has it as `ctx.id`. |
| `name` | The plugin. `module:Class` is a class by its module. A short name is an entry point of the group `firebox.plugins`, which a package gives its plugins in its own project file; firebox's own is `group`. In a patch the member can be left out, and the plugin already at that id stays. |
| `config` | The plugin's settings. |
| `disabled` | `true`: the entry is not mounted. |

```toml
# the project file of a package that has plugins
[project.entry-points."firebox.plugins"]
store = "shop:Store"
```

**Patches.** `load("firebox.yml")` reads the root, then `firebox.patch.yml` beside it when there is one, then each patch that is named, in that order. The patch beside the root is named after it: `shop.patch.yml` goes with `shop.yml`. A patch entry whose id is already there changes that entry. An object in `config` is applied over the object that is there, member by member; anything else, a list too, takes the place of what was there. An entry with a new id is added. So what is the same everywhere is in the root, and a machine's own port and directory are in a patch.

**A patch that names another plugin for an id keeps the settings that are there.** A patch applies new settings over the old; it does not make them again, and it takes no member away. So the new plugin is made from the `config` of the plugin before, and one member that it does not know is enough to refuse the entry: `BadEntry: the settings of 'store' (shop:Memory) do not fit`. To put another plugin in the place of one, a patch disables the entry and adds an entry with another id:

```yaml
- id: store               # the root's store is disabled
  disabled: true
- id: memory-store        # and another provides the same service
  name: shop:Memory
```

`plan` shows the entries as they are composed, before `run` would refuse one.

**No secrets in deployment files.** A setting names where a secret is — the name of an environment variable, or a file — and not the secret. Nothing in the kernel enforces this.

## Rules

Each rule has a test of the same number in `tests/`.

| Rule | |
|---|---|
| KERNEL-1 | Plugins are mounted in the order of what they need, however they are listed, and unmounted in the reverse. Plugins that need nothing of each other keep the order in which they are listed. |
| KERNEL-2 | What cannot be put in order is refused before anything is mounted: a need that no plugin provides (`Unmet`), two plugins that provide one service (`Clash`), plugins that need each other in a circle (`Cycle`). |
| KERNEL-3 | A plugin gets what it says it needs and provides what it says it provides, and nothing else (`NotDeclared`). One that does not provide what it says is `NotProvided`. |
| KERNEL-4 | What a plugin did through its context is undone at unmount, the last thing first. |
| KERNEL-5 | A mount that fails is undone, the plugins before it are unmounted, and the error is raised. The plugins after it are not mounted. |
| KERNEL-6 | A task starts when every plugin is mounted, and each task has ended before any plugin is unmounted; the task that started last ends first. `run` waits for the task that ends first, unmounts everything, and raises what that task raised. With no task, there is nothing to run. |
| KERNEL-7 | A kernel can be started again after it stopped. A service is provided once at a time. |
| KERNEL-8 | Stopping does not wait for ever. A task that does not end within the grace after being asked to end is cancelled, and that is logged as a warning; the cases tested are a `stop` that does nothing and a `stop` that never returns. A task that does not end when it is cancelled is left behind after the same time, logged as an error. The rest is unmounted all the same. |
| KERNEL-9 | A plugin is notified when every plugin is mounted, in the order of mounting and before any task starts; the call may be a coroutine. What it did then is undone at unmount. A call that fails is treated as a mount that fails: no task starts, everything is unmounted, and the error is raised. A call is made once for each start. |
| KERNEL-10 | A listener hears the events of one class, in the order of listening, or before the others with `prepend`, until it is taken away. One that is taken away while an event is being fired does not keep the next from hearing. |
| KERNEL-11 | `emit` tells each listener and awaits nothing: a coroutine function is refused, and what a listener raises is raised. `parallel` runs every listener whatever another raises, awaits what they return together, and raises the errors to the caller as one `ExceptionGroup`. |
| KERNEL-12 | `serial` and `bail` ask in order until one answers with something other than `None` or `False`: that is the answer, and the rest are not asked. `serial` awaits; `bail` does not. |
| KERNEL-13 | A waterfall puts each listener around the next: the first outermost, and the last around what would have been done. A listener hands on the event or another in its place, changes what comes back, or does not go on, and then nothing after it runs. With no listener it is what would have been done and nothing else. |
| KERNEL-14 | A plugin listens through its context until it is unmounted, and the log of the program says that it listens to an event, answers it, or is around it. The plugins of a kernel have one set of events, and to listen needs no service. |
| KERNEL-15 | A mount that fails leaves no listener. |
| KERNEL-16 | The class of an event says how it is fired and what a listener takes: it is `Told`, `Asked` or `Around`, and only one. A listener of another shape is refused when it is registered; an event that is fired in a way of another kind is refused; a class that is none of the three is no event. |
| KERNEL-17 | A plugin mounts a group of plugins under itself. They are mounted in the order of what they need, each named with its group. While the kernel starts, they are notified and their tasks begin with everybody's, and each task has ended before any plugin is unmounted. The group is stopped with the plugin that mounted it. `run` waits on the tasks of the groups too. |
| KERNEL-18 | What a group provides is its own. A need is met in the group, or else in the nearest group above. Two groups side by side each provide the same service. A group that provides what is provided above has its own in place of it, and the log says so. A need that neither the group nor any group above provides is `Unmet`, and nothing starts. |
| KERNEL-19 | A group that is mounted while the kernel runs is notified and begins at once, and is stopped by itself with nothing else touched. One whose mount fails is undone, and the kernel runs on. |
| KERNEL-20 | An event is heard along its line: in the group that fired it, above it and below it, the topmost first, and never in a group beside it. In a waterfall the topmost listener is outermost. A stopped group receives no more events. |
| KERNEL-21 | The plugin `group` mounts a list of entries as a group: its own, or those of a file with its own applied over by id. It needs what its entries need from above, so it is mounted after that; a path in the settings of its entries is taken from the group's directory. `plan` shows the entries of each group under it. |

| Rule | |
|---|---|
| CONFIG-1 | A deployment is a YAML list of entries. A member that is not known, an entry with no id, and an id twice in one file are refused (`BadEntry`). A file with nothing in it has no entry. |
| CONFIG-2 | A patch changes an entry by its id, and adds one with a new id. The name stays unless the patch gives one. An object is applied over member by member; a list takes the place of a list; a patch can disable an entry. The settings stay under a patch that gives another name. |
| CONFIG-3 | The patch beside the root is applied first, then each named patch, in order. |
| CONFIG-4 | A name is a plugin by an entry point of `firebox.plugins`, or by `module:Class`. What is not there, and what is no plugin, is refused. The settings of a plugin are the ones that its class is written with, also through a base of several plugins. `member("module:name")` gives any member of a module, for a setting that names a function. |
| CONFIG-5 | Each entry is a plugin with its settings, under its id. Settings that do not fit and an entry that names no plugin are refused, with the id. An entry that is disabled is not mounted. A path in the settings is taken from the root of the kernel. |
| CONFIG-6 | `plan` prints the plugins in the order of mounting, with what each needs and provides. `run` mounts, runs and unmounts, and says what it refused. (`run` also writes what the plugins log, from `--log` up; no test holds that.) |
| CONFIG-7 | From a shell, a path in the settings is taken from the directory of the root file, wherever the command is run from; and the grace is the one of the command, ten seconds when none is given. |

## Design choices

| Choice | Why, and what it costs |
|---|---|
| **`needs` and `provides` are written on the class,** and the order is found before anything is mounted. | A deployment that cannot work is refused whole, with a sentence, before a store is opened. The cost: nothing appears later within a group; a plugin cannot wait for a service. |
| **A service is named by its type.** | `ctx.get(App)` is checked by a type checker, and a name cannot be written wrong. The cost: two services of one type need two types, or two groups. |
| **`ctx.get` gives only what the plugin says it needs.** | So the order that the kernel found is the true one. |
| **A task starts when every plugin is mounted.** | A server then serves an app that has the routes of each plugin, whatever the order of the list. |
| **`ctx.ready`, and not a second kind of mount.** | A plugin that needs what the others registered reads it there, so the order of the entries does not matter. The cost: one more moment at which a deployment can fail before it starts. |
| **The tasks end before any plugin is unmounted.** | A task never runs on what was taken away. The cost: a plugin cannot have its task outlive the unmounting of a later plugin. |
| **One grace for the whole kernel,** given to a task twice: once after it is asked, once after it is cancelled. | One number to set. The cost: a plugin cannot have more time than the others. |
| **A task that will not end is logged and left behind,** and the unmounting goes on. | The stores of the other plugins are still closed. Raising instead would hide the error that led to the unmounting. The cost: the process can end with that task still there. |
| **Plain `asyncio`:** `asyncio.timeout` around the asking, `asyncio.wait` with a time for the task. Not a task group. | A task group cancels its tasks together. Here each task is first asked to end, one after the other, and has the grace. |
| **What a group provides is its own, always.** | Isolation is the default, so there is no word that a plugin can forget. The cost: a service that every group is to share is provided above them. |
| **A group that provides what is provided above has its own in place of it,** and the log says so. | It is how a group has its own store or its own sign-in under a shared server. |
| **An event is named by its class, and the class says how it is fired.** | A listener is typed, its shape is known when it is registered, and an owner's events are found in its module. The cost: an owner does not fire one event in two ways. |
| **`emit` and `bail` refuse a coroutine function.** | What it returned would never run. |
| **Entry points for short names; `module:Class` for the rest.** | A package names its plugins once, and a deployment's own module needs no package. The cost: every application in one environment shares the group `firebox.plugins`. |
| **The patch beside the root is read without being named.** | A machine's own settings need no flag. The cost: a file that is read because of its name. `plan` shows the result. |
| **A list in a patch takes the place of the list.** | There is no good rule for overlaying one list on another. |
| **A path in the settings is taken from the directory of the root file.** | A deployment can be moved as a directory. |
| **YAML is read with `safe_load`.** | A deployment file is data, and makes no object of Python. |

## Compared with Cordis

Firebox follows [Cordis](https://github.com/cordiverse/paper) (npm package `cordis`, MIT), a plugin framework for JavaScript maintained by the cordiverse organization, in its vocabulary and in the five ways of firing an event. None of its code is used.

| In Cordis | Here |
|---|---|
| A service on the context, with what a plugin injects | A service named by its type, with `needs` and `provides` |
| `ctx.on(name, listener, {prepend})`, removed when the plugin unloads; `once` | `ctx.on(Class, listener, prepend=)`, removed at unmount; `ctx.events.once` |
| An event is a name, typed by an interface that plugins add to | An event is an object of a class of its owner's: a dataclass that is `Told`, `Asked` or `Around` |
| `emit`, `parallel`, `serial`, `bail`, `waterfall`, chosen by whoever fires, each time | The same five, and the class of the event says which. `emit` and `bail` refuse a coroutine function. |
| In a waterfall, `next()` takes nothing, and a listener changes the arguments in place | `next()` or `next(another)` |
| Every plugin is in a tree, and a service is the whole tree's unless a subtree is isolated for it by name (`ctx.isolate`) | A service is its group's and the groups' below: what is beside is never seen, and nothing has to be named |
| A plugin is loaded and unloaded while it runs, and whoever injects its service is started again | A group is mounted and stopped while the kernel runs. Within a group nothing comes or goes. |
| A group of entries, and `include` for a file of entries with patches over it, which it also writes back | The plugin `group`, with `include` and `entries`. Nothing is written back. |
| Reading a service is itself a waterfall, so a plugin can put itself around any service | Not built |
| `ctx.intercept(name, config)`: settings for a service within a scope | Not built: a patch of the deployment file changes settings |
| Events about the framework itself: a listener registered, an event fired, a plugin's state | Not built: the log says who listens to what |

## Limitations

- **Python resolves the deployment's own module names from the current directory, not from the directory of the root file.** `shop:Store` works only when Python's search path includes the `shop` module, which is why the examples are run from their own directories. Paths in plugin settings are resolved relative to the root file; module names are not.
- **The grace period covers tasks only.** A task that will not stop is cancelled when its grace expires. The other undos have no such protection: a deferred callback or a context-manager exit that never returns blocks the unmounting for ever.
- **Plugins are trusted, not sandboxed.** A plugin runs with the full access of the process. It can reach any store or secret the process can reach, and it can change other parts of the application directly, bypassing events.
- **Patches can override settings, but not remove them.** A patch that swaps the plugin under an id keeps the settings already there, so the new plugin must accept them. If it does not, disable the entry and add a separate one ("Patches").
- **Plugins inside a running group cannot be added or removed.** Groups themselves come and go as a unit ("Groups").
- **`run` watches only the tasks that exist when the kernel finishes starting.** A task in a group mounted later is not watched: when that task ends, the kernel keeps running.
- **A plugin of your own that mounts groups must declare in `needs` what the group requires from above.** The kernel resolves the mount order from declarations alone, so a plugin that forgets may be mounted before the service exists, and its group will find nothing above it. The built-in `group` plugin derives its declaration from its entries and cannot forget ("Groups").
- **The result type of `Asked[R]` and `Around[R]` is a hint, not a check.** Neither the runtime nor a type checker enforces `R` against what a listener returns. The listener's signature is enforced (KERNEL-16).
- **`plan` cannot show which listeners a deployment registers.** Listeners are registered when their plugins mount, and `plan` mounts nothing. The startup log lists them ("Events").
- **A bundle is only a file of entries that a `group` includes.** Firebox does not install bundles from packages, and it never writes a deployment file back.
- **Firebox does not check whether a plugin is compatible with its version.**
- **The no-secrets rule is a convention.** Firebox does not inspect settings for secrets.

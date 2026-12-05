# The kernel

In Firebox everything is a plugin. The kernel is the entry point of your application. It composes the application: it reads a YAML deployment file, mounts the plugins that the file lists, and manages their lifecycle. It supports both spatial and temporal composition, so components can be mounted and unmounted at runtime. This makes it suitable for control planes that host and run resources, and for changing a running system without downtime.

This is the reference: what each part does, the rules and their tests, the design choices, and the limitations. A reference such as (KERNEL-8) points to a numbered rule in the "Rules" section. [The README](../README.md) is the shorter way in, and `examples/greeter` is a deployment to run.

## What it is

```python
class Routes(Plugin[RoutesConfig]):
    needs = (App,)

    async def mount(self, ctx: Context) -> None:
        await ctx.enter(ctx.get(App).include(router))      # removed again at unmount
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
python -m firebox run firebox.yml      # mount, run until it is stopped, unmount
```

| Concept | What it is |
|---|---|
| **Service** | An object that one plugin provides and other plugins need. Its type identifies it. |
| **Plugin** | A class that declares the services it needs and the services it provides. Its settings are a Pydantic model, and it has one lifecycle method, `mount`. |
| **Context** | The object that the kernel passes to `mount`. When a plugin is unmounted, the kernel undoes everything that the plugin did through its context. |
| **Group** | A set of plugins that a plugin mounts under itself. It mounts and stops as a unit. The kernel is the top-level group. |
| **Realm** | Where a service is kept. By default the whole kernel shares one realm for each service. An entry can give a service a realm of its own, or a realm that it shares with other entries by name. |
| **Event** | A typed object that one plugin fires and other plugins listen to. The event's class decides how it is fired: it notifies listeners (`Told`), asks them for an answer (`Asked`), or lets them wrap an operation (`Around`). |
| **Kernel** | Mounts each plugin when the services that the plugin needs are provided, calls each plugin's `ctx.ready` callbacks when the start has settled, and starts their tasks. It stops in the reverse order: first the tasks end, then the plugins are unmounted. |
| **Deployment file** | A YAML list of entries, each with `id`, `name` and `config`. A deployment is a root file plus patch files that are applied over it by id. |

Firebox has no knowledge of the application that is built on it. To make a library mountable, write a plugin next to it: the library itself does not have to know about the kernel.

## Starting and stopping

| | Starting, in this order | Stopping, in this order |
|---|---|---|
| 1 | The kernel mounts each plugin as soon as the services that the plugin needs are provided. Plugins that do not depend on each other are mounted side by side. | The kernel ends the tasks, the last one first. |
| 2 | When no plugin is being mounted any more, the kernel calls each `ctx.ready` callback. | The kernel unmounts the plugins one after another, the last one first. Unmounting undoes everything that the plugin did in `mount` and in its `ctx.ready` callbacks. |
| 3 | The kernel starts the tasks. | |

**A plugin that cannot be mounted does not stop the start.** A plugin whose service no plugin provides is `inactive`, and it is mounted when the service arrives. A plugin whose `mount` raises is `failed`. In both cases the kernel logs what is wrong and mounts the other plugins. The one thing that a start refuses is two plugins that provide the same service: it raises `Clash` before it mounts anything.

**A strict run treats such a plugin as an error.** `python -m firebox run --strict`, or `Kernel.run(strict=True)`, ends the run with `NotActive` when a plugin is not active after the start, and the error names each such plugin and why. A strict run also ends when a plugin fails later, unless a listener takes responsibility for it. `Kernel.start(strict=True)` does the same for a program that starts a kernel itself: it starts no task, unmounts everything again and raises `NotActive`, whose cause is the error of the first plugin that failed. Use it for a deployment in which every plugin must be mounted. `python -m firebox plan` reports, without mounting anything, each plugin that would wait.

**A run lasts until it is ended.** `Kernel.run` starts the kernel, waits, and stops it. These end the wait:

| What ends a run | Result |
|---|---|
| A plugin calls `ctx.home.finish()` | `run` returns. A deployment that runs to completion, such as a batch job, calls it when its work is done. |
| A plugin calls `ctx.home.fail(error)` | `run` raises the error, after everything is unmounted. |
| `SIGINT` (Ctrl-C) or `SIGTERM` under `python -m firebox run` | Everything is unmounted, and the command exits with status 0 (CONFIG-14). |
| A program cancels the task that awaits `run` | Everything is unmounted. |
| Under `strict`: a plugin fails, and no listener takes responsibility | `run` raises the plugin's error ("Failures and supervision"). |

A task that ends by itself does not end the run, and its plugin stays active. A kernel whose plugins have no task runs as well (KERNEL-6, KERNEL-28).

**The tasks end before any plugin is unmounted.** A task that ends when it is stopped never uses a service that another plugin has already torn down. For example, a server does not serve a route after the route's plugin has closed the store that the route reads. The one exception is a task that ignores cancellation, which the kernel leaves behind (see the next paragraph).

**The grace period.** Set the grace period, in seconds, with `Kernel(plugins, grace=10.0)` or with `--grace` on the command line. When the kernel stops, it calls a task's `stop` function, and the task has the grace period to end. If the task has not ended by then, the kernel cancels it, and the task has the grace period again. A task that still has not ended is left behind: the kernel logs an error and unmounts the rest. `kernel.left()` names the tasks that were left behind and are still running, and `python -m firebox run` then ends the process itself (CONFIG-8). Without a time limit, one task whose `stop` call never returns would keep every store open for ever.

## A plugin and its context

| Member | What it does |
|---|---|
| `needs`, `provides` | The service types that the plugin needs, and the ones that it provides. The kernel reads both to resolve the mount order. |
| `Plugin[SomeConfig]` | The type of the plugin's settings: a subclass of `PluginConfig`, which is a Pydantic model. The kernel validates the entry's `config` against it, and raises `BadEntry` for an unknown key. A base class that several plugins share takes a type parameter for the settings, which defaults to the base's own settings class: `class Role[C: RoleConfig = RoleConfig](Plugin[C])`, and then `class Agent(Role[AgentConfig])`. |
| `async mount(ctx)` | The plugin's one lifecycle method. |
| `ctx.get(Service)` | Returns a service that the plugin declared in `needs`, from the realm in which the plugin reads that service. By default that is the realm that the whole kernel shares ("Realms"). It returns the service that the plugin was mounted against for as long as the plugin is mounted ("Changing a running group"). |
| `ctx.provide(Service, value)` | Provides a service that the plugin declared in `provides`, until the plugin is unmounted. Every plugin that needs the service gets `value`. The call returns a `Provision` ("Services"). |
| `ctx.provide(Service, factory=make)` | Provides the service through a factory. Each plugin that needs the service gets an object of its own ("Services"). |
| `ctx.later(Service)` | Says that the plugin provides a declared service after its `mount`, and returns the `Provision` to provide it with ("Services"). |
| `ctx.intercept(Service, settings)` | Attaches metadata to the use of a service by the plugins of this plugin's group and of the groups below ("Services"). |
| `await ctx.revise(config)` | Gives this plugin new settings, from the plugin itself ("Changing a running group"). |
| `await ctx.disable()` | Takes this plugin out of its group, from the plugin itself. |
| `await ctx.enter(manager)` | Enters a sync or async context manager, and exits it at unmount. |
| `ctx.defer(undo)` | Calls a sync or async function at unmount. |
| `ctx.ready(callback)` | Registers a sync or async callback. At a start, the kernel calls it when every plugin is mounted and before any task starts. For a plugin that is mounted later, the kernel calls it right after the plugin's `mount`. Do not use it to read once what other plugins registered with a service: a plugin that is mounted later is missed ("Services"). Everything that the callback does through the context is also undone at unmount. |
| `ctx.spawn(run, stop=...)` | Runs a coroutine as a task. Tasks start after every plugin is mounted and every `ctx.ready` callback has run. When the kernel stops, it calls `stop`, and the task has the grace period to end before the kernel cancels it. A task with no `stop` is cancelled at once. The kernel ends every task before it unmounts any plugin ("Starting and stopping"). |
| `ctx.on(Event, listener)` | Registers a listener for one event class until unmount ("Events"). With `prepend=True`, the listener is called before the listeners that are already registered. |
| `ctx.events` | The event bus of the plugin's group. A plugin fires its own events here. |
| `await ctx.group(plugins, name=..., root=...)` | Mounts a set of plugins as a group under this plugin, and returns the group ("Groups"). `name` is the group's name, which defaults to the plugin's id. `root` is the group's `ctx.root`, which defaults to the plugin's own. |
| `ctx.home.finish()` and `ctx.home.fail(error)` | End `Kernel.run`: `finish` without an error, and `fail` with *error*, which `run` raises ("Starting and stopping"). |
| `ctx.home` | The group that the plugin is in. A plugin adds, removes and replaces the plugins beside it here ("Changing a running group"). |
| `ctx.id`, `ctx.name`, `ctx.root` | `ctx.id` is the id of the plugin's entry. `ctx.name` is that id prefixed with the names of its groups, for example `acme/store`. `ctx.root` is the base directory for relative paths in the settings: on the command line, the directory of the root file (CONFIG-7). The kernel does not resolve those paths: a plugin joins each one to `ctx.root` itself. |
| `ctx.grace` | The grace period, in seconds. A plugin passes it on to a server or worker that it runs, so that both give up at the same time. |

## Groups

Plugins can be bundled into a group. A group can be mounted at the root, or by another plugin, so a subtree of functionality composes into the application recursively: a group's own members can mount groups in turn. A group mounts and stops as a unit. Use a group for a set of plugins that belong together, for a tenant with its own stores, and for a component that starts and stops while the rest of the application runs.

```yaml
- {id: app, name: shop:WebApp}
- id: acme
  name: group
  isolate: true                   # what this group's plugins provide is the group's own
  config:
    root: tenants/acme            # ctx.root for its entries: the base of relative paths in their settings
    include: tenant.yml           # a list of entries, written once
    entries:                      # applied over the included entries by id, as a patch is
      - {id: store, config: {directory: orders}}
- id: globex
  name: group
  isolate: true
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
| **Services** | A group does not hide what its plugins provide. A plugin of the top level, and a plugin of another group, can need a service that a plugin of a group provides. A group limits which plugins can read a service only when its entry gives the service a realm ("Realms" below). |
| **Collisions** | Two plugins that provide the same service in the same realm raise `Clash`, wherever they are in the kernel. Two groups whose entries have no `isolate` and that each provide the same service therefore raise `Clash`. Two groups can each provide the same service when each gives it a realm of its own. |
| **Events** | An event reaches the listeners of the group that fired it, of the groups above it and of the groups below it. The listeners of the topmost group are called first. An event never reaches a sibling group. So a listener at the top level hears every group's events, and a plugin in a group hears the events that are fired at the top level. |
| **Lifetime** | A group that is mounted while the kernel starts is part of the start: the kernel mounts every plugin of every group before it calls any `ctx.ready` callback, and it calls every callback before it starts any task. For a group that is mounted while the kernel runs, the kernel calls the callbacks and starts the tasks at once. A group stops when the plugin that mounted it is unmounted. The plugin can also stop it earlier by calling `stop()` on the group that `ctx.group` returned. In both cases the kernel ends the group's tasks and unmounts its plugins, and nothing outside the group changes. |
| **Names** | The name of a plugin in a group is prefixed with the group's name, in the log and in error messages: `acme/store`, `acme/eu/store`. |

**The kernel is the top-level group.** `Kernel` is a `Group` that has no group above it and adds `run`. Every kernel rule applies inside a group as it does at the top level.

**Realms.** Each service is kept in a realm. By default the whole kernel shares one realm for each service, so any plugin can need what any other plugin provides. An entry's `isolate` changes that for the entry's plugin and, when the plugin mounts a group, for the plugins of that group. `isolate` is a mapping from a service's type, written as `module:Class`, to the service's realm:

| `isolate` on an entry | Meaning |
|---|---|
| `{"shop.stores:Store": true}` | `Store` has a realm of this entry's own. Only the entry's plugin reads `Store` from that realm and provides it there. On a `group` entry, the plugins of the group and of the groups below it do. |
| `{"shop.stores:Store": eu}` | `Store` is in the realm named `eu`. Every entry of the kernel whose `isolate` gives `Store` the name `eu` shares that realm, wherever the entry is. A plugin whose entry does not name `eu` does not read `Store` from it. |
| `true`, on an entry that mounts a group | Every service that a plugin of the group provides has a realm of the group's own. A service that the group does not provide is read from the realm that the group inherits. |

A service that an entry does not name is in the realm that the entry inherits from the group above, and at the top that is the shared realm. A plugin that mounts a group in code passes the same mapping, or `True`, as `isolate`: `await ctx.group(plugins, isolate={Store: "eu"})`. The kernel logs a service that is provided outside the shared realm: `'acme/store' provides Store in a realm of its own`. `group.realm(Store)` returns the realm in which the plugins of a group read and provide `Store`; `None` is the shared realm (KERNEL-46, CONFIG-13).

**Groups as tenants.** To make a group a tenant, give its entry `isolate: true`, and have its plugins keep their stores under the group's own directory, `ctx.root`. Each tenant then has its own stores and services, the stores need no owner column, and no query has to filter by owner.

**A plugin that mounts a group needs nothing for the group.** Each plugin of the group waits for its own services, and the kernel mounts it once they are provided (KERNEL-22). The plugin that mounts the group declares only what it needs itself. A plugin that knows its group before it is mounted can return the group's plugins and root from `declared_group(root)`. At a start, the kernel then checks the plugins of that group for a `Clash`, and `plan` prints them. The built-in `group` plugin does this.

**The built-in `group` plugin** mounts a list of entries as a group. Without `include`, the list is the `entries` setting. With `include`, the list is the entries of the included file, with `entries` applied over them by id. `root` sets `ctx.root` for the plugins of the group, relative to the root of the group above; without `root`, the group uses the root of the group above. The plugin's class is `GroupOf`. Subclass it for a plugin that does more with its group.

## Changing a running group

A group's plugins can change while the group runs. The kernel is the top-level group, so this applies to the kernel too.

Each plugin of a group has a state:

| State | Meaning |
|---|---|
| `inactive` | Not mounted, because a service that the plugin needs has no active provider. |
| `loading` | The plugin's `mount` is running. What the plugin provides is not available yet. |
| `active` | Mounted, and what the plugin provides is available. |
| `unloading` | The plugin has stopped providing. It waits until no other plugin reads its services, and then the kernel undoes what the plugin did. |
| `failed` | The plugin's `mount` or a `ctx.ready` callback raised, or one of its tasks ended with an error. The kernel does not mount the plugin again until it is replaced. |

`group.states()` returns a dict from each plugin's id to a `Status`. A `Status` has three fields: `state` (a member of `State`), `waits` (the service types that an inactive plugin waits for) and `error` (the exception that a failed plugin failed with). `group.plugins` is a dict from each id to the plugin object, in the order of the entries.

The kernel keeps each plugin's state in step with the services that are provided:

- **It mounts an inactive plugin when every service in the plugin's `needs` has an active provider.** After the start, it then calls the plugin's `ctx.ready` callbacks and starts its tasks at once.
- **It unmounts an active plugin when a service that the plugin needs is no longer provided, or is now provided by another plugin.** A provider stops providing first, and it is unmounted after the plugins that read its services. An unmounted plugin becomes inactive, so the kernel mounts it again when its services are provided again.
- **A plugin keeps its services while it is unmounted.** `ctx.get` returns the service that the plugin was mounted against until the plugin's last undo has run, so a plugin can hand a connection back to a provider that is being removed.

**Each plugin runs its own transitions.** The kernel runs a task for each plugin that is being mounted or unmounted, and it has no lock over the whole kernel. A slow `mount` therefore delays only the plugins that depend on it, and a `mount` can wait for another task that changes the plugins. A transition that has begun runs to its end. The plugin then compares its services again: a plugin whose service went away while its `mount` ran is unmounted right after that `mount` (KERNEL-40 to KERNEL-43).

Four methods change the plugins of a group. A program calls them on the `Kernel` or on a group that `ctx.group` returned, and a plugin calls them on its own group, `ctx.home`.

| Method | What it does |
|---|---|
| `await group.add(id, plugin)` | Adds a plugin, and returns its state. Before it changes anything, it raises `Taken` for an id that the group already has, and `Clash` for a second provider of a service. A plugin whose service has no provider is added as `inactive`. |
| `await group.remove(id)` | Unmounts a plugin and takes it out of the group, after the kernel has unmounted the plugins that depend on it. Those plugins become inactive. |
| `await group.replace(id, plugin)` | Replaces the plugin under an id. The kernel mounts the dependents again against the new plugin. Replacing a plugin with itself restarts it, and clears a failure. |
| `await group.apply(plugins)` | Makes a new set of plugins the plugins of the group, with as little change as that takes. It returns what it added, removed, replaced and updated. |

For example, a plugin that logs every charge can be added to a running deployment and removed again:

```python
class Tap(Plugin):
    async def mount(self, ctx: Context) -> None:
        async def logged(charging: Charging, next: Next) -> Receipt:
            receipt = await next()
            logger.info("charged %s: %s", charging.order, receipt)
            return receipt

        ctx.on(Charging, logged)

await kernel.add("tap", Tap())       # the deployment keeps running
await kernel.remove("tap")           # the listener is gone again
```

**Each of the four returns when the change has settled.** The call waits until every plugin that was at rest when the call was made is at rest again. It does not wait for a transition that was under way before it: a plugin that is still being mounted does not hold up another change. `await kernel.quiet()` waits until no plugin of the kernel is in transition.

**A start and a later change follow the same rules.** A `mount` that raises makes the plugin `failed`: the kernel undoes what the plugin did, logs the error and keeps running, and `add` and `replace` return the state `failed` and do not raise (KERNEL-5, KERNEL-26). A plugin whose need no plugin provides is `inactive`, with the services that it waits for (KERNEL-2, KERNEL-23). The same holds for a plugin whose provider was removed: it waits until a plugin provides the service again (KERNEL-24).

**`apply` compares the new plugins with the present ones by id.** It adds a new id and removes an id that is gone. It leaves a plugin of the same class with equal settings alone. It asks a plugin of the same class with other settings to take them in place: the plugin overrides `async reconfigure(config)` and returns `True`. A plugin that does not is replaced, and so is a plugin of another class. `apply` raises `Clash` for the new set before it changes anything (KERNEL-38, KERNEL-39).

**A group takes its new entries in place.** A plugin that mounts a group, such as a `group` entry, stays mounted when its entries change. It applies the new entries to its own group by the same rules, and a group inside it does the same, so only the plugins that changed are unmounted. The kernel reads a file that the group includes again. The group plugin is replaced, with its whole group, only when one of its other settings changed, for example `root`. The result of `apply` names a plugin inside a group by its path, such as `acme/store`.

**An entry's `intercept` changes in place.** When the metadata that an entry carries for a service is all that changed, the kernel gives the mounted plugin the new metadata and unmounts nothing. The result lists the entry under `intercepted` (KERNEL-44).

**A plugin can revise its own entry.** `await ctx.revise(config)` gives the calling plugin new settings: the kernel applies them as `apply` would, in place or by a replacement of the same class. `await ctx.disable()` takes the calling plugin out of its group. After either, the kernel fires `PluginRevised`, with the new settings or with `None`. `python -m firebox run` writes the change into the deployment, so that the next start has it ("A deployment file"; KERNEL-45, CONFIG-12).

**Restarting failed plugins.** The kernel does not restart a failed plugin by itself. The `supervisor` plugin does, by a policy ("Failures and supervision").

**The order of mounting and unmounting.** Plugins that do not depend on each other are mounted side by side, in the order of the entries where nothing else decides. At a stop, the kernel unmounts the plugins one after another, in the reverse of the order in which they were mounted.

## Services

This section says how a service gets from the plugin that provides it to a plugin that needs it.

**A service must accept a registration at any time.** Plugins come and go while the kernel runs, so a provider cannot know when the last plugin has registered with its service. A service that other plugins register with, for example for routes, handlers or tools, must apply each registration when it is made, and it must remove the registration when the registering plugin is unmounted, whatever the order. A provider that reads its registrations once, in a `ctx.ready` callback or when its task starts, misses every plugin that is mounted later. After a `replace` it misses the plugins that depend on it as well, because the kernel mounts them after it. The Cordis paper makes this an obligation on the provider (section 3.4.2): the operations that a service offers must commute. Its example of a service that meets the obligation is a table in which each registration is an entry of its own. Its example of one that does not is an ordered chain of middleware.

**A service type is a class or a protocol.** `ctx.provide` checks that the object is an instance of the service type and raises `WrongService` when it is not. A `typing.Protocol` works as a service type, so a plugin can depend on an interface and not on an implementation. The kernel can check a protocol only if it is decorated with `@runtime_checkable`. For a protocol without that decorator, the kernel accepts any object and leaves the check to the type checker.

**One object for everyone, or one for each consumer.** The provider decides:

```python
ctx.provide(Store, store)             # every plugin that needs a Store gets this object
ctx.provide(Store, factory=make)      # each plugin that needs a Store gets make(consumer)
```

The kernel calls the factory when it mounts a plugin that needs the service. The factory can be a coroutine function. It receives one argument, `consumer`, which describes the plugin that the object is for:

| Member of `consumer` | What it is |
|---|---|
| `name` | The consuming plugin's name, prefixed with the names of its groups, for example `acme/store`. |
| `settings` | The metadata for this consumer's use of the service, as it is at the moment of the read (see "Metadata" below). |
| `defer(undo)` | Registers a function that the kernel calls when the consuming plugin is unmounted, after that plugin's own undos. |

For example, a provider gives each plugin a logger that carries the plugin's name:

```python
def make(consumer: Consumer) -> Logger:
    return Logger(consumer.name, level=consumer.settings.get("level", "info"))

ctx.provide(Logger, factory=make)
```

A consumer does nothing differently: it calls `ctx.get(Logger)`. A service that is made by a factory has no shared object, so `kernel.get(Logger)` raises `NotProvided`.

**Metadata.** A provider that is a factory can treat each consumer differently, by the metadata for that consumer's use of the service. `consumer.settings` is that metadata. The kernel merges it from three sources, and a later source wins over an earlier one:

| Source | Who sets it | How |
|---|---|---|
| Declared | The consuming plugin's class | `declares = {Logger: {"level": "info"}}` beside `needs` |
| Carried by a group | A plugin of the group, for the group and the groups below it; or the entry of the plugin that mounts the group | `ctx.intercept(Logger, {"level": "debug"})`, or `intercept:` on a `group` entry |
| Carried by the consumer's entry | The deployment file | `intercept:` on the consumer's entry |

Among the groups, the kernel merges from the top-level group down, so the nearest group wins. What a context carries wins over what the plugin declares, so a deployment can constrain a plugin without changing it.

**The metadata is read at each use.** `consumer.settings` is computed each time it is read. A provider that reads it when it is called therefore sees a change at once, and the consumer is not mounted again. A provider that copies it when the factory runs keeps the copy. A service that is one shared object has no consumer, so it cannot be given metadata for each caller: use a factory for a service that is to be intercepted (KERNEL-44).

**A hook for wrapping a service.** The kernel fires `Providing`, an `Around` event, each time it hands a service to a plugin. A listener wraps that step: it receives the event and `next`, and it can return another object in place of the service, for example a wrapper that logs every call:

```python
async def tapped(providing: Providing, next: Next[Providing]) -> object:
    service = await next()
    return Logged(service) if providing.service is Store else service

ctx.on(Providing, tapped)
```

The result must still be an instance of the service type. A hook needs nothing from the provider, so it also works for a service whose author did not plan for it.

**All of this takes effect when a plugin is mounted.** A plugin calls `ctx.get` in its `mount` and keeps the object. A factory, new settings or a new listener of `Providing` therefore reach the plugins that are mounted afterwards. To reach a plugin that is already running, replace it: `await group.replace(id, plugin)` with the same plugin mounts it again.

**A service that comes and goes.** `ctx.provide` returns a `Provision`. With it, a plugin withdraws its service while it stays mounted, and provides it again later:

```python
self.store = ctx.provide(Store, store)

await self.store.withdraw()           # the plugins that need the store are unmounted first, and wait
await self.store.provide(store)       # they are mounted again
```

A plugin whose service is not ready in `mount` calls `ctx.later(Service)` there, and provides the service through the `Provision` that this call returns. A plugin that declares a service and never provides it is mounted all the same, and the plugins that need the service stay inactive: `states()` and the start's log name the service that they wait for.

## Failures and supervision

**The kernel's own events.** The kernel fires three events on the event bus of the group that the plugin is in:

| Event | Kind | When |
|---|---|---|
| `PluginChanged` | `Told` | Whenever a plugin enters a state: `inactive`, `loading`, `active`, `unloading` or `failed`. The event carries the group, the plugin's id and name, the new state and, for a failure, the error. |
| `PluginRemoved` | `Told` | Whenever a plugin is taken out of a group. |
| `PluginFailed` | `Asked[bool]` | Whenever a plugin fails while the kernel runs. The kernel asks who takes responsibility for it. |

A listener of `PluginChanged` or `PluginRemoved` is a plain function. When such a listener raises, the kernel logs the error and goes on.

**A plugin fails while the kernel runs in two ways.** Its `mount` raises, or one of its tasks ends with an error. In both cases the kernel unmounts the plugin, after the plugins that depend on it, and marks it as `failed`. Then it fires `PluginFailed`, with `task` set to `True` for a task.

**The nearest listener is asked first.** The kernel asks the listeners of the plugin's own group first, then those of each group above, and stops at the first listener that answers `True`. That listener takes responsibility for the plugin. A listener inside a group is never asked about a plugin outside that group.

**A failed plugin does not end the run.** When no listener takes responsibility, the plugin stays `failed`, a plugin that needs one of its services waits, and the other plugins keep running (KERNEL-26, KERNEL-34). A deployment that must stop instead has two ways to say so:

- **`--strict`, or `Kernel.run(strict=True)`.** A plugin that fails while a strict run runs ends the run: `run` unmounts everything and raises the plugin's error. This holds when a task fails and when a `mount` raises, and it holds for a plugin that was added after the start. A listener that takes responsibility prevents it.
- **The `supervisor` plugin with `give_up: stop`,** which ends the run when its policy allows no further restart.

A plugin can also end a run itself with `ctx.home.fail(error)`.

**The `supervisor` plugin restarts failed plugins.** It answers `PluginFailed` with `True`, waits, and restarts the plugin by calling `replace` with the same plugin. It supervises the plugins of its own group and of the groups below it, unless a supervisor nearer to the failed plugin answers first. One entry at the top level covers a deployment, and an entry inside a group gives that group its own policy:

```yaml
- id: supervisor
  name: supervisor
  config:
    restarts: 3
    within: 60
    delay: 1
    backoff: 2
    give_up: stop
```

| Setting | Meaning | Default |
|---|---|---|
| `restarts` | How often one plugin is restarted within `within` seconds. The next failure after that makes the supervisor give up on the plugin. | 3 |
| `within` | The length, in seconds, of the window in which restarts are counted. | 60 |
| `delay` | The seconds to wait before the first restart. | 1 |
| `backoff` | The factor by which the wait grows with each further restart within the window. | 2 |
| `give_up` | What happens when the supervisor gives up. `stop` ends the run: everything is unmounted, and `run` raises the plugin's error. `leave` leaves the plugin failed and the rest running. | `stop` |

A plugin that knows that it is unhealthy asks for a restart itself. It fires `RestartWanted`, an `Asked` event, and the nearest supervisor answers:

```python
await ctx.events.serial(RestartWanted(ctx.home, ctx.id, "lost the connection"), nearest=True)
```

A restarted plugin starts from nothing: the kernel undoes what it did through its context and calls `mount` again. The plugins that depend on it are unmounted before it and mounted again after it.

## Replacing changed code

The `hmr` plugin loads a changed source file while the kernel runs. It replaces the plugins whose code imports the file's module, directly or through other modules. Every other plugin stays mounted, with its state and its connections. A plugin author writes nothing for this, because the kernel already undoes everything that a plugin did through its context.

```yaml
- id: hmr
  name: hmr
  config:
    watch: [src]     # directories, relative to the deployment's root; the default is the root itself
    debounce: 0.1    # seconds without a further change before a reload starts
    externals: []    # modules that must never be replaced, by name
```

The plugin watches files with the package `watchfiles`, which is an optional dependency: `pip install 'firebox[hmr]'`. Without the package, the plugin's `mount` raises `WatcherMissing`.

**A reload has three steps.**

| Step | What the engine does |
|---|---|
| 1. Find the modules to load again | These are the changed modules, and every loaded module that imports one of them, directly or through other modules. The engine reads the `import` statements from each module's source, including a statement inside a function (HMR-1, HMR-2). |
| 2. Find the stale plugins | A plugin is stale when it names one of those modules: the module of its class or of its settings, or the module of a service type that it needs, provides, isolates or intercepts. The engine looks at every plugin of the kernel, in every group (HMR-3). |
| 3. Reload | The engine removes the modules from `sys.modules` and keeps them as a backup. It imports the new modules and makes a new plugin for each stale plugin: the new class, with the old settings validated by the new `Config`. Only then does it replace each stale plugin with `Group.replace`. A plugin that needs a service of a replaced plugin is mounted again, as after any `replace` (HMR-4). |

**An example.** A deployment has three plugins. `SqliteStore` in `shop/sqlite.py` provides the service type `Store`, which `shop/stores.py` defines. `Web` in `shop/web.py` needs `Store`. `Mail` in `shop/mail.py` imports none of these modules.

| Changed file | Modules loaded again | Plugins replaced |
|---|---|---|
| `shop/web.py` | `shop.web` | `Web`. `Store` is the same class as before, so the new `Web` finds the mounted `SqliteStore`. |
| `shop/stores.py` | `shop.stores`, and the two modules that import it: `shop.sqlite` and `shop.web` | `SqliteStore` and `Web`. Both use the new `Store` class. `Mail` is not touched. |
| `shop/web.py`, with a syntax error | none | none. `Web` stays mounted and keeps its state. |

**Changed code that cannot be loaded changes nothing.** When an import raises, for example on a syntax error, or the old settings do not fit the new `Config`, the engine puts the old modules back and raises `ReloadFailed`. No plugin is unmounted. The `hmr` plugin logs the error and keeps watching, so the next save of a correct file is applied (HMR-5).

**A swap that raises is undone.** `Group.replace` raises a `Clash` when a new plugin provides a service that another plugin provides. The engine then puts the old modules back, gives each plugin that it had already swapped its old plugin again, and raises `ReloadFailed`. So after a reload returns or raises, no plugin runs on new code beside a stale plugin on old code (HMR-6).

**A plugin inside a group is replaced in its group.** The plugin that mounted the group stays mounted. A plugin that mounts a group can itself be stale, for example a `group` entry whose `isolate` or `intercept` names a service type of a reloaded module. The engine then replaces that plugin, and the new one makes its group again (HMR-7).

**An external module is never loaded again.** A module is external when its source file is not under a directory of `watch`. The standard library, installed packages and firebox itself are external, and so is each module that `externals` names. When an external module changes, the engine logs `'x' changed and cannot be replaced while the kernel runs: restart it` and fires `RestartNeeded`. Firebox does not restart the process (HMR-8).

**A program can ask for a reload itself.** The `hmr` plugin provides its engine as the service `Reloader`. `await ctx.get(Reloader).reload(files)` takes the changed files and returns a `Reloaded` with the modules that were loaded again, the paths of the plugins that were replaced, and the external modules that were skipped. A program without the plugin makes the engine itself and calls the same method: `await Reloader(kernel, roots=["src"]).reload(files)`. The engine alone does not need `watchfiles`. The engine fires two events on the top-level group's `events`: `ModulesReloaded` after a reload, and `ReloadRefused` after a reload that failed. `ReloadRefused` carries the `ReloadFailed` error.

## Events

Plugins signal each other with typed events.

```python
@dataclass(frozen=True)
class OrderPlaced(Told):               # an event is an object; its class identifies it
    order: Order                       # and decides how it is fired

class Mailer(Plugin):
    async def mount(self, ctx: Context) -> None:
        ctx.on(OrderPlaced, self.mail) # until this plugin is unmounted

await ctx.events.parallel(OrderPlaced(order))      # the event's owner fires it
```

The owner of an event is the plugin that fires it. There are five firing methods, and an event's class decides which of them can fire it:

| Event class | Fired with | What the method does | A listener takes |
|---|---|---|---|
| `Told` | `emit` | Calls every listener, in order. Awaits nothing, so its listeners must be sync functions. | The event |
| `Told` | `parallel` | Calls every listener, in order, and then awaits together whatever the async listeners returned. Listeners can be sync or async. A listener that raises does not stop the others; the caller gets the errors as one `ExceptionGroup`. | The event |
| `Asked[R]` | `serial` | Calls each listener, in order, and awaits it if it is async, until one returns an answer. | The event |
| `Asked[R]` | `bail` | Calls each listener, in order, until one returns an answer. Awaits nothing, so its listeners must be sync functions. | The event |
| `Around[R]` | `waterfall` | Each listener wraps the next one, and the last listener wraps the owner's own operation. | The event and `next` |

An answer is any value except `None` and `False` themselves, so `0` and an empty string are answers (KERNEL-12).

`serial` normally asks the listeners of the topmost group first. With `nearest=True` it asks the listeners of the group where the event is fired first, then those of each group above, and none below (KERNEL-35).

The event class fixes the signature of its listeners. A type checker checks the signature where the code is statically typed, and `on` checks it when the listener is registered. `on` raises `TypeError` for a listener with the wrong signature, and a firing method raises `TypeError` for an event of a class that it cannot fire (KERNEL-16). `R` is the type of the answer or of the result: `class Charging(Around[Receipt])`.

`ctx.events.once(Event, listener)` registers a listener for the next event of that class only.

A waterfall listener receives the event and `next`:

```python
async def around(charging: Charging, next: Next) -> Receipt:
    receipt = await next()                       # the remaining listeners, then the owner's own operation
    return receipt                               # or return another result; or do not call next at all
```

`next()` passes the event on unchanged, and `next(another)` passes on a new event instead. An event is never modified in place.

**Interception.** A `Told` event only notifies: the owner uses no result from its listeners. A waterfall is different, because its listeners change what the owner does. A waterfall listener can change the event that it passes on, change the result, or not call `next` at all, and then the owner's own operation does not run. Firebox does not protect the owner against any of this. The author of such a listener and the person who deploys its plugin are responsible for what it does.

**Startup logging.** When a plugin registers a listener, the kernel logs one line with the plugin's name: `'mailer' listens to OrderPlaced`, `'fraud' is around Charging`, `'tax' answers RateFor`.

## A deployment file

A deployment is a list of entries that `load` composes from a root file and its patches.

| Key of an entry | |
|---|---|
| `id` | The entry's name. A patch finds an entry by its `id`, and the plugin reads it as `ctx.id`. |
| `name` | The plugin. `module:Class` names a class in a module. A short name is an entry point in the entry-point group `firebox.plugins`. A package registers its plugins there in its `pyproject.toml`. Firebox itself registers one short name, `group`. A patch entry can omit `name`: the entry then keeps its plugin. |
| `config` | The plugin's settings. |
| `isolate` | The realms of this entry's services, by the service's type as `module:Class`: `true` for a realm of the entry's own, or the name of a shared realm. On an entry that mounts a group, `true` in place of the mapping isolates every service that the group provides ("Groups"). |
| `intercept` | Metadata for this entry's use of a service, by the service's type as `module:Class`: `intercept: {"shop.stores:Store": {readonly: true}}`. On a `group` entry it holds for the plugins of the group ("Services"). A patch is laid over it member by member. |
| `disabled` | With `true`, the kernel does not mount the entry. |

```toml
# pyproject.toml of a package that has plugins
[project.entry-points."firebox.plugins"]
store = "shop:Store"
```

**Patches.** `load("firebox.yml")` reads the root file, then `firebox.patch.yml` next to it if that file exists, then each patch that the caller names, in that order. The automatic patch takes its name from the root file: `shop.patch.yml` belongs to `shop.yml`. A patch entry with an existing id changes that entry: a mapping in `config` is merged into the existing mapping key by key, at every level of nesting, and any other value, including a list, replaces the existing value. The one exception is the list under `entries` in the settings of a group: a patch changes the entries of a group by their ids, as it changes the top-level entries, so a patch can change one plugin of a group and leave the others. A patch entry with a new id adds an entry. Put the settings that are the same everywhere in the root file, and machine-specific ports and directories in a patch.

**A patch that changes an entry's plugin keeps the entry's settings.** A patch merges new settings into the existing ones. It does not start from empty settings, and it cannot remove a key. The new plugin is therefore built from the previous plugin's `config`, and one key that the new plugin does not accept is enough for `BadEntry: the settings of 'store' (shop:Memory) do not fit`. To replace a plugin, disable its entry in the patch and add an entry with another id:

```yaml
- id: store               # the root file's store is disabled
  disabled: true
- id: memory-store        # and another entry provides the same service
  name: shop:Memory
```

`plan` composes the entries and builds each plugin from its settings, so it reports a `BadEntry` before `run` would. Under each plugin it prints the plugin's settings as the settings class validated them, so it shows what the patches changed. A setting that is `None` is left out, and a secret that the settings class declares as a Pydantic `SecretStr` is masked.

**Applying a changed file.** `python -m firebox run` reads the deployment file again when the process receives `SIGHUP`, and applies it to the running kernel with `apply`. It logs what it added, removed, replaced and updated. A file that is wrong is logged and changes nothing (CONFIG-9).

**No secrets in deployment files.** A setting should name the place where a secret is stored, such as an environment variable or a file, and should not contain the secret. The kernel does not enforce this.

## Rules

Each rule has a test of the same number in `tests/`.

| Rule | |
|---|---|
| KERNEL-1 | The kernel mounts a plugin when the services that it needs are provided, whatever the order of the entries, and unmounts the plugins in the reverse of the order of mounting. `order()` gives the order that the declarations call for, without mounting anything. |
| KERNEL-2 | A start raises `Clash` for two plugins that provide the same service in the same realm, at the top level or in a group that a `group` entry declares, before it mounts anything. A plugin whose need no plugin provides, and plugins that need each other in a circle, do not stop the start: they are `inactive` and the others are mounted. `check()` reads the declarations and raises `Unmet`, `Clash` or `Cycle` without mounting anything. `run(strict=True)` raises `NotActive` for a plugin that is not active after the start. |
| KERNEL-3 | `ctx.get` returns only a service that the plugin declared in `needs`, and `ctx.provide` accepts only a service that the plugin declared in `provides`. Both raise `NotDeclared` otherwise. A plugin that declares a service in `provides` and does not provide it is mounted, and a plugin that needs the service stays `inactive`. |
| KERNEL-4 | At unmount, the kernel undoes everything that a plugin did through its context, the last action first. |
| KERNEL-5 | When a plugin's `mount` raises at a start, the kernel undoes what that plugin did and marks it as `failed`, with the error. The other plugins are mounted, and the start does not raise. `run(strict=True)` and `start(strict=True)` raise `NotActive`, which names the plugin and its error, and unmount everything. |
| KERNEL-6 | A task starts when every plugin is mounted. Each task has ended before any plugin is unmounted, except a task that is left behind (KERNEL-8). The task that started last ends first. `run` lasts until it is ended: a plugin calls `finish`, and `run` returns; a plugin calls `fail(error)`, and `run` raises the error; or the caller cancels `run`. In each case everything is unmounted. A task that ends by itself does not end the run, and a kernel whose plugins have no task runs as well. |
| KERNEL-7 | A kernel can be started again after it has stopped. A service has one provider at a time: a second `ctx.provide` for the same service, while the first provider is mounted, raises `Clash`. |
| KERNEL-8 | Stopping has a time limit. When a task does not end within the grace period after its `stop` is called, the kernel cancels it and logs a warning. The tests cover a `stop` that does nothing and a `stop` that never returns. When a task does not end within the grace period after it is cancelled, the kernel logs an error and leaves the task behind. The kernel unmounts the plugins in every case. `left()` names the tasks that were left behind, for as long as they run. |
| KERNEL-9 | The kernel calls each `ctx.ready` callback when every plugin is mounted, in mount order and before any task starts. A callback can be a coroutine function. Everything that a callback does through the context is undone at unmount. A callback that raises is treated like a `mount` that raises: the kernel unmounts its plugin and marks it as `failed`, and the other plugins are told and their tasks start. The kernel calls a callback once for each start. |
| KERNEL-10 | A listener receives the events of one class until it is removed. Listeners are called in the order of registration, and a listener registered with `prepend` is called before the others. When a listener is removed while an event is being fired, the listeners after it still receive the event. |
| KERNEL-11 | `emit` calls each listener and awaits nothing. It raises `TypeError` for a listener that is a coroutine function, and an error that a listener raises propagates to the caller. `parallel` calls every listener even when another one raises, awaits their results together, and raises the errors to the caller as one `ExceptionGroup`. |
| KERNEL-12 | `serial` and `bail` call the listeners in order until one returns an answer, which is any value other than `None` or `False`. That value is the result, and the remaining listeners are not called. `serial` awaits each async listener. `bail` awaits nothing, and raises `TypeError` for a listener that is a coroutine function. |
| KERNEL-13 | In a waterfall, each listener wraps the next: the first listener is outermost, and the last one wraps the owner's own operation. A listener can pass on the event or a new event, and it can change the result that `next` returns. A listener that does not call `next` stops the waterfall: no later listener runs, and the owner's own operation does not run either. With no listener, a waterfall runs the owner's own operation and nothing else. |
| KERNEL-14 | A listener that a plugin registers through its context is removed when the plugin is unmounted. The kernel logs each registration: the plugin "listens to" a `Told` event, "answers" an `Asked` event, or "is around" an `Around` event. The plugins of a kernel share one event bus, and a plugin needs no service to listen. |
| KERNEL-15 | A `mount` that fails leaves no listener registered. |
| KERNEL-16 | An event's class decides how the event is fired and what a listener takes. The class is exactly one of `Told`, `Asked` and `Around`. `on` raises `TypeError` for a listener whose signature does not fit the event's class, and a firing method raises `TypeError` for an event of a class that it cannot fire. A class that is none of the three, or more than one of them, cannot be used as an event. |
| KERNEL-17 | A plugin can mount a group of plugins under itself. The kernel mounts each of them when its services are provided, and prefixes each name with the group's name. `ctx.group` returns when no plugin of the group is in transition. While the kernel starts, it calls their `ctx.ready` callbacks and starts their tasks together with those of all other plugins. Each of their tasks has ended before any plugin is unmounted. The group stops when the plugin that mounted it is unmounted. `run` also waits on the tasks of groups. |
| KERNEL-18 | With `isolate=True`, every service that a plugin of a group provides is the group's own: the group's plugins and the groups below it read it, and no other plugin does. Two such groups side by side each provide the same service, and the kernel logs each service that is provided in a realm of its own. A plugin of a group reads a service that the group does not provide from the realm that the group inherits. A plugin whose need nobody provides waits. |
| KERNEL-19 | For a group that is mounted while the kernel runs, the kernel calls the `ctx.ready` callbacks and starts the tasks at once. Stopping that group changes nothing outside it. When the group's mount fails, the kernel undoes it and keeps running. |
| KERNEL-20 | An event reaches the listeners of the group that fired it, of the groups above it and of the groups below it. The listeners of the topmost group are called first. An event never reaches a sibling group. In a waterfall, the topmost listener is outermost. A stopped group receives no more events. |
| KERNEL-21 | The built-in `group` plugin mounts a list of entries as a group. Without `include`, the list is its `entries` setting. With `include`, the list is the included file's entries, with `entries` applied over them by id. It needs nothing itself: each of its entries waits for its own services. Without `isolate`, what its entries provide is shared with the whole kernel. `ctx.root` of its entries is the group's root. `plan` prints the entries of each group under the group's entry. |
| KERNEL-22 | Each plugin of a group is `inactive`, `loading`, `active`, `unloading` or `failed`, and `states()` reports the state of each with the services that an inactive plugin waits for. At a start, a plugin of a group whose service is mounted after the group waits, and the kernel mounts it once the service is provided. Its `ctx.ready` callbacks and its tasks then follow the three steps of the start. |
| KERNEL-23 | `add` adds a plugin to a group that runs. The kernel mounts the plugin, calls its `ctx.ready` callbacks and starts its tasks. `add` raises `Taken` for an id that the group has, and `Clash` as a start would, before anything changes. A plugin whose service no plugin provides is added as `inactive`, and the kernel mounts it when a plugin provides the service. Plugins that need each other in a circle are added and stay `inactive`. A plugin that is added before the start is mounted at the start. |
| KERNEL-24 | `remove` takes a plugin out of a group. The kernel first ends the tasks of the plugins that depend on it and unmounts them, while the service is still there. Those plugins become inactive, and the kernel mounts them again when a plugin provides the service. `remove` raises `NoSuchPlugin` for an id that the group does not have. A plugin can remove itself from its own task. |
| KERNEL-25 | `replace` puts a plugin in the place of another under the same id, and the plugin keeps its position in the group. The kernel unmounts the dependents and the old plugin, mounts the new plugin, and mounts the dependents again. Replacing a plugin with itself restarts it. A replacement that cannot join is refused before the old plugin is touched. |
| KERNEL-26 | A `mount` that raises while the group runs makes the plugin `failed`. The kernel undoes what the plugin did, keeps the error on the plugin, logs it, and keeps running. A plugin that needs a service of the failed plugin waits. The kernel does not mount a failed plugin again until it is replaced. At a start it is the same (KERNEL-5). |
| KERNEL-27 | A provider is one mount of one plugin. When another plugin comes to provide a service that an active plugin needs, for example because a group with `isolate=True` gets a provider of its own for a service that its plugins read from the realm above, the kernel unmounts that plugin and mounts it again against the new provider. During its unmounting, `ctx.get` returns the service that the plugin was mounted against. |
| KERNEL-28 | `run` does not stop when the kernel ends a task because its plugin was unmounted, when a task ends by itself, or when no plugin with a task is left. A plugin can be added to such a run. |
| KERNEL-29 | A provided object must be an instance of the service type, which is a class or a protocol: `ctx.provide` raises `WrongService` otherwise. A type that `isinstance` cannot check, such as a protocol that is not runtime-checkable, is accepted. A service is provided as an object or as a factory, and never as both or neither. |
| KERNEL-30 | With `ctx.provide(Service, factory=make)`, the kernel calls `make(consumer)` for each plugin that needs the service, when it mounts that plugin. The factory can be a coroutine function. What `consumer.defer` registers runs when that plugin is unmounted, after the plugin's own undos. The object is checked like any other. A service with a factory has no shared object to get. |
| KERNEL-31 | `ctx.intercept(Service, settings)` attaches metadata to a service for the plugins of the caller's group and of the groups below, until the caller is unmounted. A factory reads it in `consumer.settings`, merged from the top-level group down. |
| KERNEL-32 | The kernel fires `Providing` when it hands a service to a plugin that it mounts. A listener is around that step and can return another object, which must be an instance of the service type. A listener reaches the plugins that are mounted after it is registered. |
| KERNEL-33 | The kernel fires `PluginChanged` each time a plugin enters a state, `loading` and `unloading` included, and `PluginRemoved` when a plugin is removed. A listener that raises is logged, and the kernel goes on. |
| KERNEL-34 | When a task of a plugin ends with an error, the kernel unmounts the plugin, after the plugins that depend on it, marks it as `failed`, and fires `PluginFailed`. When no listener answers `True`, the plugin stays failed and the other plugins keep running. Under `strict`, `run` then stops and raises the error, also for a plugin that was added after the start, and also when the plugin's `mount` raised. When a listener answers `True`, a strict run goes on. `fail(error)` ends a run with an error of the caller's choice. |
| KERNEL-35 | `serial(event, nearest=True)` asks the listeners of the group where the event is fired first, then those of each group above, and none below. The kernel fires `PluginFailed` this way, so the listener nearest to a failed plugin is asked first, and a listener inside a group is not asked about a plugin outside it. |
| KERNEL-36 | The `supervisor` plugin answers `PluginFailed` and restarts the plugin by replacing it with itself, after `delay` seconds, which grow by `backoff`. After `restarts` restarts of one plugin within `within` seconds it gives up: with `stop` the run ends with the plugin's error, and with `leave` the plugin stays failed. It restarts a plugin whose `mount` keeps failing as well, and a plugin that asks with `RestartWanted`. |
| KERNEL-37 | `ctx.later(Service)` says that a declared service comes after `mount`, and the plugins that need it wait. `Provision.provide` provides the service, as an object or through a factory, and the kernel mounts the plugins that waited. `Provision.withdraw` first unmounts the plugins that were mounted against the service, and then takes the service away. |
| KERNEL-38 | `apply` makes a new set of plugins the plugins of a group. It adds, removes and replaces by id, and leaves a plugin of the same class with equal settings alone. A plugin that mounts a group takes the new plugins of its group in place, at any depth, also when the change is in a file that the group includes: only the plugins that changed are unmounted, and the result names them by their paths. It unmounts what goes before it mounts what comes. It raises `Clash` for the new set before anything changes. |
| KERNEL-39 | A plugin that overrides `reconfigure` and returns `True` takes new settings in place during `apply`: it stays mounted, and the kernel sets its `config`. A plugin that does not is replaced. |
| KERNEL-40 | A plugin passes through the states `loading` and `unloading`, and `states()` and `PluginChanged` show them. A plugin that is loading provides nothing yet, so a plugin that needs its service is inactive. A plugin that is unloading has stopped providing, and the plugins that read its services are unmounted before its own undo runs. |
| KERNEL-41 | `add`, `remove`, `replace` and `apply` return when every plugin that was at rest when the call was made is at rest again. They do not wait for a transition that was under way before the call. `quiet()` waits until no plugin is in transition. |
| KERNEL-42 | A `mount` can wait for another task that changes the plugins of the kernel. |
| KERNEL-43 | A start mounts plugins that do not depend on each other side by side, and a plugin that needs a service when the service is provided, wherever it is listed. |
| KERNEL-44 | `consumer.settings` is computed at each read. It merges what the consuming plugin declares (`Plugin.declares`), what the groups carry from the top-level group down (`ctx.intercept`, and the entry of a plugin that mounts a group), and what the consumer's own entry carries (`Plugin.intercept`); a later one wins. Metadata that changes reaches a plugin that is mounted, and `apply` gives an entry other metadata without unmounting anything. |
| KERNEL-45 | `ctx.revise(config)` gives the calling plugin new settings, in place or by a replacement of its class, and `ctx.disable()` takes it out of its group. The kernel fires `PluginRevised` after either, with the settings or with `None`. |
| KERNEL-46 | A service is shared by the whole kernel unless an entry gives it a realm. `isolate` names, for a service, `True` for a realm of the entry's own or a string for the realm of that name, which every entry that names it shares; on a group, `True` in place of the mapping isolates every service that the group provides. Two plugins that provide one service in one realm are a `Clash`, wherever they are. `apply` replaces a plugin whose realms changed. |

| Rule | |
|---|---|
| CONFIG-1 | A deployment file is a YAML list of entries. `read` raises `BadEntry` for an unknown key, for an entry without an `id`, and for an `id` that occurs twice in one file. An empty file has no entries. |
| CONFIG-2 | A patch changes an entry by its `id`, and adds an entry with a new `id`. An entry keeps its `name` unless the patch gives one. In an entry's `config`, a mapping is merged key by key and a list replaces a list. A patch can disable an entry. An entry keeps its settings when a patch changes its `name`. |
| CONFIG-3 | The patch next to the root file (`firebox.patch.yml` for `firebox.yml`) is applied first, then each named patch, in order. |
| CONFIG-4 | A `name` resolves to a plugin through an entry point in `firebox.plugins`, or as `module:Class`. A name that does not resolve, or that resolves to something that is not a plugin, raises `BadEntry`. A plugin's settings class is the type argument of `Plugin[...]`, also when the plugin gets it through a shared base class. `member("module:name")` returns any member of a module, for a setting that names a function. |
| CONFIG-5 | Each entry becomes a plugin with its settings, under the entry's `id`. Settings that the plugin does not accept, and an entry that names no plugin, raise `BadEntry` with the `id`. A disabled entry is not mounted. A plugin reads the kernel's root as `ctx.root`, and joins each relative path in its settings to that root. |
| CONFIG-6 | `plan` prints the plugins in mount order, with the services that each needs and provides, and each plugin's settings under it. `run` mounts, runs and unmounts, and reports an error in one line. (`run` also writes the plugins' log output, from the level `--log` up; no test covers that.) |
| CONFIG-7 | On the command line, `ctx.root` is the directory of the root file, whatever the current directory is. The grace period is the value of `--grace`, or ten seconds without it. |
| CONFIG-8 | When one or more tasks ignore cancellation, `run` ends the process itself. It first lets the kernel unmount everything else. Then it writes to the standard error any error that stopped the kernel, followed by the names of those tasks, and exits with status 1 without waiting for the tasks. |
| CONFIG-9 | On `SIGHUP`, `run` reads the deployment file again and applies it to the running kernel. It logs what changed. A file that is wrong is logged and changes nothing. |
| CONFIG-10 | `plan` lists a plugin that would wait and reports, on standard error, what it would wait for: a need that no plugin provides, or a circle of needs. With `--strict` that ends `plan` with status 1. `run --strict` ends the run with `NotActive` when a plugin is not active after the start. |
| CONFIG-11 | An entry's `intercept` names a service by its type as `module:Class` and gives metadata for the entry's use of it. The plugin of the entry carries it, a patch is laid over it member by member, and `plan` prints it. A name that is no type is `BadEntry`. |
| CONFIG-12 | `run` writes what a plugin changed of its own entry into the patch beside the root file, which it makes when it is not there: the new settings, or `disabled: true`, for a plugin inside a group under the group's entries. The root file and a named patch are not written. The next start reads the change. A patch changes the entries of a group by their ids, so the group's other entries stay as they are. |
| CONFIG-13 | An entry's `isolate` names the realm of a service by the service's type as `module:Class`, or is `true` for a group. The plugin of the entry carries it, a patch is laid over it, and `plan` prints it. `plan` refuses a deployment in which two plugins provide one service in one realm. |
| CONFIG-14 | On `SIGTERM` and on `SIGINT`, `run` ends the run: each task is asked to end, every plugin is unmounted, and the command exits with status 0. |

### Replacing changed code

| Rule | |
|---|---|
| HMR-1 | `Reloader.imports` returns the loaded modules that a module imports. It reads them from the `import` statements of the module's source: absolute and relative ones, a module that is taken from its package (`from shop import util`), and a statement inside a function. A module is external when its source file is not under a root, when it is part of firebox, or when `externals` names it. |
| HMR-2 | The modules that a reload loads again are the changed modules and every loaded module that imports one of them, directly or through other modules. A module that only shares an unchanged module with them is not loaded again, and neither is an external module. |
| HMR-3 | A plugin is stale when it names a module that is loaded again: the module of its class or its settings, or of a service type under `needs`, `provides`, `declares`, `isolate` or `intercept`. Every plugin of the kernel is considered, in every group. A stale plugin of a group whose owner is stale is left to the new owner. |
| HMR-4 | A reload replaces each stale plugin by a plugin of the new class with the old settings, and no other plugin. When a service type is loaded again, its provider and its consumers are replaced together, and they are all active afterwards. The engine fires `ModulesReloaded`. |
| HMR-5 | When a new module cannot be imported, or the old settings do not fit the new `Config`, `reload` raises `ReloadFailed`. No plugin is unmounted, the old modules are in `sys.modules` again, and the engine fires `ReloadRefused`. A later reload of a correct file is applied, with the old settings. |
| HMR-6 | When `Group.replace` raises during a reload, each plugin that was already swapped gets its old plugin again, the old modules are in `sys.modules` again, and `reload` raises `ReloadFailed` with the error as its cause. |
| HMR-7 | A stale plugin of a group is replaced in its group, and the plugin that mounted the group stays mounted. When that plugin is mounted again later, it mounts the new plugin. A stale plugin that mounts a group is replaced, and the new one makes its group again. |
| HMR-8 | A changed external module is not loaded again. `reload` names it in `Reloaded.skipped` and fires `RestartNeeded`. A changed file that is no loaded module does nothing. |
| HMR-9 | The `hmr` plugin provides the `Reloader`, watches the directories of `watch`, and reloads after a source file changed. |

## Design choices

### Services and mount order

- **`needs` and `provides` are class attributes.** The kernel reads them before it mounts anything. A start therefore raises `Clash` for a second provider of a service before anything is mounted, for the top-level plugins and for every group that a `group` entry declares. `plan` and `check()` read the same declarations, and report a need that nobody provides and a circle of needs without mounting anything. A plugin can also provide a service after its `mount` and withdraw it again ("Services").
- **A service is identified by its type.** `ctx.get(App)` is statically typed, and the key is a class, not a string that could be misspelled. *Cost:* to provide two objects of the same type, a deployment needs two distinct service types or two groups.
- **`ctx.get` returns only the services that the plugin declares as needed.** For any other service it raises `NotDeclared`. So the mount order that the kernel resolved is the real dependency order.

### Changing a running group

- **A plugin whose service has no provider is inactive, however that came about.** The provider may have been removed, may have failed, or may not have been added yet. One rule covers all three, so the state of a group depends on its plugins and not on the order of the changes that led to it.
- **A start does not reject a deployment that leaves a plugin inactive or failed.** In a system whose plugins come and go, a provider that is not there yet looks the same as one that never comes, so the kernel lets the plugin wait, as Cordis does. A deployment can therefore start with a plugin that waits for a provider which another plugin adds later. *Cost:* a misspelled dependency no longer stops the start by itself: it is in the start's log, in `plan`, and an error under `--strict`.
- **A `mount` that raises stops a start, and only marks the plugin afterwards.** A deployment that cannot come up whole is rejected. A deployment that runs is not taken down by one plugin that was added to it. *Cost:* the same error has two outcomes.
- **Dependents are unmounted before their provider.** A plugin's undo may need the service that is going away, for example to hand a connection back.
- **A provider is identified by the plugin and its mount, not by the value that it provides.** A plugin is therefore mounted again whenever its provider is replaced, also when the new provider gives an equal value.
- **Changes run one at a time, in the task that asks for them.** The order of mounting and unmounting is then always the same for the same change. *Cost:* plugins are not mounted concurrently, and a `mount` cannot wait for another task that changes the group.
- **The lifecycle follows the Cordis paper,** sections 4.2 and 5.1.3 of arXiv 2608.25512. Each plugin is a state machine of its own, which the paper calls a fiber. It compares the providers that it was mounted against with the providers that there are, and it runs its own transitions as a task. A provider waits for the plugins that read its services before it is unmounted. A `mount` is one coroutine, so a transition that has begun runs to its end before the plugin compares again: the paper calls such a host inertial (section 4.4).

### Services for each consumer

- **The provider decides whether a service is shared.** Whether an object can be shared is a property of the service. A consumer calls `ctx.get` in both cases. *Cost:* a consumer cannot ask for an object of its own from a provider that shares one.
- **A factory is named by a keyword, `factory=`.** A class is callable and so are some objects, so the kernel cannot tell a factory from a service by looking at it.
- **A plugin reads the service that it was mounted against, until it is unmounted.** Cordis does the same: a component reads the same bindings for as long as it is loaded, and it is loaded again when the provider of one of its services changes (the Cordis paper, section 5.1.3).
- **Metadata is read at each use, and what a context carries wins over what a plugin declares.** This is the paper's interception (Definitions 26 and 27): a provider is a function of the metadata, and the metadata changes without a reload (section 5.2.1). In firebox the provider is a factory, and the object that it made reads `consumer.settings` when it is called. *Cost:* a service that is one shared object cannot be intercepted for each caller. A listener of `Providing` still reaches a running plugin only when that plugin is replaced.
- **The kernel checks the service type when it can.** `isinstance` finds a plugin that provides the wrong object at once. A protocol that is not runtime-checkable is left to the type checker, as Python does.
- **A declared service that never arrives leaves its dependents waiting,** as in Cordis. `ctx.later` is a convenience: it returns the `Provision` through which a plugin provides a service after its `mount`.
- **A plugin that declares a need for the group it mounts is a consumer too.** The kernel hands it the service, and a factory makes an object for it. *Cost:* one object that nobody uses.

### Failures

- **A task that ends with an error fails its plugin.** The plugin is then in a state that nobody planned for, so the kernel unmounts it and its dependents. *Cost:* a plugin cannot keep running after one of its tasks has died.
- **A failure stays on its plugin.** The paper: a failure "stays on the fiber rather than propagating to its parent, leaving siblings running" (section 4.4). So a failed plugin does not end a run, whether its `mount` raised or one of its tasks did. *Cost:* a deployment whose only server has failed keeps running with nothing to serve, and a process manager does not see that. A deployment that must stop says `--strict`, or uses a supervisor with `give_up: stop`.
- **A run does not end because a task ends.** The paper has no tasks and no rule that ends a system: work that lasts is an effect with an inverse. The first kernel ran "until a task ends", which fits a fixed set of plugins and not plugins that come and go: a plugin that is replaced gets a new task. A run now ends when a plugin says so (`finish`, `fail`), when the process is signalled, or when its caller cancels it.
- **The nearest listener is asked about a failure first.** A group can then have its own policy, and the top level has the last word. *Cost:* a second order of delivery next to the usual one, in which the topmost group hears first.
- **Supervision is a plugin, not a part of the kernel.** The kernel provides states, events and `replace`. How often to retry, and when to give up, differs from one application to the next. Cordis does not retry a failed component at all; the policy follows Erlang's supervisors.

### Starting

- **At a start, a task starts only after every plugin is mounted.** The `ctx.ready` callbacks run between the last mount and the first task. After the start, the kernel calls a plugin's callbacks and starts its tasks right after the plugin's own `mount`, as Koishi calls a `ready` listener at once when the application has started. A task must therefore not assume that every plugin which uses its service is mounted ("Services").
- **`ctx.ready` registers a callback; there is no second lifecycle method.** *Cost:* a failing callback is one more way for a plugin to fail.

### Stopping

- **Every task ends before any plugin is unmounted.** A task that ends when the kernel stops it therefore never uses a service or resource that an unmount has already torn down. The exception is a task that ignores cancellation, described below. *Cost:* a plugin's task cannot keep running while a plugin mounted after it is unmounted.
- **One grace period, `grace`, applies to every task.** A task gets it after its `stop` is called, and again after the task is cancelled. A task with no `stop` is cancelled at once and gets the period once. One period means one number to configure. *Cost:* a plugin cannot give its task more time than the other tasks get.
- **The kernel stops waiting for a task that does not end after cancellation.** When the grace period after the cancellation expires, the kernel logs an error, leaves the task running, and continues unmounting, so the other plugins still close their stores. The kernel does not raise an error instead, because raising would hide the error that led to the unmounting. *Cost:* the task is still running while the plugins are unmounted, so it can use a service that is already torn down. An event loop cannot be closed while the task runs, so `python -m firebox run` ends the process itself with status 1 (CONFIG-8).
- **The kernel stops tasks with plain `asyncio`, not with an `asyncio.TaskGroup`.** `asyncio.timeout` bounds the `stop` call and the wait for the task to end, and `asyncio.wait` with a timeout bounds the wait after cancellation. A task group does not fit, because it cancels its tasks together. The kernel stops its tasks one after the other: for each task it calls `stop`, waits for the grace period, and cancels the task only if it has not ended.

### Services in groups

- **A service is shared by the whole kernel unless an entry gives it a realm.** This is the paper's isolation (Definitions 24 and 25, section 5.2.1): each context has a table from a service to a realm, a service that the table does not name is in its shared realm, and an entry's `isolate` names a realm of the entry's own (`true`) or a realm that entries share by name (a string). A group is a list of entries, and it is a scope only for the services that its entry isolates. *Cost:* a tenant's entry must say `isolate`, and a group that forgets it shares its services, which the kernel reports as a `Clash` when a second group provides the same one.
- **`isolate: true` for a whole group is firebox's own.** The paper names each service. A tenant provides many services, so one word gives every service that the group provides a realm of the group's own.
- **A realm of a group's own is how a group gets its own store or its own sign-in service** while all groups share a web server that the top level provides. The kernel logs each service that is provided outside the shared realm.

### Firing events

- **An event's class identifies it and determines how it is fired.** A listener is statically typed, and `on` checks its signature at registration, not when the event is fired. Listeners import an event class from its owner's module, so a reader can find an owner's events there. *Cost:* an owner cannot fire one event with the methods of two kinds, for example with both `emit` and `serial`.
- **`emit` and `bail` raise `TypeError` for a coroutine-function listener.** Neither method awaits anything, so the coroutine that such a listener returns would never run.

### Replacing changed code

The engine follows section 5.2.2 of the Cordis paper. It differs in these points:

- **It imports every new module before it unmounts a plugin.** The paper's Algorithm 10 unmounts each stale component before it imports the component's new module, and after a failed import it mounts every stale component again from the old module. Here a failed import touches no plugin. The paper's guarantee holds: the system is never left half-reloaded. A file that is saved with a syntax error is the common failure in development, and restarting plugins for it would drop their state and end on the same code. Cordis's implementation imports first as well.
- **It loads again only the changed modules and the modules that import them.** The paper's Algorithm 9 also loads again unchanged modules that a stale component imports. Cordis names a service by a string, so two components can hold different copies of a module. Firebox names a service by a type: a plugin with a second copy of a module would not find the plugins that hold the first. Cordis's implementation uses the same rule as firebox.
- **A plugin's modules include those of the service types that its entry names.** An entry names a type as text under `isolate` and `intercept`, so no `import` statement shows it.
- **A module is external by its place on disk.** The paper takes the set of externals as given. Here a module is external when its file is not under a watched directory, so the standard library and installed packages are never imported twice. *Cost:* a package that is installed in editable mode outside the watched directories is not replaced, unless its directory is added to `watch`.
- **A changed external module is reported, and the process is not restarted.** Firebox has no daemon that could restart it. Whoever runs the process decides.
- **The engine is a service.** A program can ask for a reload without a file watcher, and the tests do.
- **`watchfiles` is an optional dependency.** Only the `hmr` plugin imports it.
- **The engine deletes the cached bytecode of a module that it removes.** Python trusts a `.pyc` file by the source's modification time in whole seconds and its size, which two quick saves can share.

### Deployment files

- **Entry points for short names; `module:Class` for the rest.** A package declares its plugins once, as entry points, and a deployment's own module does not have to be packaged. *Cost:* every application in one environment shares the entry-point group `firebox.plugins`.
- **The patch file beside the root file is applied automatically.** For `firebox.yml`, that file is `firebox.patch.yml`. Machine-specific settings therefore need no `--patch` flag. *Cost:* a file takes effect only because of its name. `plan` prints the plugins and their settings once every patch is applied.
- **A list in a patch's `config` replaces the list in the patched entry.** The lists are not merged, because there is no good rule for merging two lists.
- **A plugin resolves a relative path in its settings against `ctx.root`.** `python -m firebox` sets the root to the directory of the root file, and a `group` entry can set a root of its own with `root` in its `config`. The kernel does not rewrite settings, so each plugin must join the path to `ctx.root` itself. A deployment can therefore be moved by moving its directory. From Python, `Kernel(plugins)` uses the current directory unless it is given `root`.
- **YAML is read with `safe_load`.** A deployment file is data: loading it cannot construct arbitrary Python objects.

## Compared with Cordis

Firebox takes its vocabulary, its five firing methods and its plugin lifecycle from [Cordis](https://github.com/cordiverse/paper) (npm package `cordis`, MIT), a plugin framework for JavaScript maintained by the cordiverse organization. It uses none of Cordis's code.

| In Cordis | Here |
|---|---|
| A service on the context, with what a plugin injects | A service identified by its type, declared in `needs` and `provides` |
| `ctx.on(name, listener, {prepend})`, removed when the plugin unloads; `once` | `ctx.on(Class, listener, prepend=)`, removed at unmount; `ctx.events.once` |
| An event is a name, typed by an interface that plugins add to | An event is an instance of a class that its owner defines: a dataclass that subclasses `Told`, `Asked` or `Around` |
| `emit`, `parallel`, `serial`, `bail`, `waterfall`, chosen by the caller at each call | The same five methods. The event's class decides which of them can fire it. `emit` and `bail` raise `TypeError` for a coroutine-function listener. |
| In a waterfall, `next()` takes nothing, and a listener changes the arguments in place | `next()` passes the event on, and `next(another)` passes on a new event. An event is never modified in place. |
| Every plugin is in a tree, and a service belongs to the whole tree unless a context isolates it. An entry's `isolate` gives a service a realm of the entry's own, or a realm that entries share by name. | The same: `isolate` on an entry, and on `ctx.group`. `isolate: true` for every service that a group provides is firebox's own shorthand. |
| The loader reassigns an entry's realms in place when its `isolate` changes | `apply` replaces the entry, and the plugins that read the moved service follow. |
| A plugin is loaded and unloaded while it runs, and the plugins that inject its service are started again | The same: `add`, `remove` and `replace` on a group, and the dependents follow. A whole group is mounted and stopped as well. |
| Each component is a fiber with the states `INACTIVE`, `LOADING`, `ACTIVE`, `UNLOADING` and `FAILED`, and it runs its own transitions | The same: `State.inactive`, `loading`, `active`, `unloading`, `failed`, and a task for each plugin in transition. |
| A plugin whose service is missing stays inactive, and that is not an error | The same, at a start and afterwards. `run --strict` makes it an error for an operator who wants that. |
| A plugin that fails to load is marked as failed, and the rest keeps running | The same, at a start and afterwards. |
| Entries are loaded together, in no arranged order | The same at a start. At a stop, firebox unmounts one plugin after another, in the reverse of the order of mounting, which is one of the orders that the paper allows. |
| A plugin can provide and withdraw a service at any time while it is active | The same, through the `Provision` that `ctx.provide` and `ctx.later` return. |
| A provider is a function from settings to a value, so each consumer can get a value of its own | `ctx.provide(Service, factory=make)` |
| The loader applies a changed configuration file to the running system | `Group.apply`, and `SIGHUP` under `python -m firebox run`. |
| A changed configuration restarts a component, unless the component takes it in place | The same: `Plugin.reconfigure` |
| A changed source file is loaded while the system runs, and the components that depend on it are replaced (`@cordisjs/hmr`) | The `hmr` plugin ("Replacing changed code"). It imports every new module before it unmounts a plugin, and it loads again only the changed modules and the modules that import them. |
| A component that failed is not retried until it is revised | The same in the kernel. The `supervisor` plugin restarts failed plugins by a policy, which Cordis does not have. |
| A group of entries, and `include` for a file of entries | The built-in `group` plugin, with `include` and `entries`. |
| Interception metadata is consulted each time a service is used, so it changes without a reload | The same: `consumer.settings` is computed at each read. The event `Providing`, which is around the handing over of a service, is firebox's own. |
| Metadata is declared by a component and carried by a context, and the context's wins | The same: `Plugin.declares`, then `ctx.intercept` and an entry's `intercept`. |
| `ctx.intercept(name, config)`: metadata for a service within a scope | `ctx.intercept(Service, settings)`. A service is named by its type, so a deployment file names it as `module:Class`. |
| A group applies a changed list of entries as a diff over its children, and so on down the tree | The same: a `group` entry takes its new entries in place. |
| A component that revises its own configuration, or disables itself, has the change written back to its entry | `ctx.revise` and `ctx.disable`, and the event `PluginRevised`. `python -m firebox run` writes the change into the patch beside the root file. The root file and a named patch are never written, because they are written by hand. |
| Events about the framework itself: a listener registered, an event fired, a plugin's state | `PluginChanged`, `PluginRemoved` and `PluginFailed` for a plugin's state. Listeners are listed in the startup log, and no event is fired for them. |

## Limitations

- **Python resolves the deployment's own module names from the current directory, not from the directory of the root file.** `shop:Store` works only when Python's search path includes the `shop` module, which is why the examples are run from their own directories. A plugin resolves the paths in its settings against `ctx.root`, which is the directory of the root file; Python does not resolve module names that way.
- **The grace period covers tasks only.** A task that will not stop is cancelled when its grace period expires. The other cleanup steps have no time limit: a `ctx.defer` callback or a context-manager exit that never returns blocks the unmounting for ever.
- **A program that runs a kernel itself must handle a task that ignores cancellation.** `asyncio.run` waits for such a task without a time limit when it closes the event loop, so the program never exits. Read `kernel.left()` after the kernel stops, and end the process if the list is not empty. `python -m firebox run` does this with `os._exit(1)`, which skips the interpreter's normal shutdown: no `atexit` handler runs and no other thread is joined (CONFIG-8).
- **Plugins are trusted, not sandboxed.** A plugin runs with the full access of the process. It can reach any store or secret the process can reach, and it can change other parts of the application directly, bypassing events.
- **Patches can override settings, but not remove them.** A patch that swaps the plugin under an id keeps the settings already there, so the new plugin must accept them. If it does not, disable the entry and add a separate one ("Patches").
- **A plugin that is mounted again starts from nothing.** The kernel undoes what the plugin did and calls `mount` again, so the plugin's in-memory state is lost unless a service that outlives it holds that state.
- **A new factory and a new `Providing` listener reach a plugin when it is mounted.** A plugin that is already running keeps the object it has, until it is replaced. Metadata is different: it reaches a running plugin at the next read ("Services").
- **A write-back loses the comments of the patch file.** `python -m firebox run` reads the patch beside the root file, changes one entry and writes the file again as plain YAML.
- **`ctx.revise` needs a plugin that is made from its settings alone.** When the plugin does not take the settings in place, the kernel makes a new one with `type(plugin)(config)`.
- **Module replacement does not see a dynamic import.** The engine reads `import` statements. A module that a plugin loads with `importlib.import_module(name)` does not count as imported, so a change to it does not make the plugin stale.
- **Module replacement needs a plugin that is made from its settings alone,** as `ctx.revise` does, and a class that is defined at the top level of its module or inside another class. A reload that needs any other plugin raises `ReloadFailed`.
- **A module that is loaded again starts from nothing.** Its module-level variables are set anew. An object of an old class that an untouched plugin received at runtime stays an object of the old class.
- **A package whose `__init__` imports its own modules is loaded again as a whole** when one of those modules changes, with every plugin that imports the package.
- **A deployment whose plugins have no work waits until it is stopped.** `run` does not report that no plugin has a task. `python -m firebox plan` shows what a deployment mounts.
- **A `mount` that has begun runs to its end.** The kernel does not interrupt it when the plugin's services change meanwhile: it unmounts the plugin right after the `mount`. A `mount` that never returns keeps its plugin `loading` for ever.
- **The result type of `Asked[R]` and `Around[R]` is a hint, not a check.** Neither the runtime nor a type checker enforces `R` against what a listener returns. The listener's signature is enforced (KERNEL-16).
- **`plan` cannot show which listeners a deployment registers.** Listeners are registered when their plugins mount, and `plan` mounts nothing. The startup log lists them ("Events").
- **A reusable set of plugins is only a file of entries that a `group` includes.** Firebox does not install such a file from a package, and it never writes a deployment file back.
- **Firebox does not check whether a plugin is compatible with the installed version of Firebox.**
- **Keeping secrets out of deployment files is a convention.** Firebox does not inspect settings for secrets ("A deployment file").

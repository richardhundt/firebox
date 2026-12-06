# Changelog

## 0.6.1

Documentation only: the code is unchanged from 0.6.0.

- Restructured `README.md` for quick scanning and standard technical prose.

## 0.6.0

- **A run no longer ends because a task ends.** `Kernel.run` and `python -m firebox run` last until the run is ended: a plugin calls the new `ctx.home.finish()` or `ctx.home.fail(error)`, the process receives `SIGINT` or `SIGTERM`, or the caller cancels `run`. A deployment that ended because its task returned must now call `finish()`.
- **A plugin whose task fails no longer ends the run.** It stays `failed`, as a plugin whose `mount` fails does, and the other plugins keep running. With `--strict` or `run(strict=True)`, a plugin that fails while the kernel runs ends the run with its error, unless a listener of `PluginFailed` takes responsibility. That now includes a `mount` that fails after the start.
- **`python -m firebox run` unmounts everything on `SIGTERM`.** Before, the process died at once and no plugin was unmounted.
- `NothingToRun` is removed. A kernel whose plugins have no task runs until it is ended.
- **Hot module replacement.** The new built-in plugin `hmr` watches source files and loads a changed file while the kernel runs. It replaces the plugins whose code depends on the file and leaves every other plugin mounted. A file that cannot be loaded changes nothing. The plugin needs the optional dependency `watchfiles`: `pip install 'firebox[hmr]'`.
- `Reloader` is the engine of the `hmr` plugin, and a service: `await ctx.get(Reloader).reload(files)`. New names: `Reloader`, `Reloaded`, `ReloadFailed`, `Hmr`, `HmrConfig`, `WatcherMissing`, and the events `ModulesReloaded`, `ReloadRefused` and `RestartNeeded`.
- `GroupOf.holds(id, plugin)` tells a `group` entry which plugin its group has under an id after a reload.
- **A group no longer hides what its plugins provide.** A service is shared by the whole kernel unless an entry gives it a realm, after the Cordis paper's isolation. A deployment in which a group and another group, or the top level, provide the same service now raises `Clash`: give such a group `isolate: true`, which is the behaviour of 0.5.0 as an option.
- An entry has `isolate`: for a service, named by its type as `module:Class`, `true` gives a realm of the entry's own and a string the realm of that name, which every entry that names it shares. On a group entry, `true` in place of the mapping isolates every service that the group provides. `ctx.group` takes the same values as `isolate=`.
- `Group.realm(Service)` returns the realm in which the plugins of a group read and provide a service.
- A `group` entry no longer declares the needs of its entries: each of its plugins waits for its own services. `plan` lists such a group as "needs nothing", and `plan` now refuses a deployment with two providers of one service in one realm.
- The log line for a service that is provided outside the shared realm is now `'acme/store' provides Store in a realm of its own`. The message of `Unmet` is `'x' needs Bell, and no plugin provides it` at every level.

## 0.5.0

- Metadata for the use of a service is read at each use, after the Cordis paper's interception. `consumer.settings` is now computed at each read, so a change reaches a plugin that is mounted, with no reload. Before, it was a dict that the kernel made once, at mount.
- Metadata has three sources, and a later one wins: `Plugin.declares` on the consuming plugin's class, what a group carries (`ctx.intercept`, or the entry of the plugin that mounts the group), and `intercept:` on the consumer's own entry in the deployment file. An entry names a service by its type, as `module:Class`.
- A plugin that mounts a group takes a changed list of entries in place. `apply`, and a reload on `SIGHUP`, unmount only the plugins that changed inside the group. Before, the whole group was replaced (#10). `Applied` names a plugin inside a group by its path, and has a new field, `intercepted`.
- A plugin can revise its own entry: `ctx.revise(config)` and `ctx.disable()`. The kernel fires `PluginRevised`, and `python -m firebox run` writes the change into the patch beside the root file.
- A patch now changes the entries of a group by their ids, as it changes top-level entries. Before, the list under `entries` in a patch replaced the group's whole list.
- `Plugin.reconfigure` can return an `Applied`, which a plugin that mounts a group uses to report what changed inside. `Applied` is now defined in `firebox.plugin`; `from firebox import Applied` is unchanged.

## 0.4.0

- Each plugin now runs its own transitions, as a state machine of its own, after the Cordis paper (Algorithm 5). The kernel has no lock over the whole kernel any more. Plugins that do not depend on each other are mounted side by side, a slow `mount` delays only the plugins that depend on it, and a `mount` can wait for another task that changes the plugins.
- `State` has five members: `inactive` (was `pending`), `loading`, `active`, `unloading` and `failed`. `PluginChanged` is fired for each.
- A start no longer refuses a plugin that cannot be mounted. A plugin whose need no plugin provides is `inactive` and waits, a plugin whose `mount` or `ready` callback raises is `failed`, and plugins that need each other in a circle stay `inactive`. The other plugins are mounted. Before, a start raised `Unmet`, `Cycle` or the plugin's error and mounted nothing. A start still raises `Clash` for two providers of one service.
- `python -m firebox run --strict` and `Kernel.run(strict=True)` end the run with `NotActive` when a plugin is not active after the start. This is the old behaviour as an option. `plan` lists a plugin that would wait and reports why; `plan --strict` exits with status 1 for it.
- A plugin that declares a service and does not provide it is mounted, and the plugins that need the service wait. Before, the kernel raised `NotProvided` unless the plugin had called `ctx.later`.
- `add`, `remove`, `replace` and `apply` return when every plugin that was at rest when the call was made is at rest again, and `add` no longer raises `Cycle`. `Kernel.quiet()` waits until no plugin is in transition.
- A group that provides a service which a group above also declares now always logs that it has its own in place of that one. Before, the line depended on which of the two was mounted first.
- `Standing`, the class that `Group.states()`, `add` and `replace` return, is now `Status`. There is no alias for the old name.

## 0.3.0

- A service can be made for each consumer: `ctx.provide(Service, factory=make)`. The factory receives the consuming plugin's name, the settings of its scope and a way to register cleanup. `ctx.intercept(Service, settings)` attaches settings to a service for a group and the groups below. The event `Providing` is around the handing over of a service, so a plugin can wrap a service that it does not own (#9).
- `ctx.provide` checks that the object is an instance of the service type, which can be a class or a runtime-checkable protocol, and raises `WrongService` otherwise.
- A plugin can provide a service after its `mount` and withdraw it while it stays mounted: `ctx.later`, and the `Provision` that `ctx.provide` now returns (#6).
- The kernel fires `PluginChanged`, `PluginRemoved` and `PluginFailed`. A task that ends with an error fails its plugin. When no listener takes responsibility, `Kernel.run` ends with the error, now for the task of any plugin and not only for a task from the start. `Group.fail` ends a run with an error (#8).
- `Events.serial(event, nearest=True)` asks the group where the event is fired first, and then the groups above.
- The `supervisor` plugin restarts failed plugins by a policy, and a plugin asks for a restart with `RestartWanted` (#5).
- `Group.apply` makes a new set of plugins the plugins of a running group, and `python -m firebox run` applies the deployment file again on `SIGHUP` (#3). A `group` entry is replaced, with its whole group, when a plugin inside it changed, also in an included file. A plugin that overrides `Plugin.reconfigure` takes new settings without being replaced (#7).

## 0.2.0

- Plugins have a lifecycle while the kernel runs. `Group.add`, `Group.remove` and `Group.replace` change the plugins of a running group, and the plugins that depend on a changed plugin are unmounted and mounted again by the kernel. Each plugin is `pending`, `active` or `failed`, and `Group.states()` reports it. `ctx.home` is the group that a plugin is in.
- A plugin of a group now waits for a service that is mounted after its group. Before, its `ctx.get` raised `NotProvided`.
- A `mount` that raises after the start marks the plugin as failed and leaves the rest running. At a start it still stops the start.
- `Kernel.run` does not stop for a task that the kernel itself ended.
- `python -m firebox plan` prints each plugin's settings under it, so it shows what a patch changed (#1).
- A start checks every group that a `group` entry declares before it mounts anything. Before, a clash or a cycle inside a group was raised when that group mounted, after other plugins had been mounted (#2). A plugin of your own can declare its group with `Plugin.declared_group`.
- `python -m firebox run` now ends the process itself, with status 1, when a task ignores cancellation. Before, the process waited for that task without a time limit after everything else was unmounted.
- `Kernel.left()` names the tasks that the kernel left behind and that are still running, for a program that runs a kernel itself.
- The reference, `docs/kernel.md`, is revised throughout so that each sentence names who does what. Its "Design choices" section is now a list.
- Four statements in the README and the reference are corrected to what the code does: when a deployment is rejected, what happens to a task that ignores cancellation, what `plan` prints, and which code resolves a path in a plugin's settings.

## 0.1.1

Documents only: the code is the same as 0.1.0.

- The README and the kernel reference, `docs/kernel.md`, are rewritten to be clear at a first reading.

## 0.1.0

The first release.

- A kernel that mounts plugins in the order of the services that they need and provide, and undoes what each did when it is unmounted.
- Tasks that start when every plugin is mounted and end before any is unmounted, with a grace.
- Typed events with five ways of firing: an event is `Told`, `Asked` or `Around`.
- Groups: plugins that a plugin mounts under itself, with services of their own.
- A deployment as a YAML list of entries with patches, and the commands `plan` and `run`.

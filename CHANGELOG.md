# Changelog

## Unreleased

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

# Changelog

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

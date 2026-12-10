# Python API Reference

Auto-generated reference for the `firebox` plugin microkernel. For lifecycle semantics, realms, and deployment YAML rules, see the [Kernel Specification](kernel.md).

## Kernel & Groups (`firebox.kernel`, `firebox.group`)

::: firebox.kernel
    options:
      show_submodules: false
      show_root_heading: false
      heading_level: 3
      members:
        - Kernel
        - Group
        - State
        - Status
        - GRACE
        - PluginChanged
        - PluginRemoved
        - PluginRevised
        - PluginFailed
        - Clash
        - Cycle
        - NoSuchPlugin
        - NotActive
        - NotProvided
        - Taken
        - Unmet

::: firebox.group
    options:
      show_submodules: false
      show_root_heading: false
      heading_level: 3
      members:
        - GroupOf
        - GroupConfig

## Plugins & Context (`firebox.plugin`)

::: firebox.plugin
    options:
      show_submodules: false
      show_root_heading: false
      heading_level: 3
      members:
        - Plugin
        - PluginConfig
        - Context
        - Consumer
        - Provision
        - Providing
        - Applied
        - NotDeclared
        - WrongService

## Events (`firebox.events`)

::: firebox.events
    options:
      show_submodules: false
      show_root_heading: false
      heading_level: 3
      members:
        - Events
        - Told
        - Asked
        - Around
        - Next
        - "Off"
        - answered

## Configuration & Loading (`firebox.config`)

::: firebox.config
    options:
      show_submodules: false
      show_root_heading: false
      heading_level: 3
      members:
        - Entry
        - GROUP
        - BadEntry
        - read
        - load
        - plugins
        - resolve
        - laid_over
        - patched
        - beside
        - member

## Supervision & Live Reload (`firebox.supervisor`, `firebox.hmr`)

::: firebox.supervisor
    options:
      show_submodules: false
      show_root_heading: false
      heading_level: 3
      members:
        - Supervisor
        - SupervisorConfig
        - RestartWanted

::: firebox.hmr
    options:
      show_submodules: false
      show_root_heading: false
      heading_level: 3
      members:
        - Hmr
        - HmrConfig
        - Reloader
        - Reloaded
        - ModulesReloaded
        - ReloadFailed
        - ReloadRefused
        - RestartNeeded
        - WatcherMissing

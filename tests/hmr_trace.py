"""What the plugins of ``test_hmr`` write down.  The modules that the tests
write and reload import this list, and it is never reloaded itself."""

TRACE: list[str] = []

"""Firebox knows nothing of what is built on it: it imports the standard
library, Pydantic and PyYAML, and Typer in the one module that runs it
from a shell."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "firebox"
OTHERS = {"pydantic", "yaml"}
COMMANDS = {"typer"}
WATCHER = {"watchfiles"}
"""What only the plugin ``hmr`` imports, and only when it watches: an optional dependency."""


def test_firebox_imports_nothing_that_is_built_on_it() -> None:
    wrong: list[str] = []
    for file in sorted(SOURCE.rglob("*.py")):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"), filename=str(file))):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else []
            for name in names:
                top = name.split(".")[0]
                allowed = top == "firebox" or top in sys.stdlib_module_names or top in OTHERS or (top in COMMANDS and file.name == "__main__.py") or (top in WATCHER and file.name == "hmr.py")
                if not allowed:
                    wrong.append(f"{file.name} imports {name}")
    assert wrong == []
    # Only the module that runs it from a shell has the commands.
    assert sorted(file.name for file in SOURCE.glob("*.py")) == ["__init__.py", "__main__.py", "config.py", "events.py", "group.py", "hmr.py", "kernel.py", "plugin.py", "supervisor.py"]

"""MkDocs hooks for Firebox documentation.

1. Includes root-level ``CHANGELOG.md`` as ``changelog.md`` without duplicating it.
2. Rewrites relative markdown links targeting files outside ``docs/`` into
   GitHub blob/tree links so every link resolves cleanly on GitHub Pages.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Any

from mkdocs.structure.files import File, Files

REPO_BLOB = "https://github.com/richardhundt/firebox/blob/main/"
REPO_TREE = "https://github.com/richardhundt/firebox/tree/main/"
ROOT = Path(__file__).resolve().parent

_INLINE_LINK = re.compile(r"(!?\[[^\]]*\]\()([^)\s]+)([^)]*\))")
_REF_LINK = re.compile(r"^(\[[^\]]+\]:\s*)(\S+)(.*)$", re.MULTILINE)


def on_files(files: Files, config: dict[str, Any]) -> Files:
    """Expose root CHANGELOG.md as a docs page."""
    changelog = ROOT / "CHANGELOG.md"
    if changelog.exists():
        files.append(
            File(
                path="changelog.md",
                src_dir=str(ROOT),
                dest_dir=config["site_dir"],
                use_directory_urls=config["use_directory_urls"],
            )
        )
        f = files.get_file_from_path("changelog.md")
        if f is not None:
            f.abs_src_path = str(changelog)
            f.src_uri = "changelog.md"
    return files


def _rewrite_target(target: str, page_src_uri: str) -> str:
    stripped = target.strip("<>")
    if stripped.startswith(("http://", "https://", "mailto:", "#")):
        return target

    path_part, sep, frag = stripped.partition("#")
    if not path_part:
        return target

    if page_src_uri == "changelog.md":
        base_dir = Path("")
    else:
        base_dir = Path("docs") / Path(page_src_uri).parent

    norm = posixpath.normpath(posixpath.join(base_dir.as_posix(), path_part))
    if norm.startswith(".."):
        return target

    if norm == "CHANGELOG.md":
        if page_src_uri == "changelog.md":
            return f"#{frag}" if frag else "changelog.md"
        depth = len(Path(page_src_uri).parent.parts)
        rel = posixpath.join(*([".."] * depth), "changelog.md") if depth else "changelog.md"
        return f"{rel}#{frag}" if frag else rel

    if norm == "docs" or norm.startswith("docs/"):
        if page_src_uri == "changelog.md":
            rel = norm.removeprefix("docs/")
            return f"{rel}#{frag}" if frag else rel
        return target

    disk_path = ROOT / norm
    if disk_path.exists():
        base = REPO_TREE if disk_path.is_dir() else REPO_BLOB
        return f"{base}{norm}{sep}{frag}"

    return target


def on_page_markdown(markdown: str, page: Any, config: dict[str, Any], files: Files) -> str:
    src_uri = page.file.src_uri

    def repl(m: re.Match[str]) -> str:
        return f"{m.group(1)}{_rewrite_target(m.group(2), src_uri)}{m.group(3)}"

    markdown = _INLINE_LINK.sub(repl, markdown)
    markdown = _REF_LINK.sub(repl, markdown)
    return markdown

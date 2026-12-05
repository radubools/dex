"""The files a task's closing summary mentions, for the UI to link (the `result` event's `links`).

A summary names files the way an agent writes them: in backticks
(`` `pipeline/check.py` ``), as a Markdown link's target, or as a bare path
(`/Users/…/assets/x/report.md`, `work/glossary.json`). Each mention is resolved
against the task's own directory, then its project, then the assets root (an
absolute path as it is), and kept only when it is a file that exists inside the
assets root or `ideas/`: the only places the Files tab and the viewer can open.

The result maps each mention, exactly as it is written, to its path from the
assets root (`project/package/file`, or `ideas/…`), the path `GET /api/assets`
takes. The UI wraps those mentions, and nothing else, in a link.
"""

from __future__ import annotations

import re
from pathlib import Path

#: At most this many links per summary (a summary listing hundreds of files links the first ones).
MAX_LINKS = 200

# `code` spans: one backtick each side, no newline inside.
_CODE = re.compile(r"(?<!`)`([^`\n]{1,400})`(?!`)")
# A Markdown link's target: [label](target).
_LINK = re.compile(r"\]\(([^)\s]{1,400})\)")
# A bare path in text: absolute or ~/, or a relative one with a folder or an extension.
_BARE = re.compile(
    r"(?<![\w`/.~$-])("
    r"(?:~|/(?:Users|Volumes|home|private|tmp|var))/[^\s`'\"()<>\[\]{},;]+"
    r"|(?:\./)?[\w@+-][\w.@+-]*(?:/[\w.@+-]+)*\.[A-Za-z0-9]{1,6}"
    r")",
    re.ASCII,
)
# A location after a file name: `check.py:42`, `check.py:42:7`, `check.py#L42`.
_LOCATION = re.compile(r"(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)$")


def mentions(text: str) -> list[str]:
    """Everything in `text` that may name a file, in order, each once."""
    seen: dict[str, None] = {}
    for m in _CODE.finditer(text):
        seen.setdefault(m.group(1).strip(), None)
    for m in _LINK.finditer(text):
        seen.setdefault(m.group(1), None)
    # Bare paths, outside the code spans already read.
    prose = _CODE.sub(" ", text)
    for m in _BARE.finditer(prose):
        seen.setdefault(m.group(1).rstrip(".:"), None)
    return [s for s in seen if s and "\n" not in s and not re.match(r"^[a-z][\w+.-]*://", s, re.I)]


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def resolve(
    mention: str, *, task_dir: Path | None, project_dir: Path | None, assets_dir: Path, ideas_dir: Path | None
) -> str | None:
    """The mention's path from the assets root (`ideas/…` for an idea), or None when it is no file there."""
    name = _LOCATION.sub("", mention.strip()).strip("*_\"'")
    if not name or len(name) > 400 or " " in name.strip("/"):
        return None
    assets = assets_dir.resolve()
    ideas = ideas_dir.resolve() if ideas_dir else None
    if name.startswith("~/"):
        candidates = [Path(name).expanduser()]
    elif name.startswith("/"):
        candidates = [Path(name)]
    else:
        name = name.removeprefix("./")
        if name.startswith("../"):
            return None
        candidates = [d / name for d in (task_dir, project_dir, assets_dir) if d is not None]
    for candidate in candidates:
        try:
            found = candidate.resolve()
            if not found.is_file():
                continue
        except (OSError, RuntimeError):
            continue
        if ideas and _under(found, ideas):
            return f"ideas/{found.relative_to(ideas)}"
        if _under(found, assets):
            return str(found.relative_to(assets))
    return None


def summary_links(
    text: str, *, task_dir: Path | None, project_dir: Path | None, assets_dir: Path, ideas_dir: Path | None = None
) -> dict[str, str]:
    """Each mention of an existing file in `text`, mapped to its path from the assets root."""
    links: dict[str, str] = {}
    for mention in mentions(text or ""):
        path = resolve(mention, task_dir=task_dir, project_dir=project_dir, assets_dir=assets_dir, ideas_dir=ideas_dir)
        if path:
            links[mention] = path
            if len(links) >= MAX_LINKS:
                break
    return links

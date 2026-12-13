"""Move each mirrored idea's Linear issue to its game's own project (design/32).

Ideas from ml, romans, chinese and games went to one Linear project, "games".
Each game now has its own: ml-workshop, romans, chinese, many-builders
(`linear.PROJECTS`). This moves every issue to the project its dex project maps
to and records the move (`linear_issues.project`, which also picks the
repository a pull request goes to). Issues sent to dex because their spec is
about dex stay there. The issues' identifiers and URLs, and so dex's links to
them, do not change.

Rerunnable: an issue already in its project is left alone.

    env -u LINEAR_API_KEY .venv/bin/python scripts/backfill_linear_projects.py --dry-run
    env -u LINEAR_API_KEY .venv/bin/python scripts/backfill_linear_projects.py
    env -u LINEAR_API_KEY .venv/bin/python scripts/backfill_linear_projects.py --undo   # all back to "games"

(`env -u` because a shell may hold an older key; dex reads ~/.zshrc otherwise.)
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dex.config import Config  # noqa: E402
from dex.db import Database  # noqa: E402
from dex.linear import LinearSync, Mapping, credentials  # noqa: E402
from dex.store import SettingsStore, TaskStore  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--undo", action="store_true", help='move every game issue back to "games"')
    args = parser.parse_args()
    if not credentials():
        sys.exit("no LINEAR_API_KEY in the environment or ~/.zshrc")
    config = Config()
    db = Database(config.database_url)
    await db.connect()
    try:
        manager = SimpleNamespace(tasks=TaskStore(db), settings=SettingsStore(db), config=config)
        sync = LinearSync(manager, mapping=Mapping.load())  # type: ignore[arg-type]
        moved = await sync.move_projects(dry_run=args.dry_run, to="games" if args.undo else None)
        verb = "would move" if args.dry_run else "moved"
        counts = collections.Counter((frm, to) for _, frm, to in moved)
        for (frm, to), n in sorted(counts.items()):
            print(f"{verb} {n} issues: {frm or '(none)'} -> {to}")
        print(f"{verb} {len(moved)} issues in all")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

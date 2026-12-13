#!/usr/bin/env python
"""Mirror every idea dex has to Linear, then turn the mirror on (design/32).

Run once per dex, after the server has created `linear_issues`:

    .venv/bin/python scripts/backfill_linear_ideas.py --dry-run
    .venv/bin/python scripts/backfill_linear_ideas.py
    .venv/bin/python scripts/backfill_linear_ideas.py --undo   # archive what it made, turn it off

It needs LINEAR_API_KEY (the environment, else ~/.zshrc) for a workspace with
a team keyed as in ~/.dex/linear.json (default DEX) and the projects dex, games,
investments and interviews.

1. **Skipped.** An idea whose SPEC.md is gone from disk (about 2,800 ml and
   power ideas made before `ideas/` moved, 2026-10-30 to 11-27) is not
   mirrored: only its title survives (events keep 600 characters of a tool's
   input, and the old session transcripts are deleted). It stays in dex.
2. **Projects.** The `interviews` dex project is created if missing, and the
   Power skill turned on in every mapped project, so an issue made in Linear has
   somewhere to run.
3. **Issues.** Every idea in a mapped project that has no issue gets one, in the
   state its dex state stands for (pending -> Backlog, approved -> Todo,
   rejected -> Canceled, done -> Done), with priority from its severity and
   labels for its code and asset sizes and its dex project. It goes to its dex
   project's Linear project, or to dex's when its spec is about dex's own code.
4. The `linear:enabled` setting is turned on, and the server's loop keeps both
   sides in step from then on.

Rerunnable: an idea with an issue is skipped.
`--undo` archives every issue in `linear_issues`, forgets them and turns the
mirror off.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dex import skills  # noqa: E402
from dex.config import Config  # noqa: E402
from dex.db import Database  # noqa: E402
from dex.linear import ENABLED, Client, LinearStore, LinearSync, Mapping, credentials  # noqa: E402
from dex.projects import ProjectStore  # noqa: E402
from dex.store import SettingsStore, TaskStore  # noqa: E402


async def ensure_projects(db: Database, config: Config, mapping: Mapping, dry_run: bool) -> list[str]:
    done = []
    store = ProjectStore(db, config.assets_dir, config.workspace)
    power = max((s for s in skills.all_skills(config.workspace) if s.name == "power" and not skills.is_draft(s)),
                key=lambda s: s.updated, default=None)
    for slug in sorted(set(mapping.projects)):
        if await store.get(slug) is None:
            done.append(f"created project {slug}")
            if not dry_run:
                await store.create(slug.title(), "Mirrored from Linear.", slug=slug)
        project_dir = config.project_dir(slug)
        current = dict(skills.read_enabled(project_dir).skills)
        if power is not None and "power" not in current:
            done.append(f"turned Power on in {slug}")
            if not dry_run:
                current["power"] = power.version
                skills.materialise(config.workspace, project_dir, list(current), versions=current)
    return done


async def undo(db: Database, sync: LinearSync) -> None:
    store = LinearStore(db)
    client = Client(credentials())
    try:
        rows = await store.rows()
        for row in rows.values():
            await client.gql("mutation($id: String!) { issueArchive(id: $id) { success } }", {"id": row.issue_id})
            await store.remove(row.task_id)
        print(f"archived {len(rows)} issues")
    finally:
        await client.close()
    await sync.m.settings.set(ENABLED, False)
    print("the Linear mirror is off")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--undo", action="store_true")
    parser.add_argument("--no-enable", action="store_true", help="mirror, but leave the loop off")
    args = parser.parse_args()
    if not credentials():
        sys.exit("no LINEAR_API_KEY in the environment or ~/.zshrc")
    config = Config()
    db = Database(config.database_url)
    await db.connect()
    try:
        mapping = Mapping.load()
        manager = SimpleNamespace(tasks=TaskStore(db), settings=SettingsStore(db), config=config)
        sync = LinearSync(manager, mapping=mapping)  # type: ignore[arg-type]
        if args.undo:
            await undo(db, sync)
            return
        for line in await ensure_projects(db, config, mapping, args.dry_run):
            print(line)
        client = sync.client()
        try:
            from dex.linear import Workspace  # noqa: PLC0415

            space = await Workspace.load(client, mapping, create_labels=not args.dry_run)
            counts = await sync.push(client, space, create_limit=None, dry_run=args.dry_run)
        finally:
            await client.close()
        print(("would create" if args.dry_run else "created") + f" {counts['created']} issues; "
              f"{counts['updated']} states to set; {counts['skipped, no spec']} ideas skipped, their SPEC.md gone")
        if not args.dry_run and not args.no_enable:
            await manager.settings.set(ENABLED, True)
            print("the Linear mirror is on: dex-api picks it up within 30 seconds")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

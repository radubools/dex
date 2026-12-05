#!/usr/bin/env python
"""Link the files the stored task summaries mention (`dex.summary_links`).

    .venv/bin/python scripts/backfill_summary_links.py --dry-run
    .venv/bin/python scripts/backfill_summary_links.py
    .venv/bin/python scripts/backfill_summary_links.py --undo

Every `result` event gets `links`: each mention in its summary of a file that
exists now, inside the assets root or `ideas/`, mapped to its path from the
assets root, as the runner sets it live. A file deleted since is not linked.
Reruns are harmless (a summary's links are written only when they change);
`--undo` takes the `links` off every result event again.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dex.config import Config  # noqa: E402
from dex.store import task_from_row  # noqa: E402
from dex.summary_links import summary_links  # noqa: E402

DSN = "postgresql://127.0.0.1/dex"
EVENTS = "SELECT seq, data FROM events WHERE task_id = $1 AND type = 'result' ORDER BY seq"
UPDATE = "UPDATE events SET data = data || jsonb_build_object('links', $2::jsonb) WHERE seq = $1"
UNDO = "UPDATE events SET data = data - 'links' WHERE type = 'result' AND data ? 'links'"


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--dry-run", action="store_true", help="count and show links, write nothing")
    ap.add_argument("--undo", action="store_true", help="remove the links from every result event")
    ap.add_argument("--show", type=int, default=10, help="how many summaries' links to print")
    args = ap.parse_args()

    config = Config()
    conn = await asyncpg.connect(args.dsn)
    if args.undo:
        print(await conn.execute(UNDO))
        return
    seen = changed = linked = 0
    tasks = [task_from_row(r) for r in await conn.fetch("SELECT * FROM tasks ORDER BY created_at")]
    for task in tasks:
        task_dir = task.output_dir(config.assets_dir, config.default_project)
        updates: list[tuple[int, str]] = []
        for row in await conn.fetch(EVENTS, task.id):
            data = row["data"] if isinstance(row["data"], dict) else json.loads(row["data"])
            seen += 1
            links = summary_links(
                str(data.get("summary") or ""),
                task_dir=task_dir,
                project_dir=config.project_dir(task.project),
                assets_dir=config.assets_dir,
                ideas_dir=config.ideas_dir,
            )
            linked += len(links)
            if links == (data.get("links") or {}) and "links" in data:
                continue
            updates.append((row["seq"], json.dumps(links)))
            if links and changed < args.show:
                print(f"{task.id}  {len(links)} links: {', '.join(list(links)[:4])}")
            changed += 1
        if updates and not args.dry_run:
            await conn.executemany(UPDATE, updates)
    verb = "would update" if args.dry_run else "updated"
    print(f"{seen} summaries: {verb} {changed}; {linked} links to files that exist")
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())

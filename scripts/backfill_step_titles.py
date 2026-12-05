#!/usr/bin/env python
"""Rewrite the titles of stored tool events with the rules in `dex.steps`.

    .venv/bin/python scripts/backfill_step_titles.py --dry-run
    .venv/bin/python scripts/backfill_step_titles.py --save-old old_titles.jsonl

Each `tool` event keeps the call it was made with (its input, cut at 600
characters a value); its `title` (and `activity`, where the event has one) is
said again from it, the way the runner says it live, with paths relative to the
task's package and project. A task whose `activity` is still the old title of
its last step gets the new one too.

An event without an input (some runners leave it out) keeps the title it has:
it says more than its name would. Reruns are harmless: a title is only written
when it changes, and an unknown tool's title stays as it is.

`--save-old FILE` writes each changed event's old title first, one JSON line
per event (`{"seq", "title", "activity"}`), to put them back with `--restore FILE`.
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
from dex.steps import step_title  # noqa: E402
from dex.store import task_from_row  # noqa: E402

DSN = "postgresql://127.0.0.1/dex"

EVENTS = "SELECT seq, data FROM events WHERE task_id = $1 AND type = 'tool' ORDER BY seq"
UPDATE = """
    UPDATE events SET data = CASE WHEN data ? 'activity'
        THEN data || jsonb_build_object('title', $2::text, 'activity', $2::text)
        ELSE data || jsonb_build_object('title', $2::text) END
    WHERE seq = $1"""
RESTORE = """
    UPDATE events SET data = CASE WHEN $3::text IS NULL
        THEN data || jsonb_build_object('title', $2::text)
        ELSE data || jsonb_build_object('title', $2::text, 'activity', $3::text) END
    WHERE seq = $1"""


async def restore(pool: asyncpg.Pool, path: Path) -> None:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    async with pool.acquire() as conn:
        await conn.executemany(RESTORE, [(r["seq"], r["title"], r.get("activity")) for r in rows])
    print(f"restored {len(rows)} titles")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--dry-run", action="store_true", help="count and show changes, write nothing")
    ap.add_argument("--save-old", type=Path, help="write the old titles here before changing them")
    ap.add_argument("--restore", type=Path, help="put back the titles a --save-old file holds")
    ap.add_argument("--show", type=int, default=20, help="how many changes to print")
    args = ap.parse_args()

    config = Config()
    pool = await asyncpg.create_pool(args.dsn, min_size=1, max_size=2)
    if args.restore:
        await restore(pool, args.restore)
        return
    saved = args.save_old.open("w") if args.save_old else None
    seen = changed = kept = tasks_changed = 0
    async with pool.acquire() as conn:
        tasks = [task_from_row(r) for r in await conn.fetch("SELECT * FROM tasks ORDER BY created_at")]
        for task in tasks:
            where = str(task.output_dir(config.assets_dir, config.default_project))
            updates: list[tuple[int, str]] = []
            last: tuple[str, str] | None = None
            for row in await conn.fetch(EVENTS, task.id):
                data = row["data"] if isinstance(row["data"], dict) else json.loads(row["data"])
                seen += 1
                old = str(data.get("title") or "")
                data_in = data.get("input")
                if not isinstance(data_in, dict) or not data_in:
                    kept += 1
                    last = (old, old)
                    continue
                new = step_title(str(data.get("name") or ""), data_in, old, output_dir=where, project=task.project)
                last = (old, new)
                if new == old:
                    continue
                updates.append((row["seq"], new))
                if saved:
                    saved.write(json.dumps({"seq": row["seq"], "title": old, "activity": data.get("activity")}) + "\n")
                if changed < args.show:
                    print(f"{task.id}  {old[:70]!r}\n          → {new!r}")
                changed += 1
            activity = last and task.activity == last[0] and last[0] != last[1]
            if activity:
                tasks_changed += 1
            if args.dry_run:
                continue
            async with conn.transaction():
                if updates:
                    await conn.executemany(UPDATE, updates)
                if activity:
                    await conn.execute("UPDATE tasks SET activity = $2 WHERE id = $1 AND activity = $3", task.id, last[1], last[0])
    if saved:
        saved.close()
    verb = "would change" if args.dry_run else "changed"
    print(f"{seen} tool events: {verb} {changed}, kept {kept} without an input; {verb} {tasks_changed} task activities")
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())

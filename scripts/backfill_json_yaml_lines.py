#!/usr/bin/env python
"""Move .json/.yaml/.yml lines from the asset side of `task_changes` to the code side.

    .venv/bin/python scripts/backfill_json_yaml_lines.py --dry-run
    .venv/bin/python scripts/backfill_json_yaml_lines.py
    .venv/bin/python scripts/backfill_json_yaml_lines.py --undo

Run it before tasks count new lines under the new rule, or pass `--before` the
time the fix shipped: a row updated after that was already counted correctly,
and moving it again would count its JSON lines twice.

Since DEX-414 `dex.changes` counts `.json`, `.yaml` and `.yml` as code (they are
almost always skill and widget manifests or configs in dex), but every row of
`task_changes` written before that counted their lines as assets. This script
recounts, from each task's `diff` events the same way `backfill_changes.py`
does — lines added or modified, writes the tool refused left out — how many
lines a task changed in those files, and moves that many from `asset_lines` to
`code_lines`.

Old values are journaled to `~/.dex/backfill_json_yaml_lines/journal.json`;
`--undo` plays them back and renames the journal. A task already in the journal
is left alone, so reruns are harmless. Tasks still running are left alone: their
rows are being counted live, under the new rule already. Lines of these files a
command wrote with no diff (counted whole, design/25) cannot be told apart after
the fact and stay where they are.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import datetime
import json
import os
import sys
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dex.changes import is_work  # noqa: E402

JOURNAL_DIR = Path.home() / ".dex" / "backfill_json_yaml_lines"
JOURNAL = JOURNAL_DIR / "journal.json"

#: Lines per task in the JSON-named files its diffs touched (the extension check
#: is redone in Python with the same rule the runner uses).
MOVED = """
    WITH j AS (
        SELECT d.task_id, d.data->>'path' AS path, sum((d.data->>'additions')::int)::bigint AS lines
        FROM events d
        LEFT JOIN events r ON r.task_id = d.task_id AND r.type = 'tool_result'
                          AND r.data->>'id' = d.data->>'id' AND r.data->>'ok' = 'false'
        WHERE d.type = 'diff' AND d.task_id IS NOT NULL AND r.seq IS NULL
          AND (lower(d.data->>'path') LIKE '%.json' OR lower(d.data->>'path') LIKE '%.yaml'
               OR lower(d.data->>'path') LIKE '%.yml')
        GROUP BY 1, 2
    )
    SELECT tc.task_id, tc.code_lines, tc.asset_lines, j.path, j.lines
    FROM j
    JOIN task_changes tc ON tc.task_id = j.task_id
    JOIN tasks t ON t.id = j.task_id AND t.state <> 'running'
    WHERE ($1::timestamptz IS NULL OR tc.updated_at < $1)
    ORDER BY tc.task_id"""

UPDATE = "UPDATE task_changes SET code_lines = $2, asset_lines = $3, updated_at = now() WHERE task_id = $1"


def moved_lines(rows: list[asyncpg.Record]) -> dict[str, int]:
    """Per task, the lines its JSON/YAML diffs added, counted as the runner counts them."""
    total: dict[str, int] = collections.Counter()
    for row in rows:
        if is_work(row["path"]) and Path(row["path"]).suffix.lower() in (".json", ".yaml", ".yml"):
            total[row["task_id"]] += int(row["lines"])
    return total


async def undo(db: asyncpg.Connection, dry: bool) -> None:
    if not JOURNAL.exists():
        raise SystemExit("nothing to undo: no journal")
    journal = json.loads(JOURNAL.read_text())
    moved = [m for run in reversed(journal["runs"]) for m in reversed(run["moved"])]
    print(f"undo      {len(moved)} tasks back to their old values")
    if dry:
        return
    async with db.transaction():
        await db.executemany(UPDATE, [(m["task_id"], m["code_old"], m["assets_old"]) for m in moved])
    JOURNAL.rename(JOURNAL.with_suffix(".undone.json"))
    print("undone")


async def apply(db: asyncpg.Connection, dry: bool, before: str | None) -> None:
    done = set()
    if JOURNAL.exists():
        done = {m["task_id"] for run in json.loads(JOURNAL.read_text())["runs"] for m in run["moved"]}
    rows = await db.fetch(MOVED, before)
    moved = moved_lines(rows)

    updates: list[tuple[str, int, int]] = []
    journal_rows: list[dict] = []
    seen: set[str] = set()
    in_journal = skipped_short = 0
    for row in rows:
        task_id = row["task_id"]
        if task_id in seen:
            continue  # each task once, from its first row
        seen.add(task_id)
        lines = moved.get(task_id, 0)
        if lines <= 0:
            continue
        if task_id in done:
            in_journal += 1
            continue
        code_old, assets_old = int(row["code_lines"]), int(row["asset_lines"])
        if assets_old < lines:
            # The row never held these lines as assets; moving them would corrupt it.
            skipped_short += 1
            print(f"skip      {task_id}: {assets_old} asset lines, {lines} would move")
            continue
        updates.append((task_id, code_old + lines, assets_old - lines))
        journal_rows.append({"task_id": task_id, "code_old": code_old, "assets_old": assets_old, "lines": lines})

    verb = "would move" if dry else "moved"
    print(f"{len(moved)} tasks touched JSON/YAML files in their diffs; {verb} {len(updates)} rows' worth")
    for task_id, code, assets in updates[:20]:
        print(f"  {task_id}  {code} code lines, {assets} asset lines")
    if len(updates) > 20:
        print(f"  … and {len(updates) - 20} more")
    if in_journal:
        print(f"{in_journal} already in the journal, left alone")
    if skipped_short:
        print(f"{skipped_short} skipped: fewer asset lines than JSON/YAML lines")
    if dry or not updates:
        return
    async with db.transaction():
        await db.executemany(UPDATE, updates)
    JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    journal = json.loads(JOURNAL.read_text()) if JOURNAL.exists() else {"runs": []}
    journal["runs"].append({"at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
                            "moved": journal_rows})
    JOURNAL.write_text(json.dumps(journal, indent=1))
    print(f"journal   {JOURNAL}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn", default=os.environ.get("DEX_DATABASE_URL", "postgresql://127.0.0.1/dex"))
    parser.add_argument("--dry-run", action="store_true", help="show what would move, write nothing")
    parser.add_argument("--undo", action="store_true", help="put the old values back from the journal")
    parser.add_argument("--before", metavar="TIMESTAMP",
                        help="only move rows last updated before this time; a row updated after "
                             "the fix shipped was already counted under the new rule")
    args = parser.parse_args()
    before = None
    if args.before:
        before = datetime.datetime.fromisoformat(args.before)
        if before.tzinfo is None:
            before = before.replace(tzinfo=datetime.UTC)
    db = await asyncpg.connect(args.dsn)
    try:
        if args.undo:
            await undo(db, args.dry_run)
        else:
            await apply(db, args.dry_run, before)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

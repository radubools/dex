#!/usr/bin/env python
"""File the spend of past local-model tasks into `task_usage`, for the cost
dashboard (and its dex-remote mirror) to read.

A local model's spend never reached the rollup: the runner files the model
router's readings as differences while a task runs, but tasks that ran before
that filing existed have their truth on the task row itself -- `cost_usd` and
the token columns the router's last reading wrote -- and nowhere else. This
files that truth as one `inferred` row per task, at the task's finishing
hour, so the dashboard shows what those tasks cost.

Run once per dex, after the server has created the table:

    .venv/bin/python scripts/backfill_local_usage.py --dry-run
    .venv/bin/python scripts/backfill_local_usage.py

A task that already has a usage row is left alone, so reruns are harmless.
`--undo` removes the rows this script files -- they are re-derived from the
task rows (inferred, no skill, a local model, the cost and hour matching) --
and the dashboard counts them no more.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

#: A model the Mac serves through OpenCode, as `opencode.is_local` reads it.
LOCAL = "(t.model LIKE 'oc:local/%' OR t.model LIKE 'local/%')"


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--undo", action="store_true")
    args = parser.parse_args()
    db = await asyncpg.connect(os.environ.get("DEX_DATABASE_URL", "postgresql://127.0.0.1/dex"))

    if args.undo:
        result = await db.execute(
            f"""DELETE FROM task_usage u USING tasks t
                 WHERE u.task_id = t.id AND u.inferred AND u.skill = '' AND {LOCAL}
                   AND u.cost_usd = t.cost_usd
                   AND u.hour = date_trunc('hour', COALESCE(t.finished_at, t.created_at))""")
        await db.close()
        print(result)
        return

    tasks = await db.fetch(
        f"""SELECT t.id, t.cost_usd,
                   COALESCE(t.input_tokens, 0) AS input_tokens,
                   COALESCE(t.cache_read_tokens, 0) AS cache_read_tokens,
                   COALESCE(t.cache_write_tokens, 0) AS cache_write_tokens,
                   COALESCE(t.output_tokens, 0) AS output_tokens,
                   COALESCE(t.thinking_tokens, 0) AS thinking_tokens,
                   date_trunc('hour', COALESCE(t.finished_at, t.created_at)) AS hour
              FROM tasks t
             WHERE {LOCAL} AND t.cost_usd > 0
               AND NOT EXISTS (SELECT 1 FROM task_usage u WHERE u.task_id = t.id)
             ORDER BY t.created_at""")
    for t in tasks:
        print(f"{t['id']}  {t['hour']}  ${t['cost_usd']:.4f}  "
              f"in={t['input_tokens']} cached={t['cache_read_tokens']} out={t['output_tokens']} "
              f"thinking={t['thinking_tokens']}")
    if args.dry_run:
        await db.close()
        print(f"{len(tasks)} tasks -- dry run, nothing written")
        return
    await db.executemany(
        """INSERT INTO task_usage (task_id, hour, skill, cost_usd, input_tokens,
               cache_read_tokens, cache_write_tokens, output_tokens, thinking_tokens, inferred)
           VALUES ($1, $2, '', $3, $4, $5, $6, $7, $8, true)
           ON CONFLICT DO NOTHING""",
        [(t["id"], t["hour"], t["cost_usd"], t["input_tokens"], t["cache_read_tokens"],
          t["cache_write_tokens"], t["output_tokens"], t["thinking_tokens"]) for t in tasks],
    )
    await db.close()
    print(f"done: {len(tasks)} tasks filed")


if __name__ == "__main__":
    asyncio.run(main())

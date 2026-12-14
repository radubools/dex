"""Mark already-settled remote tasks settled, so the mirror pass skips them.

`mirror_all()` now polls only rows whose `settled` flag is false (DEX-372),
and `mirror()` sets that flag once a task, everything under it, and its
graph are all done and mirrored. Rows that were already like that before
the change start out unsettled, so the first ticks after it would re-query
every historical remote task once — the very cost the change removes —
before settling them one by one. This does that settling up front, with
the same condition `mirror()` uses:

    done AND graph_settled AND every remote_subtask done

Rerunnable: only rows that are not settled yet and meet the condition are
touched. `--undo` clears the flag on the rows that meet it (including any
the running mirror settled since); the next mirror pass re-settles them,
so undoing is safe.

    .venv/bin/python scripts/backfill_remote_tasks_settled.py --dry-run
    .venv/bin/python scripts/backfill_remote_tasks_settled.py
    .venv/bin/python scripts/backfill_remote_tasks_settled.py --undo
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dex.config import Config  # noqa: E402
from dex.db import Database  # noqa: E402

#: What mirror() settles a row on: the root done, the graph settled, and
#: every subtask done.
ELIGIBLE = """done AND graph_settled AND NOT EXISTS (
                 SELECT 1 FROM remote_subtasks s
                  WHERE s.root_id = remote_tasks.task_id AND NOT s.done)"""


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--undo", action="store_true",
                        help="clear the flag on rows that meet the condition again "
                             "(the next mirror pass re-settles them)")
    args = parser.parse_args()
    config = Config()
    db = Database(config.database_url)
    await db.connect()
    try:
        total = await db.pool.fetchval("SELECT count(*) FROM remote_tasks")
        if args.undo:
            rows = await db.pool.fetch(f"SELECT task_id FROM remote_tasks WHERE settled AND {ELIGIBLE}")
            if args.dry_run:
                print(f"would clear settled on {len(rows)} of {total} remote tasks: "
                      f"{', '.join(r['task_id'] for r in rows[:10])}")
                return
            await db.pool.execute(f"UPDATE remote_tasks SET settled = false WHERE settled AND {ELIGIBLE}")
            print(f"cleared settled on {len(rows)} of {total} remote tasks; "
                  f"the next mirror pass re-settles them")
            return

        rows = await db.pool.fetch(f"SELECT task_id FROM remote_tasks WHERE NOT settled AND {ELIGIBLE}")
        if args.dry_run:
            print(f"would settle {len(rows)} of {total} remote tasks: "
                  f"{', '.join(r['task_id'] for r in rows[:10])}")
            return
        await db.pool.execute(f"UPDATE remote_tasks SET settled = true WHERE NOT settled AND {ELIGIBLE}")
        print(f"settled {len(rows)} of {total} remote tasks")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

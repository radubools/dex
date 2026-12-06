#!/usr/bin/env python
"""Per-status rollups for the model router's requests logged before the rollups kept a status.

    .venv/bin/python scripts/backfill_router_status_rollups.py --dry-run
    .venv/bin/python scripts/backfill_router_status_rollups.py
    .venv/bin/python scripts/backfill_router_status_rollups.py --undo

Since 2026-12-06 the rollups have a `status` column: '*' for every request, as all rollups were
before, and one row per HTTP status ("200", "499", ...), which the page's status filter reads.
The router adds the second kind only for requests it logs from then on, so a status filter shows
nothing for older ones until this runs.

Run it once the router that writes the status column is running (its start adds the column).
Every per-status rollup, of every level, is worked out again from the `requests` table
(`router_stats.rollup`) and replaces what is there, so reruns are harmless. The '*' rollups are
not touched. A flush waits while it runs. `--undo` deletes the per-status rollups, those the
router has written since included: the page then shows nothing under a status filter until it
runs again.

The database is the router config's `stats.dsn` (`~/.dex/router.json`), or `--dsn`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).parent))
import router_stats as rs  # noqa: E402


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="~/.dex/router.json")
    ap.add_argument("--dsn", help="the stats database (default: the config's stats.dsn)")
    ap.add_argument("--dry-run", action="store_true", help="count what would be written, change nothing")
    ap.add_argument("--undo", action="store_true", help="delete the per-status rollups")
    a = ap.parse_args()
    dsn = a.dsn or rs.config_dsn(json.loads(Path(a.config).expanduser().read_text()).get("stats") or {})
    if not dsn:
        sys.exit("no stats database: pass --dsn or set stats.dsn in the config")
    c = await asyncpg.connect(dsn)
    try:
        # The column and primary key the router adds when it starts, in case it has not yet.
        await c.execute(rs.SCHEMA)
        if a.undo:
            n = await c.fetchval("SELECT count(*) FROM rollups WHERE status <> '*'")
            if not a.dry_run:
                await c.execute("DELETE FROM rollups WHERE status <> '*'")
            print(f"{'would delete' if a.dry_run else 'deleted'} {n} per-status rollups")
            return
        async with c.transaction():
            await c.execute("LOCK TABLE requests IN SHARE MODE")
            rows = [dict(r) for r in await c.fetch(rs.REQUESTS_WITH_KEYS)]
            roll = [v for (*_, st), v in rs.rollup(rows).items() if st != rs.ALL]
            for level in rs.LEVELS:
                mine = [v for v in roll if v["level"] == level]
                before = await c.fetchval("SELECT count(*) FROM rollups WHERE level = $1 AND status <> '*'", level)
                if not a.dry_run:
                    await c.execute("DELETE FROM rollups WHERE level = $1 AND status <> '*'", level)
                    await c.executemany(
                        f"INSERT INTO rollups ({', '.join(rs.ROLLUP_KEYS)}) "
                        f"VALUES ({', '.join(f'${i}' for i in range(1, len(rs.ROLLUP_KEYS) + 1))})",
                        [tuple(v[k] for k in rs.ROLLUP_KEYS) for v in mine])
                print(f"{level}: {len(mine)} per-status rollups {'would replace' if a.dry_run else 'replaced'} {before}")
        print(f"from {len(rows)} requests")
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())

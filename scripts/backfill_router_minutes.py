#!/usr/bin/env python
"""Minute rollups for the model router's requests logged before it kept minutes.

    .venv/bin/python scripts/backfill_router_minutes.py --dry-run
    .venv/bin/python scripts/backfill_router_minutes.py
    .venv/bin/python scripts/backfill_router_minutes.py --undo

Run it once the router that writes minute rollups is running: every minute rollup is worked
out again from the `requests` table (`router_stats.rebuild_level`) and replaces what is there,
so reruns are harmless, and minutes the new router already wrote come out the same. A flush
waits while it runs. `--undo` deletes the minute rollups, those the router writes included.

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
    ap.add_argument("--undo", action="store_true", help="delete the minute rollups")
    a = ap.parse_args()
    dsn = a.dsn or rs.config_dsn(json.loads(Path(a.config).expanduser().read_text()).get("stats") or {})
    if not dsn:
        sys.exit("no stats database: pass --dsn or set stats.dsn in the config")
    c = await asyncpg.connect(dsn)
    try:
        if a.undo:
            n = await c.fetchval("SELECT count(*) FROM rollups WHERE level = 'minute'")
            if not a.dry_run:
                await c.execute("DELETE FROM rollups WHERE level = 'minute'")
            print(f"{'would delete' if a.dry_run else 'deleted'} {n} minute rollups")
            return
        before = await c.fetchval("SELECT count(*) FROM rollups WHERE level = 'minute'")
        requests, buckets = await rs.rebuild_level(c, "minute", write=not a.dry_run)
        print(f"{requests} requests -> {buckets} minute rollups (per model and all) "
              f"{'would replace' if a.dry_run else 'replaced'} {before}")
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())

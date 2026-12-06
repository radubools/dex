#!/usr/bin/env python
"""Day, week, month and year rollups worked out again with bucket starts at the right UTC offset.

    .venv/bin/python scripts/backfill_router_dst_buckets.py --dry-run
    .venv/bin/python scripts/backfill_router_dst_buckets.py
    .venv/bin/python scripts/backfill_router_dst_buckets.py --undo

Until 2026-12-06 `router_stats.buckets` gave a day, week, month or year the UTC offset of the
request inside it, not the one in force when the period starts. So across a daylight-saving
change a bucket was stored at the wrong instant: November's month started at 00:00 PST, which is
01:00 PDT. Requests around a change were split between two buckets, and a page stepping back a
year found two Novembers and no March. Minutes and hours were right and are left alone.

Run it once the router with the fixed `buckets` is running. Each level is worked out again from
the `requests` table (`router_stats.rebuild_level`) and replaces what is there, so reruns are
harmless. A flush waits while it runs. Before the first run replaces them, the old rollups of
those levels are copied to `rollups_pre_dst`; `--undo` puts them back.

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

LEVELS = ("day", "week", "month", "year")
BACKUP = "rollups_pre_dst"


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="~/.dex/router.json")
    ap.add_argument("--dsn", help="the stats database (default: the config's stats.dsn)")
    ap.add_argument("--dry-run", action="store_true", help="count what would be written, change nothing")
    ap.add_argument("--undo", action="store_true", help=f"put back the rollups saved in {BACKUP}")
    a = ap.parse_args()
    dsn = a.dsn or rs.config_dsn(json.loads(Path(a.config).expanduser().read_text()).get("stats") or {})
    if not dsn:
        sys.exit("no stats database: pass --dsn or set stats.dsn in the config")
    c = await asyncpg.connect(dsn)
    try:
        saved = await c.fetchval("SELECT to_regclass($1) IS NOT NULL", BACKUP)
        if a.undo:
            if not saved:
                sys.exit(f"nothing to undo: no {BACKUP} table")
            n = await c.fetchval(f"SELECT count(*) FROM {BACKUP}")
            if not a.dry_run:
                async with c.transaction():
                    await c.execute("DELETE FROM rollups WHERE level = ANY($1::text[])", list(LEVELS))
                    await c.execute(f"INSERT INTO rollups SELECT * FROM {BACKUP}")
                    await c.execute(f"DROP TABLE {BACKUP}")
            print(f"{'would put back' if a.dry_run else 'put back'} {n} rollups from {BACKUP}")
            return
        if not saved and not a.dry_run:
            levels = ", ".join(f"'{lv}'" for lv in LEVELS)
            await c.execute(f"CREATE TABLE {BACKUP} AS SELECT * FROM rollups WHERE level IN ({levels})")
            print(f"saved the old {', '.join(LEVELS)} rollups in {BACKUP}")
        for level in LEVELS:
            before = await c.fetchval("SELECT count(*) FROM rollups WHERE level = $1", level)
            read, written = await rs.rebuild_level(c, level, write=not a.dry_run)
            print(f"{level}: {read} requests -> {written} rollups "
                  f"{'would replace' if a.dry_run else 'replaced'} {before}")
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())

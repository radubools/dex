#!/usr/bin/env python
"""Give the model router's requests logged before it kept API keys a key: "benchmark" for those
logged since `--benchmark-since` (default: the start of today, when every request was a
benchmark's), "local" for the rest.

    .venv/bin/python scripts/backfill_router_api_key.py --dry-run
    .venv/bin/python scripts/backfill_router_api_key.py
    .venv/bin/python scripts/backfill_router_api_key.py --benchmark-since 2026-12-05T00:00
    .venv/bin/python scripts/backfill_router_api_key.py --undo

Run it once the router that logs keys is running: its start adds the `api_keys` table, the
requests' `api_key_id` and the rollups' `api_key`. Only requests without a key are given one;
then every rollup level is worked out again from the requests, so the Metrics page's API key
filter has the per-key rollups too. Rerunnable. `--undo` takes the key off the requests it gave
one (the newest of them is kept in ~/.dex/router-api-key-backfill.json) and rebuilds the rollups.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).parent))
import router_stats as rs  # noqa: E402

MARK = Path("~/.dex/router-api-key-backfill.json").expanduser()
BENCHMARK = "benchmark"


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="~/.dex/router.json")
    ap.add_argument("--dsn", help="the stats database (default: the config's stats.dsn)")
    ap.add_argument("--benchmark-since", help="requests from then on are the benchmark's (ISO time; default: today)")
    ap.add_argument("--dry-run", action="store_true", help="count only")
    ap.add_argument("--undo", action="store_true", help="take the key off the requests this gave one")
    a = ap.parse_args()
    config = json.loads(Path(a.config).expanduser().read_text())
    c = await asyncpg.connect(a.dsn or rs.config_dsn(config.get("stats") or {}))
    try:
        if not await c.fetchval("SELECT to_regclass('api_keys') IS NOT NULL"):
            sys.exit("the stats database has no api_keys yet: restart the router (its start adds it), then run this")
        if a.undo:
            last = json.loads(MARK.read_text())["last_id"]
            n = await c.fetchval("SELECT count(*) FROM requests WHERE id <= $1 AND api_key_id IS NOT NULL", last)
            print(f"{n} requests to take the key off (up to id {last})")
            if not a.dry_run:
                await c.execute("UPDATE requests SET api_key_id = NULL WHERE id <= $1", last)
        else:
            since = (datetime.fromisoformat(a.benchmark_since) if a.benchmark_since
                     else datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)).astimezone()
            bench = await c.fetchval("SELECT count(*) FROM requests WHERE api_key_id IS NULL AND at >= $1", since)
            local = await c.fetchval("SELECT count(*) FROM requests WHERE api_key_id IS NULL AND at < $1", since)
            last = await c.fetchval("SELECT max(id) FROM requests WHERE api_key_id IS NULL")
            print(f"{bench} requests since {since.isoformat(timespec='minutes')} get {BENCHMARK!r}, "
                  f"{local} before it get {rs.DEFAULT_KEY!r}")
            if not a.dry_run and last is not None:
                ids = await rs.key_ids(c, {BENCHMARK, rs.DEFAULT_KEY}, {})
                async with c.transaction():
                    await c.execute("UPDATE requests SET api_key_id = $1 WHERE api_key_id IS NULL AND at >= $2",
                                    ids[BENCHMARK], since)
                    await c.execute("UPDATE requests SET api_key_id = $1 WHERE api_key_id IS NULL", ids[rs.DEFAULT_KEY])
                mark = json.loads(MARK.read_text()) if MARK.exists() else {}
                MARK.write_text(json.dumps({"last_id": max(last, mark.get("last_id", 0))}))
        for level in rs.LEVELS:
            read, written = await rs.rebuild_level(c, level, not a.dry_run)
            print(f"{level}: {written} rollups {'to write' if a.dry_run else 'written'} from {read} requests")
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())

#!/usr/bin/env python
"""Clear the decode speed of logged router requests that wrote a single token.

    .venv/bin/python scripts/backfill_router_single_token_speed.py --dry-run
    .venv/bin/python scripts/backfill_router_single_token_speed.py
    .venv/bin/python scripts/backfill_router_single_token_speed.py --undo

A request with one output token (the benchmark's prefill phase asks for max_tokens=1) has almost
no decode time, so its logged `out_tps` read tens of thousands of tokens a second. The router no
longer works one out (router_stats.MIN_DECODE_TOKENS); this sets the stored ones to NULL and
rebuilds the rollups, whose decode speed counted those tokens. Rerunnable. `--undo` puts the old
figure back (output tokens over decode time, as it was worked out) and rebuilds the rollups the old way.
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

WHERE = f"tokens_out IS NOT NULL AND tokens_out < {rs.MIN_DECODE_TOKENS} AND decode_ms > 0"


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="~/.dex/router.json")
    ap.add_argument("--dsn", help="the stats database (default: the config's stats.dsn)")
    ap.add_argument("--dry-run", action="store_true", help="count only")
    ap.add_argument("--undo", action="store_true", help="put the old figures back")
    a = ap.parse_args()
    config = json.loads(Path(a.config).expanduser().read_text())
    c = await asyncpg.connect(a.dsn or rs.config_dsn(config.get("stats") or {}))
    try:
        if a.undo:
            n = await c.fetchval(f"SELECT count(*) FROM requests WHERE {WHERE} AND out_tps IS NULL")
            print(f"{n} requests to restore")
            if not a.dry_run:
                await c.execute(f"UPDATE requests SET out_tps = tokens_out / (decode_ms / 1000) "
                                f"WHERE {WHERE} AND out_tps IS NULL")
                rs.MIN_DECODE_TOKENS = 0
        else:
            n = await c.fetchval(f"SELECT count(*) FROM requests WHERE {WHERE} AND out_tps IS NOT NULL")
            print(f"{n} requests with a one-token decode speed")
            if not a.dry_run:
                await c.execute(f"UPDATE requests SET out_tps = NULL WHERE {WHERE}")
        for level in rs.LEVELS:
            read, written = await rs.rebuild_level(c, level, not a.dry_run)
            print(f"{level}: {written} buckets {'to rebuild' if a.dry_run else 'rebuilt'} from {read} requests")
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main())

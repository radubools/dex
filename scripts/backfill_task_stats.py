"""Task stats read back from the model router, for local-model tasks.

The router counts every request's tokens itself (the X-Task-Id each local
request carries), and the runner now persists those counts while a task
runs. Tasks that ran before that keep what the agent reported — and for
local models the agent's reports add up wrong (contexts of millions of
tokens). This re-reads the router's sums for every oc:local task it still
remembers and writes them back.

A task the router only remembers part of — its first request much later
than the task's start, so the router's memory begins mid-task — is left
alone: a partial sum would understate the task.

    scripts/backfill_task_stats.py [--router URL] [--dry-run] [--dsn URL]

The router: --router, sau DEX_MODEL_ROUTER, sau http://127.0.0.1:8300.
The DSN: --dsn, sau DEX_DATABASE_URL, sau postgresql://localhost/dex.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

BATCH = 400
# The router's first request for the task may be at most this much later than
# the task's own start; beyond that the sums only cover part of the task.
LATE_START_S = 600.0


def fetch_router(router: str, ids: list[str]) -> dict:
    url = f"{router.rstrip('/')}/api/tasks?ids={','.join(urllib.parse.quote(i) for i in ids)}"
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.loads(r.read()).get("tasks") or {}


def row_names(model: str) -> set[str]:
    """The served ids the router knows this oc:local model by."""
    try:
        from dex import opencode
        entry = opencode._local(model) or {}
    except Exception:
        entry = {}
    return {str(entry.get(k) or "").lower() for k in ("served", "id")} - {""}


async def main() -> None:
    ap = argparse.ArgumentParser(description="Backfill local-model task stats from the router")
    ap.add_argument("--router", default=os.environ.get("DEX_MODEL_ROUTER") or "http://127.0.0.1:8300")
    ap.add_argument("--dsn", default=os.environ.get("DEX_DATABASE_URL") or "postgresql://localhost/dex")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    pool = await asyncpg.create_pool(args.dsn)
    rows = await pool.fetch(
        "SELECT id, model, created_at, context_tokens, cache_read_tokens, cost_usd "
        "FROM tasks WHERE model LIKE 'oc:local%' ORDER BY created_at")
    print(f"{len(rows)} oc:local tasks; router: {args.router}")

    by_id: dict[str, list] = {}
    ids = [r["id"] for r in rows]
    for i in range(0, len(ids), BATCH):
        try:
            by_id.update(fetch_router(args.router, ids[i:i + BATCH]))
        except Exception as e:
            print(f"  router batch at {i}: {e}")

    fixed = partial = unknown = 0
    for r in rows:
        cand = by_id.get(r["id"]) or []
        names = row_names(r["model"])
        row = (next((c for c in cand if str(c.get("model") or "").lower() in names), None)
               or (cand[0] if len(cand) == 1 else None))
        if row is None:
            unknown += 1
            continue
        first = row.get("first_at")
        partial_row = False
        if first and r["created_at"] is not None:
            try:
                began = datetime.fromisoformat(first)
                if (began - r["created_at"]).total_seconds() > LATE_START_S:
                    partial_row = True
            except ValueError:
                pass
        ctx = int(row.get("context_tokens") or 0)
        if partial_row:
            # The router's memory begins mid-task: its sums cover only part
            # of the task, but the latest request's prompt is the window's
            # size now — fix the context, leave the sums alone.
            if ctx > 0 and not args.dry_run:
                async with pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE tasks SET context_tokens = $2 WHERE id = $1", r["id"], ctx)
            partial += 1
            continue
        tin = int(row.get("tokens_in") or 0)
        cached = int(row.get("tokens_cached") or 0)
        counts = {
            "context_tokens": ctx,
            "input_tokens": max(0, tin - cached),
            "cache_read_tokens": cached,
            "cache_write_tokens": 0,
            "output_tokens": int(row.get("tokens_out") or 0),
            "thinking_tokens": int(row.get("tokens_reasoning") or 0),
        }
        cost = float(row.get("cost_total") or 0)
        if args.dry_run:
            print(f"  {r['id']}: ctx {r['context_tokens']} -> {ctx}, "
                  f"cache_read {r['cache_read_tokens']} -> {cached}, cost {r['cost_usd']} -> {cost or 'keep'}")
            fixed += 1
            continue
        async with pool.acquire() as conn:
            await conn.execute(
                """UPDATE tasks SET context_tokens = $2, input_tokens = $3, cache_read_tokens = $4,
                          cache_write_tokens = $5, output_tokens = $6, thinking_tokens = $7
                   WHERE id = $1""",
                r["id"], counts["context_tokens"], counts["input_tokens"], counts["cache_read_tokens"],
                counts["cache_write_tokens"], counts["output_tokens"], counts["thinking_tokens"])
            if cost > 0:
                await conn.execute(
                    "UPDATE tasks SET cost_usd = $2, cost_is_estimate = false WHERE id = $1",
                    r["id"], cost)
        fixed += 1
    await pool.close()
    print(f"fixed {fixed}, left alone (partial router memory) {partial}, no router data {unknown}")


if __name__ == "__main__":
    asyncio.run(main())

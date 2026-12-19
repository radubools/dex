#!/usr/bin/env python3
"""Backfill lineage: legăturile care precedeau tool-ul add_lineage.

Douce surse, ambele idempotente (UNIQUE src,dst,kind + ON CONFLICT DO NOTHING):

1. `replaces` — o propunere care declară că înlocuiește todo-uri în așteptare:
   ideea pe care o poartă a fost explorată de înlocuitele. kind 'supersedes'.
2. Text de idee similar — task-uri din același proiect ale căror title+problem
   au destule cuvinte de conținut în comun (Jaccard >= --threshold): task-ul
   mai târziu a explorat probabil ideea celui mai vechi. kind 'inferred',
   cel mult --per-task muchii per task, cele mai tari primele.

Utilizare:
    ~/dex/.venv/bin/python scripts/backfill_lineage.py [--threshold 0.35]
        [--per-task 5] [--window 300] [--limit-tasks 6000] [--dry-run] [--dsn URL]

DSN-ul: --dsn, sau DEX_DATABASE_URL, sau postgresql://localhost/dex.
Rulare fără server oprit: tabelele se creează idempotent; serverul rulează
schema.sql la pornire și creează același tables — de două ori, fără pagubă.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re

import asyncpg

SCHEMA = """
CREATE TABLE IF NOT EXISTS lineage (
    id           BIGSERIAL PRIMARY KEY,
    project      TEXT NOT NULL DEFAULT '',
    src_task     TEXT NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    dst_task     TEXT NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    kind         TEXT NOT NULL DEFAULT 'explored',
    note         TEXT NOT NULL DEFAULT '',
    origin_kind  TEXT NOT NULL DEFAULT '',
    declared_by  TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (src_task, dst_task, kind)
);
CREATE INDEX IF NOT EXISTS lineage_src_idx ON lineage (src_task);
CREATE INDEX IF NOT EXISTS lineage_dst_idx ON lineage (dst_task);
"""

STOP = set("""
pentru care este sunt sau sau din cu de la in ca mai dar daca caticata
acest aceasta aceste fiecare atunci doar foile toate untul undeva
the this that with from have has had are was were not you your their they
will would could should about into over under between through during
task tasks project thread threads todo todos dex run runs running state
""".split())


def tokens(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-zăâîșțĂÂÎȘȚ]{5,}", text or "")
            if w.lower() not in STOP}


def origin_of(scope: str | None) -> str:
    return {"ideation": "ideation", "todos": "todo"}.get(str(scope or ""), "task")


async def main() -> None:
    ap = argparse.ArgumentParser(description="Backfill lineage (supersedes + text similar)")
    ap.add_argument("--dsn", default=os.environ.get("DEX_DATABASE_URL") or "postgresql://localhost/dex")
    ap.add_argument("--threshold", type=float, default=0.45, help="Jaccard minim pt. 'text similar'")
    ap.add_argument("--per-task", type=int, default=3, help="max muchii 'inferred' per task")
    ap.add_argument("--window", type=int, default=300, help="câte task-uri mai vechi de comparat")
    ap.add_argument("--limit-tasks", type=int, default=6000, help="max task-uri luate în seamă")
    ap.add_argument("--dry-run", action="store_true", help="număra și arată, fără să scrie")
    args = ap.parse_args()

    conn = await asyncpg.connect(args.dsn)
    try:
        if not args.dry_run:
            await conn.execute(SCHEMA)

        # --- 1. replaces: declarațiile de înlocuire din options ---
        repl_rows = await conn.fetch(
            "SELECT id, project, options->'replaces' AS repl FROM tasks WHERE options ? 'replaces'")
        sup = 0
        for r in repl_rows:
            raw = r["repl"]
            try:
                refs = json.loads(raw) if isinstance(raw, str) else (raw or [])
            except json.JSONDecodeError:
                continue
            if not isinstance(refs, list):
                continue
            for ref in refs:
                ref = str(ref).strip()
                if not ref or ref == r["id"]:
                    continue
                scope = await conn.fetchval("SELECT scope FROM tasks WHERE id = $1", ref)
                if scope is None:
                    continue
                if args.dry_run:
                    print(f"[dry] supersedes: {ref} -> {r['id']}")
                    sup += 1
                    continue
                tag = await conn.execute(
                    """INSERT INTO lineage (project, src_task, dst_task, kind, note, origin_kind, declared_by)
                       VALUES ($1, $2, $3, 'supersedes', $4, $5, NULL)
                       ON CONFLICT (src_task, dst_task, kind) DO NOTHING""",
                    r["project"], ref, r["id"], "backfill: replaces declaration", origin_of(scope))
                if tag.endswith("1"):
                    sup += 1

        # --- 2. text de idee similar, per proiect, cronologic ---
        tasks = await conn.fetch(
            """SELECT id, project, scope, title, problem FROM tasks
                WHERE state <> 'archived' AND length(coalesce(problem, '')) > 60
                  AND coalesce(project, '') <> ''
                ORDER BY project, created_at DESC LIMIT $1""", args.limit_tasks)
        by_project: dict[str, list] = {}
        for t in tasks:
            by_project.setdefault(t["project"], []).append(t)

        inf = 0
        for project, ts in by_project.items():
            ts = ts[:args.window + args.per_task]
            for i, later in enumerate(ts):
                lt = tokens(f"{later['title'] or ''} {(later['problem'] or '')[:1500]}")
                if len(lt) < 8:
                    continue
                cands = []
                for earlier in ts[i + 1:i + 1 + args.window]:
                    et = tokens(f"{earlier['title'] or ''} {(earlier['problem'] or '')[:1500]}")
                    if len(et) < 8:
                        continue
                    jac = len(lt & et) / len(lt | et)
                    if jac >= args.threshold:
                        cands.append((jac, earlier))
                cands.sort(key=lambda c: -c[0])
                for jac, earlier in cands[:args.per_task]:
                    if args.dry_run:
                        print(f"[dry] inferred: {earlier['id']} -> {later['id']} "
                              f"(j={jac:.2f}) {(later['title'] or '')[:60]}")
                        inf += 1
                        continue
                    tag = await conn.execute(
                        """INSERT INTO lineage (project, src_task, dst_task, kind, note, origin_kind, declared_by)
                           VALUES ($1, $2, $3, 'inferred', $4, $5, NULL)
                           ON CONFLICT (src_task, dst_task, kind) DO NOTHING""",
                        project, earlier["id"], later["id"],
                        f"backfill: similar idea text (jaccard {jac:.2f})", origin_of(earlier["scope"]))
                    if tag.endswith("1"):
                        inf += 1

        total = None if args.dry_run else await conn.fetchval("SELECT count(*) FROM lineage")
        print(f"supersedes: {sup}, inferred: {inf}"
              + (f", total în lineage: {total}" if total is not None else " (dry-run)"))
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
#!/usr/bin/env python3
"""Dă tabelelor grafului de cunoștințe (`mail_kg`, schema `kg`) coloana
`created_by` — cine a adăugat fiecare rând.

De la schimbarea din 2026-12-29 dex trece fiecărui task un `DEX_CREATED_BY`
în environment (`dex` pentru rulările lui autonome — ideation și tot ce
pornește el — altfel username-ul celui logat local sau email-ul expeditorului
remote), iar `kg.py` scrie valoarea în fiecare rând: entități, aliasuri,
relații, facts și evenimente de cronologie. Relations/facts/timeline_events
o scriau deja; entities și aliases nu, deci graful nu știa cine a adăugat
nodurile. Scriptul adaugă coloana acolo unde lipsește.

Rulant pe instanța care are baza `mail_kg` (aici baza nu există — grafurile
MailRAG trăiesc pe cealaltă mașină). Aditiv și idempotent: coloanele existente
nu sunt atinse, iar rândurile de dinaintea schimbării rămân cu `created_by`
NULL — nu se știe cine le-a adăugat, și nu se inventează. Nu suprascrie
date, deci nu are `--undo`; anularea e manuală:
`ALTER TABLE kg.<tabel> DROP COLUMN created_by`.

    KG_DSN="host=... dbname=mail_kg user=..." \
        ~/dex/.venv/bin/python scripts/backfill_kg_created_by.py --dry-run
    ~/dex/.venv/bin/python scripts/backfill_kg_created_by.py
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import asyncpg

#: Same default the ontology skill's `kg.py` connects with.
DEFAULT_DSN = "host=127.0.0.1 port=5432 dbname=mail_kg user=adrianparadovschi"

#: Every table the graph writes to. All five carry (or should carry) the
#: column; the first three already did when `kg.py` started writing it.
TABLES = ("entities", "aliases", "relations", "facts", "timeline_events")


def as_uri(dsn: str) -> str:
    """The DSN as asyncpg wants it: a URI. `kg.py` speaks libpq's keyword form
    (`host=... dbname=...`), and the instance may well have `KG_DSN` set that
    way for it, so both are accepted."""
    if dsn.startswith(("postgres://", "postgresql://")):
        return dsn
    parts: dict[str, str] = {}
    for chunk in dsn.split():
        if "=" in chunk:
            key, _, value = chunk.partition("=")
            parts[key.strip()] = value.strip().strip("'")
    host = parts.get("host") or parts.get("hostaddr") or "127.0.0.1"
    port = f":{parts['port']}" if parts.get("port") else ""
    creds = ""
    if parts.get("user"):
        creds = parts["user"]
        if parts.get("password"):
            creds += f":{parts['password']}"
        creds += "@"
    name = parts.get("dbname") or parts.get("database") or "postgres"
    return f"postgresql://{creds}{host}{port}/{name}"


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be added, change nothing")
    parser.add_argument("--dsn", default=os.environ.get("KG_DSN") or DEFAULT_DSN,
                        help="the mail_kg DSN (or KG_DSN; the kg.py default when unset)")
    args = parser.parse_args()

    conn = await asyncpg.connect(as_uri(args.dsn))
    try:
        for table in TABLES:
            exists = await conn.fetchval(
                "SELECT 1 FROM information_schema.tables"
                " WHERE table_schema = 'kg' AND table_name = $1", table,
            )
            if not exists:
                print(f"kg.{table}: no such table — skipped (is the graph set up here?)")
                continue
            has = await conn.fetchval(
                "SELECT 1 FROM information_schema.columns"
                " WHERE table_schema = 'kg' AND table_name = $1 AND column_name = 'created_by'",
                table,
            )
            if has:
                print(f"kg.{table}: created_by already present")
                continue
            if args.dry_run:
                print(f"kg.{table}: would ADD COLUMN created_by TEXT")
                continue
            await conn.execute(f"ALTER TABLE kg.{table} ADD COLUMN created_by TEXT")
            print(f"kg.{table}: added created_by TEXT")
    finally:
        await conn.close()
    if args.dry_run:
        print("dry run — nothing changed")


if __name__ == "__main__":
    asyncio.run(main())

"""Give every entity type in every project's graph its emoji.

The ontology skill stores an entity's type as `emoji name`, and the library
of types (`kg.entity_types`) is what keeps one type one spelling. This walks
every project that has a graph — the `kg:<project>` setting or the
`<project>_kg` convention — and:

- creates the library if the graph does not have it (the same DDL the skill's
  `init` carries),
- registers every type the graph uses: the emoji the map carries for the
  common constructs, or one from the palette a name always draws otherwise —
  the same picks the skill's `kg.py` makes for a type it registers itself,
- rewrites `kg.entities.type` to the library's `emoji name` form, guarding
  the `(type, normal_name)` uniqueness: a type that would collide with one
  already in that form is reported, not forced.

Rerunnable: a type that already carries its emoji is registered, not
rewritten twice. `--dry-run` reports without writing. `--undo` returns a
graph to its pre-library state — the leading emoji stripped off every entity
type and the library emptied (types registered since the backfill included;
the skill re-registers what entities use, in the emoji they then bring).

The remote mirrors follow on their own: the bridge mirrors a project's graph
when its digest changes, so the dex-remote page's copy picks up the new types
on its next tick.

    .venv/bin/python scripts/backfill_kg_entity_types.py --dry-run
    .venv/bin/python scripts/backfill_kg_entity_types.py
    .venv/bin/python scripts/backfill_kg_entity_types.py --undo
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Never write .pyc files into src/dex: the user's server runs with --reload
# watching that directory, and this script must not be a reason it restarts.
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))

import asyncpg  # noqa: E402

from dex.config import Config  # noqa: E402
from dex.db import Database  # noqa: E402
from dex.kg import dsn_for  # noqa: E402
from dex.store import SettingsStore  # noqa: E402

# The same map and palette the skill's kg.py (e16f38) carries: what a common
# construct wears, and what a type the map does not know draws when the write
# brings no emoji of its own. The skill is the source of truth for the writes
# that come after this one; this copy is for the types that exist now.
EMOJI = {
    "artifact": "🏺", "army": "⚔️", "character": "🎭", "civilization": "🏛️",
    "client": "🤝", "creature": "🐉", "event": "📜", "figure": "👤",
    "god": "⚡", "group": "👥", "person": "👤", "place": "📍",
    "species": "🧬", "subject": "🏷️", "supplier": "🚚",
}
PALETTE = ("🔶", "🔷", "🔸", "🔹", "🟠", "🟡", "🟢", "🔵", "🟣", "🟤", "⚪", "⚫")

_LEADING_EMOJI = re.compile(
    "^[\U0001F000-\U0001FAFF\u2190-\u2BFF\uFE0F\u200D\u20E3]+"
    "[ \t]*", re.UNICODE)

# The skill's DDL, verbatim: the library a graph gets if it does not have one.
TABLE_SQL = """
CREATE TABLE IF NOT EXISTS kg.entity_types (
    normal_name TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    emoji TEXT NOT NULL,
    created_by TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def bare_type(raw: str) -> str:
    return re.sub(r"\s+", " ", _LEADING_EMOJI.sub("", raw)).strip()


def pick_emoji(name: str) -> str:
    digest = hashlib.sha256(re.sub(r"\s+", " ", name.strip().lower()).encode()).hexdigest()
    return PALETTE[int(digest, 16) % len(PALETTE)]


async def undo_db(conn: asyncpg.Connection, dry: bool) -> None:
    rows = await conn.fetch("SELECT name, emoji FROM kg.entity_types ORDER BY name")
    if dry:
        print(f"  would strip the emoji off {len(rows)} library types and empty the library")
        return
    for r in rows:
        await conn.execute(
            "UPDATE kg.entities SET type = $1 WHERE type = $2 || ' ' || $1",
            r["name"], r["emoji"])
    await conn.execute("DELETE FROM kg.entity_types")
    print(f"  stripped {len(rows)} types, library emptied")


async def backfill_db(conn: asyncpg.Connection, dry: bool) -> None:
    if not dry:
        await conn.execute(TABLE_SQL)
    types = [r["type"] for r in
             await conn.fetch("SELECT DISTINCT type FROM kg.entities ORDER BY type")]
    rewritten = skipped = 0
    for old in types:
        hit = _LEADING_EMOJI.match(old)
        if hit:
            emoji = hit.group(0).strip()
            bare = bare_type(old)
        else:
            bare = old.strip()
            emoji = EMOJI.get(bare.lower()) or pick_emoji(bare)
        if not bare:
            print(f"  ! type {old!r} is an emoji without a name — left alone")
            continue
        display = f"{emoji} {bare}"
        if not dry:
            await conn.execute(
                """INSERT INTO kg.entity_types (normal_name, name, emoji, created_by)
                   VALUES (lower($1), $1, $2, 'backfill') ON CONFLICT (normal_name) DO NOTHING""",
                bare, emoji)
        if display == old:
            continue
        if dry:
            print(f"  would rewrite {old!r} -> {display!r}")
            rewritten += 1
            continue
        # (type, normal_name) is unique: a row already in that form blocks
        # the rewrite — reported, never forced.
        moved = await conn.execute(
            """UPDATE kg.entities e SET type = $1
                WHERE e.type = $2
                  AND NOT EXISTS (SELECT 1 FROM kg.entities x
                                   WHERE x.type = $1 AND x.normal_name = e.normal_name
                                     AND x.id <> e.id)""",
            display, old)
        n = int(moved.split()[-1])
        rewritten += n
        if n == 0:
            skipped += 1
            print(f"  ! {old!r} -> {display!r} collides with a type already in that form")
    print(f"  {len(types)} types, {rewritten} rows rewritten, {skipped} collisions"
          + (" (dry run — nothing written)" if dry else ""))


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--undo", action="store_true",
                        help="strip the emoji back off and empty the libraries")
    args = parser.parse_args()

    config = Config()
    db = Database(config.database_url)
    await db.connect()
    settings = SettingsStore(db)
    slugs = [r["slug"] for r in await db.pool.fetch("SELECT slug FROM projects ORDER BY slug")]
    found = 0
    try:
        for slug in slugs:
            dsn = await dsn_for(settings, config, slug)
            try:
                conn = await asyncpg.connect(dsn, timeout=10)
            except asyncpg.InvalidCatalogNameError:
                continue  # a project without a graph yet
            except (OSError, asyncpg.PostgresError) as exc:
                print(f"{slug}: graph unreachable at {dsn}: {exc}")
                continue
            try:
                has_kg = await conn.fetchval(
                    "SELECT 1 FROM information_schema.schemata WHERE schema_name = 'kg'")
                if not has_kg:
                    continue
                found += 1
                print(f"{slug}:")
                if args.undo:
                    await undo_db(conn, args.dry_run)
                else:
                    await backfill_db(conn, args.dry_run)
            finally:
                await conn.close()
    finally:
        await db.close()
    print(f"{found} graph database{'s' if found != 1 else ''} checked")


if __name__ == "__main__":
    asyncio.run(main())

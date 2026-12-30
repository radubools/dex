#!/usr/bin/env python3
"""The project's knowledge graph — PostgreSQL, schema `kg`.

Entities (the project's constructs, as the project guide names them) and the
relations between them, kept in the project's own database. Every row says
who did what: `created_by` on add, `updated_by` on every change, `removed_by`
on removal. Dex passes the task's attribution as `DEX_CREATED_BY` (`dex` for
its own runs, the maker's username or email otherwise); an explicit
`KGCreatedBy` wins over both, and the OS user is the fallback for a hand run.

Entities and relations can carry an `epoch` — a named period of the project's
story ("Ancient", "The Founding"…) — `--epoch` on add or modify; the graph
view filters on it, and tasks organise the graph into the epochs the project
names.

Every entity type carries an emoji, and the library of types (`kg.entity_types`)
is what makes them one type: an entity's `type` is stored as `emoji name`, a
write whose type the library knows is stored in the library's form whatever
casing or emoji the write brought, and a type the library has never seen is
registered now — the emoji this write brings, or one the name always draws —
committed, so later writes reuse it. `types` lists the library.

Commands:
  init                                            create the schema if missing
  types                                           the library of entity types
  ids     "name" [--type T] [--exact]             entity ids by name/alias (dedupe first!)
  find    "text" [--limit 10]                     search entities + relations
  entity  --type T --name N [--desc D] [--epoch E]   add (an existing one is updated;
                                                     T goes through the library)
          --id ID [--type T] [--name N] [--desc D] [--epoch E]   modify
          --remove ID                             hide
  alias   --entity ID --alias A                   add
          --remove --entity ID --alias A          hide
  relation --src ID --dst ID --relation L [--confidence F] [--note N] [--epoch E]   add
           --id ID [--note N] [--confidence F] [--epoch E]                       modify
           --remove ID                                                  hide
  neighbors ID [--depth 2]                        the entity's neighbourhood
  dump    [--limit 200]                           the graph as it stands
  stats                                           counts

Removing hides a row (`removed_by`/`removed_at`): nothing is destroyed, no
read ever shows a hidden row, and adding it again brings it back.

Run with psql from Postgres.app only (no Python packages). The database is
the project's own — the one the project guide names:
  KG_DSN="host=127.0.0.1 port=5432 dbname=<project>_kg"
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys

PSQL = "/Applications/Postgres.app/Contents/Versions/latest/bin/psql"
DSN = os.environ.get("KG_DSN") or ""

# Who signs the writes: the task this runs under (`DEX_CREATED_BY`, set by the
# runner — `dex` for its own runs, the maker's username or email otherwise),
# an explicit `KGCreatedBy`, else the OS user running the script by hand.
CREATED_BY = (
    os.environ.get("KGCreatedBy")
    or os.environ.get("DEX_CREATED_BY")
    or os.environ.get("USER")
    or "kg.py"
)

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS kg;
CREATE TABLE IF NOT EXISTS kg.entities (
    id BIGSERIAL PRIMARY KEY,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    normal_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    epoch TEXT,
    created_by TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT, updated_at TIMESTAMPTZ,
    removed_by TEXT, removed_at TIMESTAMPTZ,
    UNIQUE (type, normal_name)
);
CREATE TABLE IF NOT EXISTS kg.aliases (
    id BIGSERIAL PRIMARY KEY,
    entity_id BIGINT NOT NULL REFERENCES kg.entities (id),
    alias TEXT NOT NULL,
    normal_alias TEXT NOT NULL,
    created_by TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT, updated_at TIMESTAMPTZ,
    removed_by TEXT, removed_at TIMESTAMPTZ,
    UNIQUE (entity_id, normal_alias)
);
CREATE TABLE IF NOT EXISTS kg.relations (
    id BIGSERIAL PRIMARY KEY,
    src BIGINT NOT NULL REFERENCES kg.entities (id),
    dst BIGINT NOT NULL REFERENCES kg.entities (id),
    relation TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.8,
    note TEXT NOT NULL DEFAULT '',
    epoch TEXT,
    created_by TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT, updated_at TIMESTAMPTZ,
    removed_by TEXT, removed_at TIMESTAMPTZ,
    UNIQUE (src, dst, relation)
);
CREATE INDEX IF NOT EXISTS kg_relations_src ON kg.relations (src);
CREATE INDEX IF NOT EXISTS kg_relations_dst ON kg.relations (dst);
ALTER TABLE kg.entities ADD COLUMN IF NOT EXISTS epoch TEXT;
ALTER TABLE kg.relations ADD COLUMN IF NOT EXISTS epoch TEXT;
CREATE TABLE IF NOT EXISTS kg.meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kg.entity_types (
    normal_name TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    emoji TEXT NOT NULL,
    created_by TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

NO_DSN = (
    "KG_DSN is not set — the graph lives in the project's own database, the "
    "one the project guide names (the convention is <project>_kg on the local "
    "Postgres). Set KG_DSN and retry."
)


def psql(sql: str) -> str:
    if not DSN:
        raise SystemExit(NO_DSN)
    r = subprocess.run(
        [PSQL, DSN, "-v", "ON_ERROR_STOP=1", "-tA", "-q", "-c", sql],
        capture_output=True, text=True, timeout=60,
    )
    if r.returncode != 0:
        err = r.stderr.strip()[:600]
        if "kg." in err and "does not exist" in err:
            err += " — the graph is not initialized; run `init` first"
        raise SystemExit(f"psql: {err}")
    return r.stdout.strip()


def lit(v) -> str:
    """SQL literal for text; empty becomes NULL (for nullable columns)."""
    if v is None or v == "":
        return "NULL"
    return "'" + str(v).replace("'", "''") + "'"


def lit_str(v) -> str:
    """SQL literal for a NOT NULL text column: empty stays an empty string."""
    return "'" + ("" if v is None else str(v)).replace("'", "''") + "'"


def lit_int(v, name: str = "id") -> str:
    try:
        return str(int(v))
    except (TypeError, ValueError):
        raise SystemExit(f"{name} must be an integer: {v!r}") from None


def lit_float(v) -> str:
    try:
        f = float(v)
        if not 0.0 <= f <= 1.0:
            raise ValueError
        return repr(f)
    except (TypeError, ValueError):
        raise SystemExit(f"confidence must be a number between 0 and 1: {v!r}") from None


def normal_name(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


# The library of entity types. Every type the graph uses carries an emoji: an
# entity's `type` is stored as `emoji name`, and the library (`kg.entity_types`)
# is what makes them one type — a write whose type the library knows is stored
# in the library's form, whatever casing or emoji the write brought; a type the
# library has never seen is registered now, its emoji committed, so later
# writes reuse it. The map is what the common constructs carry; a type the map
# does not know draws one from the palette — the same one every time for the
# same name — when the write brings no emoji of its own.
EMOJI = {
    "artifact": "🏺", "army": "⚔️", "character": "🎭", "civilization": "🏛️",
    "client": "🤝", "creature": "🐉", "event": "📜", "figure": "👤",
    "god": "⚡", "group": "👥", "person": "👤", "place": "📍",
    "species": "🧬", "subject": "🏷️", "supplier": "🚚",
}
PALETTE = ("🔶", "🔷", "🔸", "🔹", "🟠", "🟡", "🟢", "🔵", "🟣", "🟤", "⚪", "⚫")

# A type as it comes in may carry its emoji already ("🏛️ civilization");
# the library is keyed on the name without it. The ranges cover the emoji a
# type is written with, their variation selectors, and ZWJ sequences.
_LEADING_EMOJI = re.compile(
    "^[\U0001F000-\U0001FAFF\u2190-\u2BFF\uFE0F\u200D\u20E3]+"
    "[ \t]*", re.UNICODE)


def bare_type(raw: str) -> str:
    """The type as written, minus a leading emoji and stray whitespace."""
    return re.sub(r"\s+", " ", _LEADING_EMOJI.sub("", raw)).strip()


def leading_emoji(raw: str) -> str:
    """The emoji a type carries, if it carries one."""
    hit = _LEADING_EMOJI.match(raw)
    return hit.group(0).strip() if hit else ""


def pick_emoji(name: str) -> str:
    """The palette emoji a name always draws: the fallback when a write brings
    no emoji for a type the library has never seen."""
    digest = hashlib.sha256(normal_name(name).encode()).hexdigest()
    return PALETTE[int(digest, 16) % len(PALETTE)]


def lookup_type(raw: str) -> str:
    """The library's stored form of a type — `emoji name` — when the graph
    knows it (any casing, its emoji aside), else ""."""
    bare = bare_type(raw)
    if not bare:
        return ""
    return psql("SELECT emoji || ' ' || name FROM kg.entity_types"
                f" WHERE normal_name = {lit(normal_name(bare))}")


def commit_type(raw: str) -> str:
    """The type as it is stored. A type the library knows is reused in the
    library's form; a type it has never seen is registered now — the emoji the
    write brings, the map's for a common construct, or one the name always
    draws — and the library commits it, so later writes reuse it."""
    bare = bare_type(raw)
    if not bare:
        raise SystemExit("entity: --type is required (the library of types is"
                         " `types`, and every type carries an emoji)")
    known = lookup_type(raw)
    if known:
        return known
    emoji = leading_emoji(raw) or EMOJI.get(normal_name(bare)) or pick_emoji(bare)
    psql(f"INSERT INTO kg.entity_types (normal_name, name, emoji, created_by)"
         f" VALUES ({lit(normal_name(bare))}, {lit(bare)}, {lit(emoji)},"
         f" {lit(CREATED_BY)}) ON CONFLICT (normal_name) DO NOTHING")
    # Another write may have registered it a moment ago: the library's form
    # wins, never this write's own guess.
    return lookup_type(bare) or f"{emoji} {bare}"


def default_epoch() -> str:
    """The graph's default epoch, when it has one: what a write lands in
    without `--epoch`. A graph init'd before the meta table has none, and a
    graph whose default was never set has none either."""
    try:
        return psql("SELECT value FROM kg.meta WHERE key = 'default_epoch'")
    except SystemExit:
        return ""


def cmd_init(a: argparse.Namespace) -> None:
    psql(SCHEMA_SQL)
    default = getattr(a, "default_epoch", "") or ""
    if default:
        psql(f"INSERT INTO kg.meta (key, value) VALUES ('default_epoch', {lit_str(default)})"
             " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    print("schema kg ready" + (f" (default epoch: {default})" if default else ""))


def cmd_ids(a: argparse.Namespace) -> None:
    # The type filter goes through the library like every type does — but a
    # read must not write: an unregistered type filters as written, matching
    # nothing, rather than registering itself.
    type_f = f" AND e.type = {lit(lookup_type(a.type) or a.type)}" if a.type else ""
    if a.exact:
        # Exact on the normalised name: a partial match can hit another
        # entity's alias (an email's domain inside a longer address).
        norm = lit(normal_name(a.name))
        match = (f"e.normal_name = {norm}\n"
                 f"       OR EXISTS (SELECT 1 FROM kg.aliases x WHERE x.entity_id = e.id"
                 f" AND x.removed_at IS NULL AND x.normal_alias = {norm})")
    else:
        like = f"'%' || {lit(a.name)} || '%'"
        match = (f"e.normal_name ILIKE {like}\n"
                 f"       OR EXISTS (SELECT 1 FROM kg.aliases x WHERE x.entity_id = e.id"
                 f" AND x.removed_at IS NULL AND x.normal_alias ILIKE {like})")
    out = psql(f"""
        SELECT e.id || '|' || e.type || '|' || e.name || '|' ||
               coalesce((SELECT string_agg(x.alias, ', ' ORDER BY x.id)
                           FROM kg.aliases x
                          WHERE x.entity_id = e.id AND x.removed_at IS NULL), '') || '|' ||
               coalesce(e.epoch, '')
        FROM kg.entities e
        WHERE e.removed_at IS NULL AND ({match}){type_f}
        ORDER BY e.id LIMIT 30
    """)
    print(out or "(no entity found)")


def cmd_find(a: argparse.Namespace) -> None:
    lim = lit_int(a.limit, "limit")
    like = f"'%' || {lit(a.text)} || '%'"
    out = psql(f"""
        SELECT 'entity ' || id || ' [' || type || ']: ' || name ||
               CASE WHEN description <> '' THEN ' — ' || left(description, 120) ELSE '' END
        FROM kg.entities
        WHERE removed_at IS NULL
          AND (name ILIKE {like} OR description ILIKE {like}
               OR EXISTS (SELECT 1 FROM kg.aliases x WHERE x.entity_id = kg.entities.id
                          AND x.removed_at IS NULL AND x.alias ILIKE {like}))
        ORDER BY id LIMIT {lim}
    """)
    out2 = psql(f"""
        SELECT 'relation ' || r.id || ': ' || s.name || ' -' || r.relation || '-> ' || d.name ||
               CASE WHEN r.note <> '' THEN ' (' || left(r.note, 80) || ')' ELSE '' END
        FROM kg.relations r
        JOIN kg.entities s ON s.id = r.src
        JOIN kg.entities d ON d.id = r.dst
        WHERE r.removed_at IS NULL AND s.removed_at IS NULL AND d.removed_at IS NULL
          AND (r.relation ILIKE {like} OR r.note ILIKE {like})
        ORDER BY r.id LIMIT {lim}
    """)
    print("\n".join(x for x in [out, out2] if x) or "(nothing found)")


def cmd_entity(a: argparse.Namespace) -> None:
    if a.remove:
        out = psql(
            f"UPDATE kg.entities SET removed_by = {lit(CREATED_BY)}, removed_at = now()"
            f" WHERE id = {lit_int(a.remove, 'id')} AND removed_at IS NULL RETURNING id"
        )
        print(out or "(no live entity with that id)")
        return
    if a.id:
        sets = []
        if a.type:
            sets.append(f"type = {lit(commit_type(a.type))}")
        if a.name:
            sets.append(f"name = {lit(a.name)}, normal_name = {lit(normal_name(a.name))}")
        if a.desc:
            sets.append(f"description = {lit(a.desc)}")
        if a.epoch:
            sets.append(f"epoch = {lit(a.epoch)}")
        if not sets:
            raise SystemExit("entity --id: nothing to change (--type, --name, --desc or --epoch)")
        sets.append(f"updated_by = {lit(CREATED_BY)}")
        sets.append("updated_at = now()")
        print(psql(f"UPDATE kg.entities SET {', '.join(sets)}"
                   f" WHERE id = {lit_int(a.id, 'id')} RETURNING id"))
        return
    if not a.type or not a.name:
        raise SystemExit("entity: --type and --name are required"
                         " (or --id to modify, --remove to hide)")
    # The type goes through the library: the form it is stored in, its emoji
    # committed the first time the graph sees it. Adding what is already
    # there — even hidden — updates it and brings it back; its first maker
    # stays on the row. An add without `--epoch` lands in the graph's default
    # epoch, when it has one; a row that already has an epoch keeps it — the
    # default only fills what is unassigned.
    type_stored = commit_type(a.type)
    epoch_default = a.epoch or default_epoch()
    print(psql(f"""
        INSERT INTO kg.entities (type, name, normal_name, description, epoch, created_by)
        VALUES ({lit(type_stored)}, {lit(a.name)}, {lit(normal_name(a.name))},
                {lit_str(a.desc)}, {lit(epoch_default)}, {lit(CREATED_BY)})
        ON CONFLICT (type, normal_name) DO UPDATE SET
            description = CASE WHEN EXCLUDED.description <> ''
                               THEN EXCLUDED.description ELSE kg.entities.description END,
            epoch = COALESCE({lit(a.epoch)}, kg.entities.epoch, {lit(epoch_default)}),
            removed_by = NULL, removed_at = NULL,
            updated_by = {lit(CREATED_BY)}, updated_at = now()
        RETURNING id
    """))


def cmd_alias(a: argparse.Namespace) -> None:
    if not a.entity or not a.alias:
        raise SystemExit("alias: --entity and --alias are required")
    if a.remove:
        out = psql(
            f"UPDATE kg.aliases SET removed_by = {lit(CREATED_BY)}, removed_at = now()"
            f" WHERE entity_id = {lit_int(a.entity, 'entity')}"
            f" AND normal_alias = {lit(normal_name(a.alias))} AND removed_at IS NULL"
            f" RETURNING id"
        )
        print(out or "(no live alias there)")
        return
    out = psql(f"""
        INSERT INTO kg.aliases (entity_id, alias, normal_alias, created_by)
        VALUES ({lit_int(a.entity, 'entity')}, {lit(a.alias)},
                {lit(normal_name(a.alias))}, {lit(CREATED_BY)})
        ON CONFLICT (entity_id, normal_alias) DO UPDATE SET
            removed_by = NULL, removed_at = NULL,
            updated_by = {lit(CREATED_BY)}, updated_at = now()
        WHERE kg.aliases.removed_at IS NOT NULL
        RETURNING entity_id
    """)
    print(out or a.entity)


def cmd_relation(a: argparse.Namespace) -> None:
    if a.remove:
        out = psql(
            f"UPDATE kg.relations SET removed_by = {lit(CREATED_BY)}, removed_at = now()"
            f" WHERE id = {lit_int(a.remove, 'id')} AND removed_at IS NULL RETURNING id"
        )
        print(out or "(no live relation with that id)")
        return
    if a.id:
        sets = []
        if a.note:
            sets.append(f"note = {lit(a.note)}")
        if a.confidence is not None:
            sets.append(f"confidence = {lit_float(a.confidence)}")
        if a.epoch:
            sets.append(f"epoch = {lit(a.epoch)}")
        if not sets:
            raise SystemExit("relation --id: nothing to change (--note, --confidence or --epoch)")
        sets.append(f"updated_by = {lit(CREATED_BY)}")
        sets.append("updated_at = now()")
        print(psql(f"UPDATE kg.relations SET {', '.join(sets)}"
                   f" WHERE id = {lit_int(a.id, 'id')} RETURNING id"))
        return
    if not a.src or not a.dst or not a.relation:
        raise SystemExit("relation: --src, --dst and --relation are required"
                         " (or --id to modify, --remove to hide)")
    conf = a.confidence if a.confidence is not None else 0.8
    # Adding an edge that is already there merges into it: the stronger
    # confidence wins, a new note replaces the old, and the row comes back
    # if it was hidden. Its first maker stays on the row. An edge without
    # `--epoch` lands in the graph's default epoch, when it has one; an edge
    # that already has one keeps it.
    epoch_default = a.epoch or default_epoch()
    print(psql(f"""
        INSERT INTO kg.relations (src, dst, relation, confidence, note, epoch, created_by)
        VALUES ({lit_int(a.src, 'src')}, {lit_int(a.dst, 'dst')}, {lit(a.relation)},
                {lit_float(conf)}, {lit_str(a.note)}, {lit(epoch_default)}, {lit(CREATED_BY)})
        ON CONFLICT (src, dst, relation) DO UPDATE SET
            confidence = GREATEST(kg.relations.confidence, EXCLUDED.confidence),
            note = CASE WHEN EXCLUDED.note <> ''
                        THEN EXCLUDED.note ELSE kg.relations.note END,
            epoch = COALESCE({lit(a.epoch)}, kg.relations.epoch, {lit(epoch_default)}),
            removed_by = NULL, removed_at = NULL,
            updated_by = {lit(CREATED_BY)}, updated_at = now()
        RETURNING id
    """))


def cmd_neighbors(a: argparse.Namespace) -> None:
    nid = lit_int(a.id, "id")
    out = psql(f"""
        WITH RECURSIVE reach AS (
            SELECT {nid}::bigint AS id, 0 AS depth
            UNION
            SELECT CASE WHEN r.src = x.id THEN r.dst ELSE r.src END, x.depth + 1
            FROM reach x
            JOIN kg.relations r ON (r.src = x.id OR r.dst = x.id) AND r.removed_at IS NULL
            WHERE x.depth < {lit_int(a.depth, "depth")}
        )
        SELECT DISTINCT e.id, e.type, e.name
        FROM reach x JOIN kg.entities e ON e.id = x.id
        WHERE x.id <> {nid} AND e.removed_at IS NULL
        ORDER BY e.id
    """)
    print(out or "(no neighbours)")


def cmd_dump(a: argparse.Namespace) -> None:
    lim = lit_int(a.limit, "limit")
    ents = psql(f"""
        SELECT id || '|' || type || '|' || name ||
               CASE WHEN description <> '' THEN '|' || left(description, 80) ELSE '' END ||
               CASE WHEN epoch IS NOT NULL AND epoch <> '' THEN '|' || epoch ELSE '' END
        FROM kg.entities WHERE removed_at IS NULL ORDER BY id LIMIT {lim}
    """)
    rels = psql(f"""
        SELECT r.id || '|' || s.name || ' -' || r.relation || '-> ' || d.name ||
               '|' || r.confidence ||
               CASE WHEN r.note <> '' THEN '|' || left(r.note, 80) ELSE '' END ||
               CASE WHEN r.epoch IS NOT NULL AND r.epoch <> '' THEN '|' || r.epoch ELSE '' END
        FROM kg.relations r
        JOIN kg.entities s ON s.id = r.src
        JOIN kg.entities d ON d.id = r.dst
        WHERE r.removed_at IS NULL AND s.removed_at IS NULL AND d.removed_at IS NULL
        ORDER BY r.id LIMIT {lim}
    """)
    print("entities:")
    print(ents or "(none)")
    print("relations:")
    print(rels or "(none)")


def cmd_types(_a: argparse.Namespace) -> None:
    """The library of entity types: what the graph calls its constructs, the
    emoji each carries, and how many live entities use it. Read it before
    creating: a type that is there is reused, in the library's form."""
    out = psql("""
        SELECT t.emoji || ' ' || t.name || ' — ' || count(e.id) || ' ' ||
               CASE WHEN count(e.id) = 1 THEN 'entity' ELSE 'entities' END
        FROM kg.entity_types t
        LEFT JOIN kg.entities e
               ON e.type = t.emoji || ' ' || t.name AND e.removed_at IS NULL
        GROUP BY t.name, t.emoji
        ORDER BY count(e.id) DESC, t.name
    """)
    stray = psql("""
        SELECT e.type || ' — ' || count(*) || ' (not in the library)'
        FROM kg.entities e
        WHERE e.removed_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM kg.entity_types t
                          WHERE t.emoji || ' ' || t.name = e.type)
        GROUP BY e.type
    """)
    print("\n".join(x for x in [out, stray] if x)
          or "(the library is empty — it fills as entities are created)")


def cmd_stats(_a: argparse.Namespace) -> None:
    print(psql(
        """
        SELECT 'entities: ' || (SELECT count(*) FROM kg.entities WHERE removed_at IS NULL) || E'\n' ||
               'aliases: ' || (SELECT count(*) FROM kg.aliases WHERE removed_at IS NULL) || E'\n' ||
               'relations: ' || (SELECT count(*) FROM kg.relations WHERE removed_at IS NULL) || E'\n' ||
               'hidden: ' || (SELECT count(*) FROM kg.entities WHERE removed_at IS NOT NULL) ||
               ' entities, ' ||
               (SELECT count(*) FROM kg.aliases WHERE removed_at IS NOT NULL) || ' aliases, ' ||
               (SELECT count(*) FROM kg.relations WHERE removed_at IS NOT NULL) || ' relations'
        """
    ))


def main() -> None:
    ap = argparse.ArgumentParser(description="The project's knowledge graph (PostgreSQL, schema kg)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create the schema if it is missing")
    p.add_argument("--default-epoch", default="",
                   help="the epoch a write lands in when --epoch does not name one")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("types", help="the library of entity types, their emoji and counts")
    p.set_defaults(fn=cmd_types)

    p = sub.add_parser("ids", help="find entity ids by name or alias")
    p.add_argument("name")
    p.add_argument("--type", default="")
    p.add_argument("--exact", action="store_true",
                   help="exact match on the normalised name — recommended when deduplicating")
    p.set_defaults(fn=cmd_ids)

    p = sub.add_parser("find", help="search entities and relations")
    p.add_argument("text")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(fn=cmd_find)

    p = sub.add_parser("entity", help="add, modify or hide an entity")
    p.add_argument("--type", default="")
    p.add_argument("--name", default="")
    p.add_argument("--desc", default="")
    p.add_argument("--epoch", default="",
                   help="the epoch this entity belongs to (e.g. \"Ancient\")")
    p.add_argument("--id", default="")
    p.add_argument("--remove", default="", metavar="ID", help="hide the entity with this id")
    p.set_defaults(fn=cmd_entity)

    p = sub.add_parser("alias", help="add or hide an alias of an entity")
    p.add_argument("--entity", default="")
    p.add_argument("--alias", default="")
    p.add_argument("--remove", action="store_true")
    p.set_defaults(fn=cmd_alias)

    p = sub.add_parser("relation", help="add, modify or hide a relation")
    p.add_argument("--src", default="")
    p.add_argument("--dst", default="")
    p.add_argument("--relation", default="")
    p.add_argument("--confidence", type=float, default=None)
    p.add_argument("--note", default="")
    p.add_argument("--epoch", default="",
                   help="the epoch this relation belongs to (e.g. \"Ancient\")")
    p.add_argument("--id", default="")
    p.add_argument("--remove", default="", metavar="ID", help="hide the relation with this id")
    p.set_defaults(fn=cmd_relation)

    p = sub.add_parser("neighbors", help="an entity's neighbours, both ways")
    p.add_argument("id")
    p.add_argument("--depth", type=int, default=2)
    p.set_defaults(fn=cmd_neighbors)

    p = sub.add_parser("dump", help="the graph as it stands")
    p.add_argument("--limit", type=int, default=200)
    p.set_defaults(fn=cmd_dump)

    p = sub.add_parser("stats", help="counts")
    p.set_defaults(fn=cmd_stats)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()

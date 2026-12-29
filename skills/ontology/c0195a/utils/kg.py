#!/usr/bin/env python3
"""Graf de cunoștințe MailRAG — PostgreSQL local (baza `mail_kg`, schema `kg`).

Scrierile cer dovadă: fiecare fact/relație/eveniment poartă `evidence`
(message_id + fragment din mail + data). Fără dovadă, nu se scrie.
Declarațiile (statement, title, relation) se scriu în română.
Fiecare rând poartă și `created_by` — cine a adăugat-l: `dex` pentru
rulările autonome ale lui dex, altfel username-ul celui logat local sau
email-ul expeditorului remote, citit din `DEX_CREATED_BY` (setat de dex
la fiecare task; `KGCreatedBy` are prioritate când e setat explicit).

Comenzi:
  entity    --type client --name "Firma X" [--desc "..."] [--first-seen 2024-01-01] [--last-seen ...]
  alias     --entity ID --alias "X SRL"
  ids       "nume" [--type client] [--exact]     # caută entități după nume/alias (deduplicare!; --exact = potrivire exactă)
  relation  --src ID --dst ID --relation "furnizează" [--confidence 0.8] --evidence JSON
  fact      --subject ID --statement "..." [--predicate preț] [--object-text "..."]
            [--object-entity ID] [--valid-from 2024-01-01] [--valid-to ...] [--confidence 0.7] --evidence JSON
  timeline  --entity ID --date 2024-05-01 --title "..." [--detail "..."] --evidence JSON
  neighbors ID [--depth 2]                       # vecinii din graf, în ambele sensuri
  timeline-of ID [--from DATE] [--to DATE]       # cronologia unei entități
  find      "text" [--limit 10]                  # căutare în facts + entități
  stats                                        # câte câte sunt în graf

`--evidence` ia JSON (obiect sau listă) sau @fisier.json; formatul pe element:
  {"message_id": 123, "chunk_id": 456, "excerpt": "...", "date": "2024-05-01"}

Rulare: doar cu psql din Postgres.app (fără pachete Python). DSN opțional:
  KG_DSN="host=127.0.0.1 port=5432 dbname=mail_kg user=adrianparadovschi"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

PSQL = "/Applications/Postgres.app/Contents/Versions/latest/bin/psql"
DSN = os.environ.get(
    "KG_DSN", "host=127.0.0.1 port=5432 dbname=mail_kg user=adrianparadovschi"
)
# Cine semnează scrierile: task-ul sub care rulează scriptul (`DEX_CREATED_BY`,
# setat de runner — `dex` pentru rulările lui dex, altfel username-ul sau
# email-ul celui care a pornit task-ul), o suprascriere explicită `KGCreatedBy`,
# altfel user-ul OS care rulează manual.
CREATED_BY = (
    os.environ.get("KGCreatedBy")
    or os.environ.get("DEX_CREATED_BY")
    or os.environ.get("USER")
    or "kg.py"
)

ENTITY_TYPES = (
    "persona", "client", "provider", "company", "person",
    "topic", "place", "product", "event", "other",
)


def psql(sql: str) -> str:
    r = subprocess.run(
        [PSQL, DSN, "-v", "ON_ERROR_STOP=1", "-tA", "-q", "-c", sql],
        capture_output=True, text=True, timeout=60,
    )
    if r.returncode != 0:
        raise SystemExit(f"psql: {r.stderr.strip()[:600]}")
    return r.stdout.strip()


def lit(v) -> str:
    """Literal SQL pentru text; golul devine NULL (pentru coloane nullable)."""
    if v is None or v == "":
        return "NULL"
    return "'" + str(v).replace("'", "''") + "'"


def lit_str(v) -> str:
    """Literal SQL pentru text NOT NULL: golul rămâne șir gol, nu NULL."""
    return "'" + ("" if v is None else str(v)).replace("'", "''") + "'"


def lit_opt_date(v, cast: str) -> str:
    if v is None or v == "":
        return f"NULL::{cast}"
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(v)):
        raise SystemExit(f"data invalidă: {v} (format AAAA-LL-ZI)")
    return f"'{v}'::{cast}"


def lit_int(v, name: str = "id") -> str:
    try:
        return str(int(v))
    except (TypeError, ValueError):
        raise SystemExit(f"{name} trebuie să fie un întreg: {v!r}") from None


def lit_float(v) -> str:
    try:
        f = float(v)
        if not 0.0 <= f <= 1.0:
            raise ValueError
        return repr(f)
    except (TypeError, ValueError):
        raise SystemExit(f"confidence trebuie să fie un număr între 0 și 1: {v!r}") from None


def normal_name(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def load_evidence(raw: str | None) -> str:
    """JSON -> listă neonită, obligatorie pentru scrieri."""
    if not raw:
        raise SystemExit("evidence este obligatorie: JSON sau @fisier.json (message_id + excerpt)")
    text = raw
    if raw.startswith("@"):
        with open(raw[1:], encoding="utf-8") as fh:
            text = fh.read()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"evidence: JSON invalid: {exc}") from exc
    items = data if isinstance(data, list) else [data]
    items = [it for it in items if isinstance(it, dict)]
    if not items:
        raise SystemExit("evidence: lista e goală — fără dovadă nu se scrie")
    for it in items:
        if not (it.get("message_id") or it.get("excerpt")):
            raise SystemExit("evidence: fiecare element are nevoie de message_id sau excerpt")
    return "'" + json.dumps(items, ensure_ascii=False).replace("'", "''") + "'::jsonb"


def cmd_entity(a: argparse.Namespace) -> None:
    if a.type not in ENTITY_TYPES:
        raise SystemExit(f"--type trebuie să fie una din: {', '.join(ENTITY_TYPES)}")
    # `created_by` doar la creare: pe o entitate existentă rămâne al celui
    # care a adăugat-o, nu al celui care i-a actualizat descrierea.
    sql = f"""
    INSERT INTO kg.entities (type, name, normal_name, description, first_seen, last_seen, created_by)
    VALUES ({lit(a.type)}, {lit(a.name)}, {lit(normal_name(a.name))}, {lit_str(a.desc)},
            {lit_opt_date(a.first_seen, 'timestamptz')}, {lit_opt_date(a.last_seen, 'timestamptz')},
            {lit(CREATED_BY)})
    ON CONFLICT (type, normal_name) DO UPDATE SET
        last_seen = COALESCE(EXCLUDED.last_seen, kg.entities.last_seen),
        description = CASE WHEN EXCLUDED.description <> ''
                           THEN EXCLUDED.description ELSE kg.entities.description END,
        updated_at = now()
    RETURNING id
    """
    print(psql(sql))


def cmd_alias(a: argparse.Namespace) -> None:
    out = psql(
        f"""
        INSERT INTO kg.aliases (entity_id, alias, normal_alias, created_by)
        VALUES ({lit_int(a.entity, 'entity')}, {lit(a.alias)}, {lit(normal_name(a.alias))},
                {lit(CREATED_BY)})
        ON CONFLICT DO NOTHING
        RETURNING entity_id
        """
    )
    print(out or a.entity)


def cmd_ids(a: argparse.Namespace) -> None:
    """Caută entități după nume/alias; `--exact` = potrivire exactă pe numele normalizat
    (recomandat la deduplicare: ILIKE parțial poate potrivea un nume scurt pe aliasul
    alte entități, ex. „idgrup" în „adrian@idgrup.ro"). Default = comportamentul vechi."""
    type_f = f" AND e.type = {lit(a.type)}" if a.type else ""
    if a.exact:
        norm = lit(normal_name(a.name))
        match = (f"e.normal_name = {norm}\n"
                 f"       OR a.normal_alias = {norm}")
    else:
        match = (f"e.normal_name ILIKE '%' || {lit(a.name)} || '%'\n"
                 f"       OR a.normal_alias ILIKE '%' || {lit(a.name)} || '%'")
    sql = f"""
    SELECT DISTINCT e.id, e.type, e.name
    FROM kg.entities e
    LEFT JOIN kg.aliases a ON a.entity_id = e.id
    WHERE {match}
    {type_f}
    ORDER BY e.id LIMIT 30
    """
    print(psql(sql) or "(nicio entitate găsită)")


def cmd_relation(a: argparse.Namespace) -> None:
    ev = load_evidence(a.evidence)
    out = psql(
        f"""
        INSERT INTO kg.relations (src, dst, relation, confidence, evidence, created_by)
        VALUES ({lit_int(a.src, 'src')}, {lit_int(a.dst, 'dst')}, {lit(a.relation)},
                {lit_float(a.confidence)}, {ev}, {lit(CREATED_BY)})
        ON CONFLICT (src, dst, relation) DO UPDATE SET
            confidence = GREATEST(kg.relations.confidence, EXCLUDED.confidence),
            evidence = (SELECT jsonb_agg(DISTINCT elem)
                        FROM jsonb_array_elements(kg.relations.evidence || EXCLUDED.evidence) elem)
        RETURNING id
        """
    )
    print(out)


def cmd_fact(a: argparse.Namespace) -> None:
    if not a.statement:
        raise SystemExit("fact: --statement este obligatoriu (propoziția completă, în română)")
    ev = load_evidence(a.evidence)
    subject = lit_int(a.subject, "subject") if a.subject else "NULL"
    objent = lit_int(a.object_entity, "object-entity") if a.object_entity else "NULL"
    out = psql(
        f"""
        INSERT INTO kg.facts (subject, predicate, object_text, object_entity, statement,
                              valid_from, valid_to, confidence, evidence, created_by)
        VALUES ({subject}, {lit_str(a.predicate)}, {lit(a.object_text)}, {objent}, {lit(a.statement)},
                {lit_opt_date(a.valid_from, 'date')}, {lit_opt_date(a.valid_to, 'date')},
                {lit_float(a.confidence)}, {ev}, {lit(CREATED_BY)})
        RETURNING id
        """
    )
    print(out)


def cmd_timeline(a: argparse.Namespace) -> None:
    if not a.date or not re.match(r"^\d{4}-\d{2}-\d{2}$", a.date):
        raise SystemExit("timeline: --date au format AAAA-LL-ZI (ex. 2024-05-01)")
    ev = load_evidence(a.evidence)
    out = psql(
        f"""
        INSERT INTO kg.timeline_events (entity, event_date, title, detail, evidence, created_by)
        VALUES ({lit_int(a.entity, 'entity')}, '{a.date}'::date, {lit(a.title)},
                {lit_str(a.detail)}, {ev}, {lit(CREATED_BY)})
        RETURNING id
        """
    )
    print(out)


def cmd_neighbors(a: argparse.Namespace) -> None:
    out = psql(
        f"""
        WITH RECURSIVE reach AS (
            SELECT {lit_int(a.id, 'id')}::bigint AS id, 0 AS depth
            UNION
            SELECT CASE WHEN r.src = x.id THEN r.dst ELSE r.src END, x.depth + 1
            FROM reach x
            JOIN kg.relations r ON r.src = x.id OR r.dst = x.id
            WHERE x.depth < {lit_int(a.depth, 'depth')}
        )
        SELECT DISTINCT e.id, e.type, e.name
        FROM reach x JOIN kg.entities e ON e.id = x.id
        WHERE x.id <> {lit_int(a.id, 'id')}
        ORDER BY e.id
        """
    )
    print(out or "(niciun vecin)")


def cmd_timeline_of(a: argparse.Namespace) -> None:
    extra = ""
    if a.frm:
        extra += f" AND event_date >= {lit_opt_date(a.frm, 'date')}"
    if a.to:
        extra += f" AND event_date <= {lit_opt_date(a.to, 'date')}"
    out = psql(
        f"""
        SELECT to_char(event_date, 'YYYY-MM-DD'), title, left(detail, 120)
        FROM kg.timeline_events
        WHERE entity = {lit_int(a.id, 'id')}{extra}
        ORDER BY event_date
        """
    )
    print(out or "(cronologie goală)")


def cmd_find(a: argparse.Namespace) -> None:
    lim = lit_int(a.limit, "limit")
    out = psql(
        f"""
        SELECT 'fact ' || id || ': ' || left(statement, 160)
        FROM kg.facts
        WHERE to_tsvector('romanian', statement) @@ plainto_tsquery('romanian', {lit(a.text)})
           OR statement ILIKE '%' || {lit(a.text)} || '%'
        ORDER BY id DESC LIMIT {lim}
        """
    )
    out2 = psql(
        f"""
        SELECT 'entitate ' || id || ' [' || type || ']: ' || name
        FROM kg.entities
        WHERE name ILIKE '%' || {lit(a.text)} || '%'
           OR to_tsvector('romanian', name || ' ' || description)
              @@ plainto_tsquery('romanian', {lit(a.text)})
        ORDER BY id LIMIT {lim}
        """
    )
    print("\n".join(x for x in [out, out2] if x) or "(nimic găsit)")


def cmd_stats(_a: argparse.Namespace) -> None:
    print(psql(
        """
        SELECT 'entities: ' || (SELECT count(*) FROM kg.entities) || E'\n' ||
               'relations: ' || (SELECT count(*) FROM kg.relations) || E'\n' ||
               'facts: ' || (SELECT count(*) FROM kg.facts) || E'\n' ||
               'timeline_events: ' || (SELECT count(*) FROM kg.timeline_events) || E'\n' ||
               'aliases: ' || (SELECT count(*) FROM kg.aliases)
        """
    ))


def main() -> None:
    ap = argparse.ArgumentParser(description="Graf de cunoștințe MailRAG (PostgreSQL local)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("entity", help="entitate (client, provider, persona, topic, ...)")
    p.add_argument("--type", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--desc", default="")
    p.add_argument("--first-seen", dest="first_seen", default="")
    p.add_argument("--last-seen", dest="last_seen", default="")
    p.set_defaults(fn=cmd_entity)

    p = sub.add_parser("alias", help="alias pentru o entitate")
    p.add_argument("--entity", required=True)
    p.add_argument("--alias", required=True)
    p.set_defaults(fn=cmd_alias)

    p = sub.add_parser("ids", help="caută ID-uri de entități după nume")
    p.add_argument("name")
    p.add_argument("--type", default="")
    p.add_argument("--exact", action="store_true",
                   help="potrivire exactă pe nume/alias normalizat (nu parțială) — "
                        "recomandat la deduplicare cu multe entități")
    p.set_defaults(fn=cmd_ids)

    p = sub.add_parser("relation", help="relație între două entități (cu dovadă)")
    p.add_argument("--src", required=True)
    p.add_argument("--dst", required=True)
    p.add_argument("--relation", required=True)
    p.add_argument("--confidence", type=float, default=0.8)
    p.add_argument("--evidence", default="")
    p.set_defaults(fn=cmd_relation)

    p = sub.add_parser("fact", help="fact cu valoare temporală (cu dovadă)")
    p.add_argument("--subject", default="")
    p.add_argument("--predicate", default="")
    p.add_argument("--object-text", dest="object_text", default="")
    p.add_argument("--object-entity", dest="object_entity", default="")
    p.add_argument("--statement", default="")
    p.add_argument("--valid-from", dest="valid_from", default="")
    p.add_argument("--valid-to", dest="valid_to", default="")
    p.add_argument("--confidence", type=float, default=0.7)
    p.add_argument("--evidence", default="")
    p.set_defaults(fn=cmd_fact)

    p = sub.add_parser("timeline", help="eveniment pe cronologia unei entități (cu dovadă)")
    p.add_argument("--entity", required=True)
    p.add_argument("--date", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--detail", default="")
    p.add_argument("--evidence", default="")
    p.set_defaults(fn=cmd_timeline)

    p = sub.add_parser("neighbors", help="vecinii unei entități")
    p.add_argument("id")
    p.add_argument("--depth", type=int, default=2)
    p.set_defaults(fn=cmd_neighbors)

    p = sub.add_parser("timeline-of", help="cronologia unei entități")
    p.add_argument("id")
    p.add_argument("--from", dest="frm", default="")
    p.add_argument("--to", dest="to", default="")
    p.set_defaults(fn=cmd_timeline_of)

    p = sub.add_parser("find", help="căutare în facts + entități")
    p.add_argument("text")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(fn=cmd_find)

    p = sub.add_parser("stats", help="contoruri")
    p.set_defaults(fn=cmd_stats)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
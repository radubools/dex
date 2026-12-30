"""The project's knowledge graph, read from outside a task.

The ontology skill writes a project's constructs — entities and relations —
to the project's own PostgreSQL database (schema `kg`, built by the skill's
`kg.py init`). This module reads that graph for the two readers that are not
a task: the web UI's Knowledge Graph view (`/api/kg`) and the remote bridge,
which mirrors it to the dex-remote page. A task reads and writes the graph
through the skill's own `kg.py`; these readers only ever SELECT.

Where a project's graph lives: the `kg:<project>` setting when it is set —
a DSN — and otherwise by convention: the same Postgres server as dex's own
database, a database named `<project>_kg`.

The shapes handed back are the task graph's own (nodes with `kind`, `title`,
`createdAt`, `createdBy`; edges with `from`, `to`, `kind`), so the one board
the task graph draws on a page draws the knowledge graph with it.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg

log = logging.getLogger("dex.kg")

#: How long a reader waits for the graph database before giving up on it.
READ_TIMEOUT_S = 10.0


def derived_dsn(database_url: str, project: str) -> str:
    """The convention's DSN: dex's own server, a database named `<project>_kg`."""
    parts = urlsplit(database_url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{project}_kg", "", ""))


async def dsn_for(settings: Any, config: Any, project: str) -> str:
    """Where this project's graph lives: the `kg:<project>` setting when the
    operator set one, else the convention above."""
    given = await settings.get(f"kg:{project}") if settings is not None else None
    return str(given) if given else derived_dsn(config.database_url, project)


async def graph(dsn: str, *, timeout: float = READ_TIMEOUT_S) -> dict[str, Any] | None:
    """The project's graph as {nodes, edges}, or `None` when it has none yet
    — no database, or no `kg` schema in it. Rows the skill hid (removed) are
    not here: a read never shows them, and an edge to a hidden entity is no
    edge the graph admits."""
    try:
        conn = await asyncpg.connect(dsn, timeout=timeout)
    except (OSError, asyncpg.PostgresError) as exc:
        # A database that does not exist is the project without a graph yet;
        # anything else (auth, the server down) is worth a log line, and the
        # reader falls back to the same empty view either way.
        if not isinstance(exc, asyncpg.InvalidCatalogNameError):
            log.info("kg: %s unreachable: %s", dsn, exc)
        return None
    try:
        try:
            entities = await conn.fetch(
                """SELECT id, type, name, description, epoch, created_by,
                          extract(epoch FROM created_at)::float8 AS created_at,
                          updated_by, extract(epoch FROM updated_at)::float8 AS updated_at
                     FROM kg.entities WHERE removed_at IS NULL ORDER BY id"""
            )
            aliases = await conn.fetch(
                "SELECT entity_id, alias FROM kg.aliases WHERE removed_at IS NULL ORDER BY id"
            )
            relations = await conn.fetch(
                """SELECT r.id, r.src, r.dst, r.relation, r.confidence, r.note, r.epoch,
                          r.created_by, extract(epoch FROM r.created_at)::float8 AS created_at
                     FROM kg.relations r
                     JOIN kg.entities s ON s.id = r.src AND s.removed_at IS NULL
                     JOIN kg.entities d ON d.id = r.dst AND d.removed_at IS NULL
                    WHERE r.removed_at IS NULL ORDER BY r.id"""
            )
        except asyncpg.UndefinedTableError:
            return None
        aka: dict[int, list[str]] = {}
        for row in aliases:
            aka.setdefault(row["entity_id"], []).append(row["alias"])
        nodes = [{
            "kind": "entity",
            "id": str(row["id"]),
            "chain": str(row["id"]),
            "slug": "",
            "package": "",
            "title": row["name"],
            "entityType": row["type"],
            "aliases": aka.get(row["id"], []),
            "description": row["description"] or None,
            "epoch": row["epoch"],
            "createdAt": row["created_at"],
            "createdBy": row["created_by"],
            "updatedAt": row["updated_at"],
            "updatedBy": row["updated_by"],
            "attempt": 1,
            "activity": None,
            "threadId": None,
            "threadTitle": None,
            "costUsd": None,
            "finishedAt": None,
        } for row in entities]
        edges = [{
            "from": str(row["src"]),
            "to": str(row["dst"]),
            "kind": "relation",
            "id": str(row["id"]),
            "relation": row["relation"],
            "confidence": row["confidence"],
            "note": row["note"] or None,
            "epoch": row["epoch"],
            "createdAt": row["created_at"],
            "createdBy": row["created_by"],
        } for row in relations]
        return {"nodes": nodes, "edges": edges}
    finally:
        await conn.close()

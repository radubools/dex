"""The knowledge graph's readers: the `/api/kg` endpoint and the module
behind it.

The graph lives in the project's own database — the `<project>_kg`
convention on dex's server, or the `kg:<project>` setting — written by the
ontology skill. The `graph_db` fixture (conftest) builds a throwaway of
those with the skill's own schema; these tests write rows the way the skill
writes them and read them back the way the Knowledge Graph view and the
remote bridge will.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from dex import kg
from dex.api import create_app
from dex.config import Config
from dex.store import SettingsStore
from tests.conftest import kg_server


async def _seed(conn) -> None:
    """Two entities (one hidden), an alias, and three relations: one plain,
    one hidden, one pointing at the hidden entity. Rome and its relation
    carry an epoch; Augustus carries none."""
    await conn.execute(
        """INSERT INTO kg.entities (id, type, name, normal_name, description, epoch, created_by)
           VALUES (1, 'civilization', 'Rome', 'rome', 'the city of seven hills', 'Ancient', 'dex'),
                  (2, 'figure', 'Augustus', 'augustus', '', NULL, 'stefana'),
                  (3, 'place', 'Carthage', 'carthage', '', 'Ancient', 'dex')""")
    await conn.execute(
        "UPDATE kg.entities SET removed_by = 'dex', removed_at = now() WHERE id = 3")
    await conn.execute(
        """INSERT INTO kg.aliases (entity_id, alias, normal_alias, created_by)
           VALUES (1, 'ROMA', 'roma', 'dex'), (1, 'the eternal city', 'the eternal city', 'dex')""")
    await conn.execute(
        """INSERT INTO kg.relations (id, src, dst, relation, confidence, note, epoch, created_by)
           VALUES (1, 1, 2, 'ruled', 0.9, 'the first emperor', 'Ancient', 'dex'),
                  (2, 1, 2, 'founded', 0.7, '', 'Ancient', 'stefana'),
                  (3, 1, 3, 'fought', 0.8, '', 'Ancient', 'dex')""")
    await conn.execute(
        "UPDATE kg.relations SET removed_by = 'dex', removed_at = now() WHERE id = 2")


# ------------------------------------------------------------------ the module


def test_the_convention_names_the_project_s_database():
    assert kg.derived_dsn("postgresql://127.0.0.1/dex", "civilizations") == \
        "postgresql://127.0.0.1/civilizations_kg"


async def test_the_setting_names_it_too(db):
    settings = SettingsStore(db)
    await settings.set("kg:algorithms", "postgresql://elsewhere/other_kg")
    assert await kg.dsn_for(settings, Config(), "algorithms") == "postgresql://elsewhere/other_kg"
    assert await kg.dsn_for(settings, Config(database_url="postgresql://127.0.0.1/dex"),
                            "civilizations") == "postgresql://127.0.0.1/civilizations_kg"


async def test_no_database_means_no_graph(dsn):
    assert await kg.graph(kg_server(dsn) + "/no_such_graph_db") is None


async def test_no_schema_means_no_graph(dsn):
    # A database that exists but has no `kg` in it — the server itself.
    assert await kg.graph(kg_server(dsn) + "/postgres") is None


async def test_the_graph_reads_through_the_dsn(kg_dsn, graph_db):
    await _seed(graph_db)
    got = await kg.graph(kg_dsn)
    assert got is not None
    nodes, edges = got["nodes"], got["edges"]
    # The hidden entity is not here, and neither is the edge to it.
    assert [n["title"] for n in nodes] == ["Rome", "Augustus"]
    rome = nodes[0]
    assert rome["kind"] == "entity" and rome["id"] == "1" and rome["chain"] == "1"
    assert rome["entityType"] == "civilization"
    assert rome["aliases"] == ["ROMA", "the eternal city"]
    assert rome["description"] == "the city of seven hills"
    assert rome["epoch"] == "Ancient"
    assert nodes[1]["description"] is None
    assert nodes[1]["epoch"] is None
    assert isinstance(rome["createdAt"], float) and rome["createdAt"] > 0
    assert rome["createdBy"] == "dex"
    # The hidden relation is not here; the plain ones are, with their labels.
    assert [(e["from"], e["to"], e["relation"]) for e in edges] == [("1", "2", "ruled")]
    assert edges[0]["kind"] == "relation" and edges[0]["id"] == "1"
    assert edges[0]["confidence"] == pytest.approx(0.9)
    assert edges[0]["note"] == "the first emperor"
    assert edges[0]["epoch"] == "Ancient"
    assert edges[0]["createdBy"] == "dex"


# ------------------------------------------------------------------- endpoint


@pytest.fixture(autouse=True)
def clean(db):
    """Every test starts from an empty database — a setting one test wrote
    must not name the graph the next one reads."""
    yield


@pytest.fixture
def client(config: Config, dsn: str, monkeypatch):
    monkeypatch.setattr("dex.queue.TaskRunner", __import__(
        "tests.conftest", fromlist=["InstantRunner"]).InstantRunner)
    guarded = Config(**{**config.__dict__, "token": "secret"})
    with TestClient(create_app(guarded), headers={"x-dex-token": "secret"}) as c:
        yield c


async def test_the_endpoint_serves_the_graph(client, db, kg_dsn, graph_db):
    await _seed(graph_db)
    await SettingsStore(db).set("kg:algorithms", kg_dsn)
    body = client.get("/api/kg", params={"project": "algorithms"}).json()
    assert body["project"] == "algorithms"
    assert [n["title"] for n in body["nodes"]] == ["Rome", "Augustus"]
    assert [(e["from"], e["to"], e["relation"]) for e in body["edges"]] == [("1", "2", "ruled")]


async def test_the_endpoint_says_when_there_is_no_graph(client):
    body = client.get("/api/kg", params={"project": "algorithms"}).json()
    assert body["nodes"] == [] and body["edges"] == []
    assert "no knowledge graph yet" in body["message"]

"""The ontology skill's graph writer signs every row with who added it.

Two lineages live under the name `ontology`: the MailRAG one (facts and
timeline events with evidence — `kg.facts` in its SQL) and the generic one
every other project enables (`init`, entities, aliases and relations). Both
read the attribution from the environment — `DEX_CREATED_BY`, which the
runner sets for every task (`dex` for its own runs, the username or email of
whoever started the task otherwise) — and write it on every row they write.
The commands run here with `psql` replaced by a capture, so they prove the
SQL without a database.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = '[{"message_id": 1, "excerpt": "mailul"}]'


def _kg_versions() -> list[Path]:
    """Every ontology version's `kg.py`, oldest first (by its manifest)."""
    found: list[tuple[float, Path]] = []
    for manifest in (REPO / "skills" / "ontology").glob("*/skill.json"):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        found.append((float(data.get("updated") or 0.0), manifest.parent / "utils" / "kg.py"))
    return [path for _updated, path in sorted(found) if path.is_file()]


def _pick(marker: str) -> Path:
    """The newest `kg.py` whose source carries `marker` — how a lineage is
    told from the other: the MailRAG one writes `kg.facts`, the generic one
    has an `init`."""
    matches = [p for p in _kg_versions() if marker in p.read_text(encoding="utf-8")]
    assert matches, f"no ontology kg.py mentions {marker!r} — the skill owes it"
    return matches[-1]


@pytest.fixture(scope="module")
def mail_kg_path() -> Path:
    return _pick("kg.facts")


@pytest.fixture(scope="module")
def generic_kg_path() -> Path:
    return _pick("def cmd_init")


def _load(kg_path: Path, monkeypatch, **env: str):
    """A fresh `kg.py` under a given environment: it reads the name once, at
    import, so each test loads its own copy."""
    for name in ("KGCreatedBy", "DEX_CREATED_BY", "USER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("kg_under_test", kg_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def _ns(**fields) -> argparse.Namespace:
    return argparse.Namespace(**fields)


def _capture(kg, monkeypatch) -> list[str]:
    captured: list[str] = []
    monkeypatch.setattr(kg, "psql", lambda sql: captured.append(sql) or "1")
    return captured


# ------------------------------------------------------- where the name comes from
# The same rule in both lineages; held on the generic one, the one new
# projects get.


@pytest.mark.parametrize("env,expected", [
    ({"DEX_CREATED_BY": "ada", "USER": "the-os-user"}, "ada"),
    ({"KGCreatedBy": "overridden", "DEX_CREATED_BY": "ada"}, "overridden"),
    ({"USER": "the-os-user"}, "the-os-user"),
    ({}, "kg.py"),
])
def test_the_name_comes_from_the_task_env(generic_kg_path, monkeypatch, env, expected):
    kg = _load(generic_kg_path, monkeypatch, **env)
    assert kg.CREATED_BY == expected


# ------------------------------------------------------- the MailRAG lineage


@pytest.mark.parametrize("who", ["dex", "ada", "op@x.com"])
def test_mail_every_write_signs_the_row(mail_kg_path, monkeypatch, who):
    """Nodes, edges, facts and timeline: all of them carry `created_by`."""
    kg = _load(mail_kg_path, monkeypatch, DEX_CREATED_BY=who)
    captured = _capture(kg, monkeypatch)
    kg.cmd_entity(_ns(type="client", name="Firma X", desc="", first_seen="", last_seen=""))
    kg.cmd_alias(_ns(entity="1", alias="X SRL"))
    kg.cmd_relation(_ns(src="1", dst="2", relation="furnizează", confidence=0.8, evidence=EVIDENCE))
    kg.cmd_fact(_ns(subject="1", predicate="preț", object_text="", object_entity="",
                    statement="Firma X are factură lunară.", valid_from="", valid_to="",
                    confidence=0.7, evidence=EVIDENCE))
    kg.cmd_timeline(_ns(entity="1", date="2024-05-01", title="Primul contract", detail="",
                        evidence=EVIDENCE))
    tables = ("kg.entities", "kg.aliases", "kg.relations", "kg.facts", "kg.timeline_events")
    assert len(captured) == len(tables)
    for sql, table in zip(captured, tables):
        assert table in sql
        assert "created_by" in sql, f"{table} does not record who added it"
        assert f"'{who}'" in sql, f"{table} does not sign the row with the task's name"


def test_mail_an_existing_entity_keeps_its_first_maker(mail_kg_path, monkeypatch):
    """The upsert updates last_seen and description; `created_by` is not among
    them — re-finding an entity does not re-sign it."""
    kg = _load(mail_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _capture(kg, monkeypatch)
    kg.cmd_entity(_ns(type="client", name="Firma X", desc="", first_seen="", last_seen=""))
    update = captured[0].split("ON CONFLICT", 1)[1]
    assert "created_by" not in update


# -------------------------------------------------------- the generic lineage


def test_init_builds_the_schema_with_attribution_columns(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="dex")
    captured = _capture(kg, monkeypatch)
    kg.cmd_init(_ns())
    (sql,) = captured
    assert "CREATE SCHEMA IF NOT EXISTS kg" in sql
    for table in ("kg.entities", "kg.aliases", "kg.relations"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
        head = sql.split(table, 1)[1]
        for column in ("created_by", "updated_by", "removed_by"):
            assert column in head.split(");", 1)[0], f"{table} has no {column}"
    # The epoch column: in the create for a graph built now, and added by
    # ALTER for a graph that predates it.
    assert "epoch TEXT" in sql.split("kg.entities", 1)[1].split(");", 1)[0]
    assert "epoch TEXT" in sql.split("kg.relations", 1)[1].split(");", 1)[0]
    assert "ALTER TABLE kg.entities ADD COLUMN IF NOT EXISTS epoch TEXT" in sql
    assert "ALTER TABLE kg.relations ADD COLUMN IF NOT EXISTS epoch TEXT" in sql


def test_entity_add_is_attributed(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _capture(kg, monkeypatch)
    kg.cmd_entity(_ns(type="client", name="Firma X", desc="client vechi",
                      epoch="Ancient", id="", remove=""))
    (sql,) = [s for s in captured if "INSERT INTO kg.entities" in s]
    assert "INSERT INTO kg.entities" in sql
    assert "created_by" in sql and "'ada'" in sql
    assert "epoch" in sql and "'Ancient'" in sql
    # What is already there is updated, not twinned — and the update says who.
    assert "ON CONFLICT" in sql and "updated_by" in sql


def test_entity_modify_and_remove_are_attributed(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="op@x.com")
    captured = _capture(kg, monkeypatch)
    kg.cmd_entity(_ns(type="", name="", desc="richer", epoch="Medieval", id="12", remove=""))
    kg.cmd_entity(_ns(type="", name="", desc="", epoch="", id="", remove="12"))
    modify, remove = captured
    assert modify.startswith("UPDATE kg.entities")
    assert "description" in modify and "epoch" in modify
    assert "updated_by" in modify and "'op@x.com'" in modify
    assert remove.startswith("UPDATE kg.entities")
    assert "removed_by" in remove and "removed_at" in remove and "'op@x.com'" in remove


def test_alias_add_and_remove_are_attributed(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="dex")
    captured = _capture(kg, monkeypatch)
    kg.cmd_alias(_ns(entity="1", alias="X SRL", remove=False))
    kg.cmd_alias(_ns(entity="1", alias="X SRL", remove=True))
    add, remove = captured
    assert "INSERT INTO kg.aliases" in add and "created_by" in add and "'dex'" in add
    assert "UPDATE kg.aliases" in remove
    assert "removed_by" in remove and "'dex'" in remove


def test_relation_add_modify_remove_are_attributed(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _capture(kg, monkeypatch)
    kg.cmd_relation(_ns(src="1", dst="2", relation="depends on", confidence=0.8,
                        note="din cerere", epoch="Ancient", id="", remove=""))
    kg.cmd_relation(_ns(src="", dst="", relation="", confidence=None,
                        note="mai clar", epoch="", id="7", remove=""))
    kg.cmd_relation(_ns(src="", dst="", relation="", confidence=None,
                        note="", epoch="", id="", remove="7"))
    add, modify, remove = captured
    assert "INSERT INTO kg.relations" in add
    assert "created_by" in add and "'ada'" in add
    assert "epoch" in add and "'Ancient'" in add
    assert modify.startswith("UPDATE kg.relations")
    assert "note" in modify and "updated_by" in modify and "'ada'" in modify
    assert remove.startswith("UPDATE kg.relations")
    assert "removed_by" in remove and "'ada'" in remove


def test_reads_show_the_epoch(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="dex")
    captured = _capture(kg, monkeypatch)
    kg.cmd_ids(_ns(name="Firma", type="", exact=False))
    kg.cmd_dump(_ns(limit=200))  # two queries: entities, relations
    assert "epoch" in captured[0], "ids does not show the epoch"
    assert "epoch" in captured[1] and "epoch" in captured[2], "dump does not show the epoch"


def test_no_read_ever_shows_a_hidden_row(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="dex")
    captured = _capture(kg, monkeypatch)
    kg.cmd_ids(_ns(name="Firma", type="", exact=False))
    kg.cmd_find(_ns(text="contract", limit=10))          # two queries: entities, relations
    kg.cmd_neighbors(_ns(id="1", depth=2))
    kg.cmd_dump(_ns(limit=200))                          # two queries: entities, relations
    kg.cmd_stats(_ns())
    assert len(captured) == 7
    for sql in captured:
        assert "removed_at IS NULL" in sql, f"a read does not filter hidden rows: {sql[:80]}"


def test_a_hidden_row_can_come_back(generic_kg_path, monkeypatch):
    """Adding an entity or a relation that is already there — even hidden —
    brings it back instead of making a twin."""
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _capture(kg, monkeypatch)
    kg.cmd_entity(_ns(type="client", name="Firma X", desc="", epoch="", id="", remove=""))
    kg.cmd_relation(_ns(src="1", dst="2", relation="depends on", confidence=0.8,
                        note="", epoch="", id="", remove=""))
    for sql in captured:
        if "kg.meta" in sql or "kg.entity_types" in sql:
            continue   # the default-epoch read and the type library, not graph writes
        assert "removed_by = NULL" in sql and "removed_at = NULL" in sql


# ------------------------------------------------------ the graph's default epoch


def test_init_can_set_a_default_epoch(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="dex")
    captured = _capture(kg, monkeypatch)
    kg.cmd_init(_ns(default_epoch="Modern"))
    assert "CREATE TABLE IF NOT EXISTS kg.meta" in captured[0]
    assert "kg.meta" in captured[1] and "'Modern'" in captured[1]


def test_an_add_without_an_epoch_lands_in_the_graph_default(generic_kg_path, monkeypatch):
    """A graph whose default is Modern: a write that names no epoch lands
    there. An explicit --epoch still wins, and a row that already has an
    epoch keeps it — the default only fills what is unassigned."""
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured: list[str] = []

    def fake_psql(sql: str) -> str:
        captured.append(sql)
        if sql.strip().upper().startswith("SELECT") and "kg.meta" in sql:
            return "Modern"
        return "1"

    monkeypatch.setattr(kg, "psql", fake_psql)
    kg.cmd_entity(_ns(type="place", name="Cafeneaua", desc="", epoch="", id="", remove=""))
    insert = captured[-1]
    assert "INSERT INTO kg.entities" in insert and "'Modern'" in insert
    assert "COALESCE(NULL, kg.entities.epoch, 'Modern')" in insert
    kg.cmd_relation(_ns(src="1", dst="2", relation="near", confidence=0.8,
                        note="", epoch="", id="", remove=""))
    assert "INSERT INTO kg.relations" in captured[-1] and "'Modern'" in captured[-1]


def test_an_explicit_epoch_wins_over_the_default(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured: list[str] = []

    def fake_psql(sql: str) -> str:
        captured.append(sql)
        if "kg.meta" in sql:
            return "Modern"
        return "1"

    monkeypatch.setattr(kg, "psql", fake_psql)
    kg.cmd_entity(_ns(type="place", name="Curtea Veche", desc="", epoch="Ancient", id="", remove=""))
    assert "'Ancient'" in captured[-1]
    assert "COALESCE('Ancient', kg.entities.epoch, 'Ancient')" in captured[-1]


def test_a_graph_without_the_meta_table_adds_without_a_default(generic_kg_path, monkeypatch):
    """A graph init'd before the meta table: the read fails, and the write
    goes on as it always did — no epoch, no default."""
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured: list[str] = []

    def fake_psql(sql: str) -> str:
        if "kg.meta" in sql:
            raise SystemExit('relation "kg.meta" does not exist')
        captured.append(sql)
        return "1"

    monkeypatch.setattr(kg, "psql", fake_psql)
    kg.cmd_entity(_ns(type="place", name="Cafeneaua", desc="", epoch="", id="", remove=""))
    insert = captured[-1]
    assert "INSERT INTO kg.entities" in insert
    assert "COALESCE(NULL, kg.entities.epoch, NULL)" in insert


# ----------------------------------------------------------- the type library


def _library_psql(kg, monkeypatch, registered: dict[str, str]):
    """psql that answers the library lookups from `registered` — normalised
    name to the display form the library holds — and captures everything."""
    captured: list[str] = []

    def fake_psql(sql: str) -> str:
        captured.append(sql)
        if sql.strip().upper().startswith("SELECT") and "kg.entity_types" in sql:
            hit = re.search(r"normal_name = '([^']*)'", sql)
            return registered.get(hit.group(1), "") if hit else ""
        return "1"

    monkeypatch.setattr(kg, "psql", fake_psql)
    return captured


def test_init_creates_the_type_library(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="dex")
    captured = _capture(kg, monkeypatch)
    kg.cmd_init(_ns())
    (sql,) = captured
    assert "CREATE TABLE IF NOT EXISTS kg.entity_types" in sql
    head = sql.split("kg.entity_types", 1)[1].split(");", 1)[0]
    for column in ("normal_name", "name", "emoji", "created_by"):
        assert column in head


def test_a_new_type_is_registered_with_the_map_s_emoji(generic_kg_path, monkeypatch):
    """The graph has never seen `figure`: the write registers it — the map's
    emoji, signed — and the entity lands under the library's form."""
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _library_psql(kg, monkeypatch, {})
    kg.cmd_entity(_ns(type="figure", name="Constantine", desc="", epoch="", id="", remove=""))
    (register,) = [s for s in captured if "INSERT INTO kg.entity_types" in s]
    assert "'figure'" in register and "'👤'" in register and "'ada'" in register
    (insert,) = [s for s in captured if "INSERT INTO kg.entities" in s]
    assert "'👤 figure'" in insert


def test_a_known_type_is_reused_whatever_the_write_brought(generic_kg_path, monkeypatch):
    """`FIGURE` and `👤 figure` are the type the library holds: the entities
    land under its form, and the library is not touched again."""
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _library_psql(kg, monkeypatch, {"figure": "👤 figure"})
    kg.cmd_entity(_ns(type="FIGURE", name="Theodora", desc="", epoch="", id="", remove=""))
    kg.cmd_entity(_ns(type="👤 figure", name="Basil I", desc="", epoch="", id="", remove=""))
    assert not any("INSERT INTO kg.entity_types" in s for s in captured)
    inserts = [s for s in captured if "INSERT INTO kg.entities" in s]
    assert len(inserts) == 2 and all("'👤 figure'" in s for s in inserts)


def test_a_new_type_brings_its_own_emoji(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _library_psql(kg, monkeypatch, {})
    kg.cmd_entity(_ns(type="🏰 fortress", name="Deva", desc="", epoch="", id="", remove=""))
    (register,) = [s for s in captured if "INSERT INTO kg.entity_types" in s]
    assert "'fortress'" in register and "'🏰'" in register
    (insert,) = [s for s in captured if "INSERT INTO kg.entities" in s]
    assert "'🏰 fortress'" in insert


def test_an_unregistered_type_without_an_emoji_draws_one_it_keeps(generic_kg_path, monkeypatch):
    """No emoji brought, no map entry: the palette's, the same one every time
    for the name — and committed, so the next write reuses it."""
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _library_psql(kg, monkeypatch, {})
    kg.cmd_entity(_ns(type="castle", name="The Keep", desc="", epoch="", id="", remove=""))
    (register,) = [s for s in captured if "INSERT INTO kg.entity_types" in s]
    emoji = kg.pick_emoji("castle")
    assert emoji in kg.PALETTE and emoji not in kg.EMOJI.values()
    assert f"'{emoji}'" in register
    assert kg.pick_emoji("castle") == emoji
    # The library knows it now: the next write reuses the committed form.
    captured2 = _library_psql(kg, monkeypatch, {"castle": f"{emoji} castle"})
    kg.cmd_entity(_ns(type="CASTLE", name="The Keep", desc="", epoch="", id="", remove=""))
    assert not any("INSERT INTO kg.entity_types" in s for s in captured2)
    assert f"'{emoji} castle'" in captured2[-1]


def test_modifying_the_type_goes_through_the_library(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _library_psql(kg, monkeypatch, {"figure": "👤 figure"})
    kg.cmd_entity(_ns(type="figure", name="", desc="", epoch="", id="12", remove=""))
    (update,) = [s for s in captured if s.startswith("UPDATE kg.entities")]
    assert "'👤 figure'" in update


def test_the_type_filter_normalises_without_registering(generic_kg_path, monkeypatch):
    """`ids --type` goes through the library like every type does — but a
    read must not write: the filter uses the library's form, and an unknown
    type does not register itself."""
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _library_psql(kg, monkeypatch, {"figure": "👤 figure"})
    kg.cmd_ids(_ns(name="Constantine", type="FIGURE", exact=False))
    assert any("e.type = '👤 figure'" in s for s in captured)
    assert not any("INSERT INTO kg.entity_types" in s for s in captured)


def test_types_lists_the_library_and_what_is_stray(generic_kg_path, monkeypatch):
    kg = _load(generic_kg_path, monkeypatch, DEX_CREATED_BY="ada")
    captured = _capture(kg, monkeypatch)
    kg.cmd_types(_ns())
    assert len(captured) == 2
    assert "kg.entity_types" in captured[0] and "count(e.id)" in captured[0]
    assert "not in the library" in captured[1]

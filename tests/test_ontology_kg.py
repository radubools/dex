"""The ontology skill's graph writer signs every row with who added it.

`kg.py` reads the attribution from the environment — `DEX_CREATED_BY`, which
the runner sets for every task (`dex` for its own runs, the username or email
of whoever started the task otherwise) — and writes it as `created_by` on
every table it writes to: entities and aliases (the nodes), relations (the
edges), facts and timeline events. The commands run here with `psql` replaced
by a capture, so they prove the SQL without a database.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = '[{"message_id": 1, "excerpt": "mailul"}]'


def _kg_paths() -> list[Path]:
    """Every ontology version's `kg.py`, oldest first (by its manifest)."""
    found: list[tuple[float, Path]] = []
    for manifest in (REPO / "skills" / "ontology").glob("*/skill.json"):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        found.append((float(data.get("updated") or 0.0), manifest.parent / "utils" / "kg.py"))
    return [path for _updated, path in sorted(found) if path.is_file()]


def _aware_kg() -> Path:
    """The newest ontology `kg.py` that knows the attribution env var."""
    aware = [p for p in _kg_paths() if "DEX_CREATED_BY" in p.read_text(encoding="utf-8")]
    assert aware, "no ontology kg.py reads DEX_CREATED_BY — the skill owes attribution"
    return aware[-1]


@pytest.fixture
def kg_path() -> Path:
    return _aware_kg()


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


def _writes(kg, monkeypatch) -> list[str]:
    """Run every writing command, capturing the SQL each one sent."""
    captured: list[str] = []
    monkeypatch.setattr(kg, "psql", lambda sql: captured.append(sql) or "1")
    kg.cmd_entity(_ns(type="client", name="Firma X", desc="", first_seen="", last_seen=""))
    kg.cmd_alias(_ns(entity="1", alias="X SRL"))
    kg.cmd_relation(_ns(src="1", dst="2", relation="furnizează", confidence=0.8, evidence=EVIDENCE))
    kg.cmd_fact(_ns(subject="1", predicate="preț", object_text="", object_entity="",
                    statement="Firma X are factură lunară.", valid_from="", valid_to="",
                    confidence=0.7, evidence=EVIDENCE))
    kg.cmd_timeline(_ns(entity="1", date="2024-05-01", title="Primul contract", detail="",
                        evidence=EVIDENCE))
    return captured


# ------------------------------------------------------- where the name comes from


def test_the_name_comes_from_the_task_env(kg_path, monkeypatch):
    kg = _load(kg_path, monkeypatch, DEX_CREATED_BY="ada", USER="the-os-user")
    assert kg.CREATED_BY == "ada"


def test_an_explicit_override_wins(kg_path, monkeypatch):
    kg = _load(kg_path, monkeypatch, KGCreatedBy="overridden", DEX_CREATED_BY="ada")
    assert kg.CREATED_BY == "overridden"


def test_run_by_hand_it_falls_back_to_the_os_user(kg_path, monkeypatch):
    kg = _load(kg_path, monkeypatch, USER="the-os-user")
    assert kg.CREATED_BY == "the-os-user"


def test_with_nobody_to_ask_it_signs_itself(kg_path, monkeypatch):
    kg = _load(kg_path, monkeypatch)
    assert kg.CREATED_BY == "kg.py"


# ------------------------------------------------------------- what gets written


@pytest.mark.parametrize("who", ["dex", "ada", "op@x.com"])
def test_every_write_signs_the_row(kg_path, monkeypatch, who):
    """Nodes, edges, facts and timeline: all of them carry `created_by`."""
    kg = _load(kg_path, monkeypatch, DEX_CREATED_BY=who)
    captured = _writes(kg, monkeypatch)
    tables = ("kg.entities", "kg.aliases", "kg.relations", "kg.facts", "kg.timeline_events")
    assert len(captured) == len(tables)
    for sql, table in zip(captured, tables):
        assert table in sql
        assert "created_by" in sql, f"{table} does not record who added it"
        assert f"'{who}'" in sql, f"{table} does not sign the row with the task's name"


def test_an_existing_entity_keeps_its_first_maker(kg_path, monkeypatch):
    """The upsert updates last_seen and description; `created_by` is not among
    them — re-finding an entity does not re-sign it."""
    kg = _load(kg_path, monkeypatch, DEX_CREATED_BY="ada")
    (sql,) = _writes(kg, monkeypatch)[:1]
    update = sql.split("ON CONFLICT", 1)[1]
    assert "created_by" not in update

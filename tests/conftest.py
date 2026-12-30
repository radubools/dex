"""Shared fixtures. The database-backed tests run against a real Postgres.

Set `DEX_TEST_DATABASE_URL` to point them elsewhere; they are skipped entirely
when no server is reachable, so the pure-logic tests still run anywhere.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
from pathlib import Path

import pytest

from dex.config import Config
from dex.db import Database
from dex.models import TaskState

TEST_DSN = os.environ.get("DEX_TEST_DATABASE_URL", "postgresql://127.0.0.1/dex_test")
DEFAULT_PROJECT = "algorithms"


# The remote bridge reads ~/.config/dex/remote.json; a test must never reach
# the real cloud project through it, whatever the machine has configured.
os.environ["DEX_REMOTE_CONFIG"] = os.devnull + ".dex-remote-none"


@pytest.fixture(autouse=True)
def _no_routing(monkeypatch):
    """A message stays where it is posted, without a real model call, unless a test routes it."""
    async def stay(*_args, **_kwargs):
        return None
    monkeypatch.setattr("dex.api.route_message", stay)


@pytest.fixture(autouse=True)
def _no_model_router(monkeypatch):
    """No test reads the operator's model router (8300): it answers nothing unless a test says so."""
    monkeypatch.setattr("dex.opencode.router_models", lambda: None)


@pytest.fixture(autouse=True)
def _no_transcripts(monkeypatch, tmp_path):
    """The startup backfill reads no real Claude sessions (`dex.transcripts`)."""
    monkeypatch.setattr("dex.transcripts.projects_dir", lambda: tmp_path / "no-claude-projects")


@pytest.fixture(scope="session")
def dsn() -> str:
    return TEST_DSN


@pytest.fixture(scope="session", autouse=True)
def _one_session_at_a_time(dsn: str):
    """Serialise pytest sessions that share one test database.

    Every test empties each table, and the queue's workers claim whatever
    queued row they find without caring which session created it. Two sessions
    pointed at the same database therefore corrupt each other: one runs the
    other's task, and rows vanish from under a test mid-assertion. It surfaces
    as unrelated scheduling tests timing out at random, which is expensive to
    chase and easy to misread as a product bug -- so wait for the other session
    rather than racing it.

    Synchronous and session-scoped on purpose: it must outlive every event loop
    pytest-asyncio creates, and taking the lock needs no loop of its own.
    """
    key = hashlib.sha256(dsn.encode()).hexdigest()[:16]
    path = Path(tempfile.gettempdir()) / f"dex-tests-{key}.lock"
    handle = path.open("w")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(f"\nanother pytest session is using {dsn}; waiting for it...", flush=True)
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


@pytest.fixture
async def db(dsn: str):
    """A connected database with every table emptied."""
    database = Database(dsn)
    try:
        await database.connect()
    except RuntimeError as exc:
        pytest.skip(f"no test database: {exc}")
    # DELETE rather than TRUNCATE: TRUNCATE needs an ACCESS EXCLUSIVE lock, so
    # it blocks behind any connection a previous test has not finished closing,
    # which showed up as occasional multi-second stalls and timeouts.
    await database.pool.execute(
        "DELETE FROM events; DELETE FROM task_messages; DELETE FROM tasks; "
        "DELETE FROM threads; DELETE FROM settings; DELETE FROM topic_reviews; "
        # Identity too, or users accumulate across tests and anything counting
        # them -- "is this the last admin?" -- sees the previous test's people.
        "DELETE FROM sessions; DELETE FROM user_projects; DELETE FROM users; "
        "DELETE FROM oauth_states; "
        "DELETE FROM projects;"
    )
    # Every task belongs to a project, and startup guarantees the default one
    # exists. Seed it here so tests start from the same footing.
    await database.pool.execute(
        "INSERT INTO projects (slug, name) VALUES ($1, $2) ON CONFLICT DO NOTHING",
        DEFAULT_PROJECT, DEFAULT_PROJECT.title(),
    )
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture(autouse=True)
def _no_startup_grace(monkeypatch):
    """Skip the restart settling period.

    Production holds queued work for half a minute after a restart. A test
    suite that waited that long for every manager it builds would take hours,
    so it is zero here and exercised deliberately by the tests that are about
    it.
    """
    monkeypatch.setattr("dex.queue.TaskManager.startup_grace_s", 0.0, raising=False)


@pytest.fixture
def config(tmp_path: Path, dsn: str) -> Config:
    cfg = Config(
        workspace=tmp_path,
        assets_dir=tmp_path / "assets",
        state_dir=tmp_path / ".dex",
        database_url=dsn,
        token="",
    )
    cfg.ensure_dirs()
    return cfg


class InstantRunner:
    """A run that succeeds immediately, so the API can be exercised offline."""

    def __init__(self, task, config, bus, store, settings=None):
        self.task, self.config, self.bus, self.store = task, config, bus, store
        self.settings = settings

    async def run(self) -> None:
        self.task.output_dir(self.config.assets_dir).mkdir(parents=True, exist_ok=True)
        self.task.state = TaskState.SUCCEEDED
        await self.store.set_state(self.task.id, TaskState.SUCCEEDED)


# ------------------------------------------------------- the knowledge graph --
# The ontology skill writes a project's graph to the project's own database.
# These fixtures give a test one throwaway of those, built by the generic
# skill's own schema, so what the readers are tested against is what the
# skill actually writes.

KG_DB = "dex_kg_test"
REPO = Path(__file__).resolve().parents[1]


def kg_server(dsn: str) -> str:
    """A DSN's server without its database: `postgresql://host:port`."""
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def skill_schema() -> str:
    """The generic ontology skill's own `init` DDL — the newest `kg.py` on
    disk that has one, by its manifest's time (directory names hash-sort,
    they do not order) — so a test graph is built exactly as a task builds
    it."""
    import importlib.util
    import json
    import sys
    found: list[tuple[float, Path]] = []
    for manifest in (REPO / "skills" / "ontology").glob("*/skill.json"):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        kg_path = manifest.parent / "utils" / "kg.py"
        if kg_path.is_file() and "def cmd_init" in kg_path.read_text(encoding="utf-8"):
            found.append((float(data.get("updated") or 0.0), kg_path))
    assert found, "no generic ontology kg.py with an init on disk"
    path = max(found)[1]
    spec = importlib.util.spec_from_file_location("kg_skill_for_fixtures", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module.SCHEMA_SQL


@pytest.fixture
async def graph_db(dsn: str):
    """A throwaway project graph database, built by the skill's schema and
    emptied, so every test seeds it the same way."""
    import asyncpg
    admin = await asyncpg.connect(kg_server(dsn) + "/postgres")
    try:
        await admin.execute(f"CREATE DATABASE {KG_DB}")
    except asyncpg.exceptions.DuplicateDatabaseError:
        pass
    finally:
        await admin.close()
    conn = await asyncpg.connect(kg_server(dsn) + "/" + KG_DB)
    try:
        await conn.execute(skill_schema())
        await conn.execute(
            "TRUNCATE kg.aliases, kg.entities, kg.relations RESTART IDENTITY CASCADE")
        yield conn
    finally:
        await conn.close()


@pytest.fixture
def kg_dsn(dsn: str) -> str:
    """The DSN of the throwaway graph database above."""
    return kg_server(dsn) + "/" + KG_DB

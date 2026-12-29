"""Who the work of a task is attributed to.

Every trigger writes its own name on the task it starts — the signed-in
user's username for local work, the sender's email for a remote request,
`dex:<kind>` for dex's own machinery — and the runner passes it to the run
as `DEX_CREATED_BY`, so the skills' utilities sign what they write with it
(the ontology skill's `kg.py` records it as `created_by` on every graph
row). These tests hold both halves: the name on the task, and the name in
the run's environment.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dex.api import create_app
from dex.bus import EventBus
from dex.game_chat import ChatMessage, start_chat
from dex.identity import ROLE_ADMIN, SESSION_COOKIE, IdentityStore
from dex.models import Task
from dex.runner import TaskRunner
from dex.store import SettingsStore, TaskStore


# ------------------------------------------------------------------- the rule


def test_dexs_own_runs_are_attributed_to_dex():
    """The ideation cycle, the todos, and everything they start: `dex`."""
    task = Task(problem="p", title="t", slug="s", scope="ideation")
    task.created_by = "dex:ideation"
    assert task.attribution == "dex"
    # Even one nobody recorded the maker of — a hand-queued ideation run.
    task.created_by = None
    assert task.attribution == "dex"
    # The same for the todos dex's machinery starts, and their children.
    task.created_by = "dex:todo"
    assert task.attribution == "dex"


def test_a_persons_task_carries_their_name():
    task = Task(problem="p", title="t", slug="s")
    task.created_by = "ada"
    assert task.attribution == "ada"
    task.created_by = "op@x.com"  # a remote sender
    assert task.attribution == "op@x.com"


def test_no_recorded_maker_means_no_attribution():
    """Left to the writing tool's own fallback, rather than guessed at."""
    assert Task(problem="p", title="t", slug="s").attribution is None


# ------------------------------------------------------------- the run's env


class QuietClient:
    """An agent that finishes its turn without saying or writing anything."""

    def __init__(self, options):
        self.options = options

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        return None

    async def receive_response(self):
        return
        yield  # pragma: no cover - never reached, makes this a generator

    receive_messages = receive_response


@pytest.fixture
async def run_task(config, db, monkeypatch):
    """A run through the real runner, with the agent replaced by a quiet one
    that records the options it was started with."""
    bus = EventBus(db)
    store = TaskStore(db)
    seen: dict[str, Any] = {}

    class CapturingClient(QuietClient):
        def __init__(self, options):
            super().__init__(options)
            seen["options"] = options

    monkeypatch.setattr("dex.runner.ClaudeSDKClient", CapturingClient, raising=False)

    async def go(task: Task) -> Task:
        await store.create(task)
        await TaskRunner(task, config, bus, store, SettingsStore(db)).run()
        return task

    try:
        yield go, seen
    finally:
        await bus.stop()


def package_task(**fields) -> Task:
    fields.setdefault("slug", "attr-one")
    task = Task(problem="Do a thing", title="Do a thing", **fields)
    task.project = "algorithms"
    return task


async def test_the_runs_environment_carries_the_attribution(run_task):
    go, seen = run_task
    task = package_task()
    task.created_by = "ada"
    await go(task)
    assert seen["options"].env["DEX_CREATED_BY"] == "ada"


async def test_an_ideation_run_is_attributed_to_dex(run_task):
    go, seen = run_task
    task = package_task(scope="ideation")
    task.created_by = "dex:ideation"
    await go(task)
    assert seen["options"].env["DEX_CREATED_BY"] == "dex"


async def test_a_todo_is_attributed_to_dex_too(run_task):
    go, seen = run_task
    task = package_task(scope="power")
    task.created_by = "dex:todo"
    await go(task)
    assert seen["options"].env["DEX_CREATED_BY"] == "dex"


async def test_a_task_with_no_recorded_maker_sets_no_attribution(run_task):
    go, seen = run_task
    await go(package_task())
    assert "DEX_CREATED_BY" not in (seen["options"].env or {})


async def test_the_e2e_switch_still_reaches_the_run(run_task):
    """`DEX_SKIP_E2E` rode the same path; the attribution must not drop it."""
    go, seen = run_task
    task = package_task()
    task.options = {"e2e": False}
    await go(task)
    assert seen["options"].env["DEX_SKIP_E2E"] == "1"
    assert "DEX_CREATED_BY" not in seen["options"].env


# ------------------------------------------------------- who started it here


@pytest.fixture
def signed_in(config, db, monkeypatch):
    """An app with sign-in on, helpers that sign a local or a Google account
    in, and tasks that finish instantly."""
    enabled = dataclasses.replace(
        config, password_auth=True, google_client_id="", google_client_secret="", token=""
    )
    monkeypatch.setattr(
        "dex.queue.TaskRunner",
        __import__("tests.conftest", fromlist=["InstantRunner"]).InstantRunner,
    )
    identity = IdentityStore(db)
    with TestClient(create_app(enabled)) as client:

        async def sign_in_local(username: str = "ada") -> str:
            user = await identity.create_local_user(
                username=username, password="a-long-enough-password",
                role=ROLE_ADMIN, must_change_password=False,
            )
            client.cookies.set(SESSION_COOKIE, await identity.create_session(user.id, "pytest"))
            return user.username

        async def sign_in_google(email: str = "ada@gmail.com") -> str:
            user = await identity.upsert_google_user(
                {"sub": f"google-{email}", "email": email, "name": "Ada"}, set()
            )
            # A first sign-in has no role, and no role is the absence of one;
            # the test needs the capability to run tasks.
            await identity.set_role(user.id, ROLE_ADMIN)
            client.cookies.set(SESSION_COOKIE, await identity.create_session(user.id, "pytest"))
            return user.email

        yield client, sign_in_local, sign_in_google


async def test_a_task_started_from_the_ui_carries_the_username(signed_in, db):
    client, sign_in, _ = signed_in
    await sign_in("ada")
    made = client.post("/api/tasks", json={"problem": "Two Sum", "title": "Two Sum"})
    assert made.status_code == 200, made.text
    assert await db.pool.fetchval(
        "SELECT created_by FROM tasks WHERE id = $1", made.json()["task"]["id"]) == "ada"


async def test_a_google_account_is_attributed_by_its_email(signed_in, db):
    """A Google sign-in has no local username; the email is the name it has."""
    client, _, sign_in_google = signed_in
    await sign_in_google("ada@gmail.com")
    made = client.post("/api/tasks", json={"problem": "Two Sum", "title": "Two Sum"})
    assert made.status_code == 200, made.text
    assert await db.pool.fetchval(
        "SELECT created_by FROM tasks WHERE id = $1", made.json()["task"]["id"]) == "ada@gmail.com"


async def test_a_chat_typed_in_dex_carries_the_username(signed_in, config, db, tmp_path):
    client, sign_in, _ = signed_in
    await sign_in("ada")
    await db.pool.execute("INSERT INTO projects (slug, name) VALUES ('ml', 'ML')")
    game = tmp_path / "games" / "workshop"
    (game / "public" / "assets").mkdir(parents=True)
    thread = await client_thread(client, "Chats", "ml")
    config.state_dir.mkdir(parents=True, exist_ok=True)
    (config.state_dir / "game-chat.json").write_text(json.dumps({"projects": {"ml": {
        "game": "Workshop", "root": str(game), "token": "chat-secret", "threadId": thread,
    }}}))
    made = client.post(f"/api/threads/{thread}/messages", json={"text": "Make the guide wave"})
    assert made.status_code == 200, made.text
    chat_id = made.json()["chat"]["id"]
    assert await db.pool.fetchval("SELECT created_by FROM tasks WHERE id = $1", chat_id) == "ada"


async def client_thread(client: TestClient, title: str, project: str) -> str:
    thread = client.post("/api/threads", json={"title": title, "project": project}).json()
    return thread.get("id") or thread.get("thread", {}).get("id")


async def test_start_chat_records_who_started_it(config, db):
    """The game-chat entry point itself, whatever route called it."""
    from dex.queue import TaskManager
    from dex.store import ThreadStore

    await db.pool.execute("INSERT INTO projects (slug, name) VALUES ('ml', 'ML')")
    threads = ThreadStore(db)
    thread = await threads.create("Chats", project="ml")
    entry = {"project": "ml", "game": "Workshop", "root": "."}
    bus = EventBus(db)
    await bus.start()
    try:
        task = await start_chat(config, TaskManager(config, bus, db), threads, _publish,
                                entry, thread.id, ChatMessage(text="Make the guide wave"),
                                created_by="ada@gmail.com")
    finally:
        await bus.stop()
    assert task.created_by == "ada@gmail.com"


async def _publish(*_args: Any, **_kwargs: Any) -> None:
    return None

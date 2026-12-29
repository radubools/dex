"""HTTP surface against Postgres: auth, threads, tasks, resume, rerun, assets."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dex.api import create_app
from dex.config import Config
from dex.models import TaskState
from dex.planner import Plan, PlannedTask


@pytest.fixture
def client(config: Config, dsn: str, monkeypatch):
    monkeypatch.setattr("dex.queue.TaskRunner", __import__(
        "tests.conftest", fromlist=["InstantRunner"]).InstantRunner)

    async def fake_plan(message, cfg, existing, model=None, project=None, guide="", survey="", project_files=None, skills=None):
        if "vague" in message:
            return Plan(needs_clarification="Which problem did you mean?")
        return Plan(
            tasks=[
                PlannedTask(title="Two Sum", problem="Two Sum full statement", slug="two-sum"),
                PlannedTask(title="LRU Cache", problem="LRU full statement", slug="lru-cache"),
            ],
            notes="split into two independent problems",
        )

    monkeypatch.setattr("dex.api.plan_from_message", fake_plan)
    guarded = Config(**{**config.__dict__, "token": "secret"})
    try:
        with TestClient(create_app(guarded), headers={"x-dex-token": "secret"}) as c:
            c.config = guarded  # type: ignore[attr-defined]
            c.post("/api/_truncate") if False else None
            yield c
    except RuntimeError as exc:  # no database
        pytest.skip(str(exc))


@pytest.fixture(autouse=True)
def clean(db):
    """Every API test starts from an empty database."""
    yield


def wait_for_terminal(client, task_id: str, timeout: float = 5.0) -> dict:
    """Poll until the task stops running; the runner finishes asynchronously."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = client.get(f"/api/tasks/{task_id}").json()["task"]
        if task["state"] in {"succeeded", "failed", "cancelled"}:
            return task
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never finished (last state {task['state']})")


def test_token_is_required(client):
    assert client.get("/api/health", headers={"x-dex-token": "wrong"}).status_code == 401
    assert client.get("/api/health").status_code == 200


def test_health_reports_the_database(client):
    body = client.get("/api/health").json()
    assert body["ok"] is True
    assert "dex_test" in body["database"]


def test_submit_and_list_a_task(client):
    created = client.post("/api/tasks", json={"problem": "Two Sum", "title": "Two Sum"}).json()["task"]
    assert created["slug"] == "two-sum"
    listed = client.get("/api/tasks").json()["tasks"]
    assert created["id"] in [t["id"] for t in listed]


def test_tasks_survive_a_new_app_instance(client, config):
    """The whole point: a restart must not lose the work."""
    created = client.post("/api/tasks", json={"problem": "Two Sum"}).json()["task"]

    guarded = Config(**{**config.__dict__, "token": "secret"})
    with TestClient(create_app(guarded), headers={"x-dex-token": "secret"}) as second:
        again = second.get(f"/api/tasks/{created['id']}").json()["task"]
        assert again["slug"] == created["slug"]


def test_thread_messages_survive_a_new_app_instance(client, config):
    thread = client.post("/api/threads", json={}).json()["thread"]
    client.post(f"/api/threads/{thread['id']}/messages", json={"text": "two sum and lru"})

    guarded = Config(**{**config.__dict__, "token": "secret"})
    with TestClient(create_app(guarded), headers={"x-dex-token": "secret"}) as second:
        restored = second.get(f"/api/threads/{thread['id']}").json()["thread"]
        assert [m["role"] for m in restored["messages"]] == ["user", "dex"]
        assert restored["messages"][1]["kind"] == "plan"


def test_confirming_a_plan_links_tasks_to_the_thread(client):
    thread = client.post("/api/threads", json={}).json()["thread"]
    plan = client.post(
        f"/api/threads/{thread['id']}/messages", json={"text": "two sum and lru"}
    ).json()["plan"]

    created = client.post(
        "/api/chat/confirm", json={"tasks": plan["tasks"], "thread_id": thread["id"]}
    ).json()["tasks"]
    assert len(created) == 2

    fetched = client.get(f"/api/threads/{thread['id']}").json()
    assert fetched["thread"]["taskIds"] == [t["id"] for t in created]
    assert len(fetched["tasks"]) == 2


def test_a_vague_message_is_escalated_to_pre_planning(client):
    """It used to come straight back as a question in the chat.

    Planning is one stateless call, so a question asked from there reached a
    later call that remembered nothing of it. The question now goes to a
    pre-planning task, which has the guide, can ask with `ask_user`, and
    carries the answer into the plan itself.
    """
    thread = client.post("/api/threads", json={}).json()["thread"]
    body = client.post(
        f"/api/threads/{thread['id']}/messages", json={"text": "something vague"}
    ).json()

    assert body["survey"] == {"queued": True}
    assert body["task"]["scope"] == "survey"
    assert "Which problem" in body["task"]["title"]


def test_resume_is_refused_for_a_task_that_did_not_stop_short(client):
    created = client.post("/api/tasks", json={"problem": "Two Sum"}).json()["task"]
    assert wait_for_terminal(client, created["id"])["state"] == "succeeded"
    # A task that finished has nothing to resume; rerun is the option instead.
    assert client.post(f"/api/tasks/{created['id']}/resume").status_code == 409


class FailingRunner:
    """A run that stops short the way a killed server leaves one."""

    def __init__(self, task, config, bus, store, settings=None):
        self.task, self.store = task, store

    async def run(self) -> None:
        self.task.session_id = "session-abc"
        await self.store.set_session(self.task.id, "session-abc")
        self.task.state = TaskState.FAILED
        await self.store.set_state(
            self.task.id, TaskState.FAILED, error="agent reported an error"
        )


def test_resume_in_place_puts_the_same_task_back_rather_than_forking(client, monkeypatch):
    monkeypatch.setattr("dex.queue.TaskRunner", FailingRunner)
    thread = client.post("/api/threads", json={}).json()["thread"]
    created = client.post(
        "/api/tasks", json={"problem": "Two Sum", "thread_id": thread["id"]}
    ).json()["task"]
    assert wait_for_terminal(client, created["id"])["state"] == "failed"

    body = client.post(f"/api/tasks/{created['id']}/resume?in_place=true").json()

    assert body["task"]["id"] == created["id"]
    assert body["task"]["state"] == "queued"
    # The forking route would have left the thread holding two chips for one
    # piece of work.
    assert client.get(f"/api/threads/{thread['id']}").json()["thread"]["taskIds"] == [created["id"]]


def test_resume_without_in_place_still_forks_a_continuation(client, monkeypatch):
    monkeypatch.setattr("dex.queue.TaskRunner", FailingRunner)
    thread = client.post("/api/threads", json={}).json()["thread"]
    created = client.post(
        "/api/tasks", json={"problem": "Two Sum", "thread_id": thread["id"]}
    ).json()["task"]
    wait_for_terminal(client, created["id"])

    body = client.post(f"/api/tasks/{created['id']}/resume").json()

    assert body["task"]["id"] != created["id"]
    assert body["task"]["parentId"] == created["id"]


def test_rerun_creates_a_second_attempt_in_the_same_thread(client):
    thread = client.post("/api/threads", json={}).json()["thread"]
    created = client.post(
        "/api/tasks", json={"problem": "Two Sum", "thread_id": thread["id"]}
    ).json()["task"]
    wait_for_terminal(client, created["id"])

    again = client.post(f"/api/tasks/{created['id']}/rerun")
    assert again.status_code == 200
    body = again.json()["task"]
    assert body["attempt"] == 2
    assert body["parentId"] == created["id"]
    # The rerun is announced in the thread, so the chat shows it.
    messages = client.get(f"/api/threads/{thread['id']}").json()["thread"]["messages"]
    assert any("Re-running" in m["text"] for m in messages)


def test_unknown_task_and_thread_are_404(client):
    assert client.get("/api/tasks/nope").status_code == 404
    assert client.post("/api/threads/nope/messages", json={"text": "hi"}).status_code == 404


def test_assets_are_confined_to_the_root(client):
    task_dir = client.config.assets_dir / "two-sum"  # type: ignore[attr-defined]
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "solutions.py").write_text("def solve(): ...\n")
    (task_dir / "brute.gif").write_bytes(b"GIF89a\x00")

    assert "def solve" in client.get("/api/assets", params={"path": "two-sum/solutions.py"}).json()["content"]
    raw = client.get("/api/assets/raw", params={"path": "two-sum/brute.gif"})
    assert raw.status_code == 200 and raw.content.startswith(b"GIF89a")

    for path in ["../../pyproject.toml", "/etc/hosts", "two-sum/../../../etc/hosts"]:
        assert client.get("/api/assets", params={"path": path}).status_code in (403, 404)


def test_a_widget_can_write_a_text_file_beside_what_it_opened(client):
    """`PUT /api/assets` is confined exactly as the reads are: inside the root,
    into a directory that already exists, text only."""
    root: Path = client.config.assets_dir  # type: ignore[attr-defined]
    package = root / "traduceri" / "modu-ch01"
    package.mkdir(parents=True, exist_ok=True)

    written = client.put(
        "/api/assets", json={"path": "traduceri/modu-ch01/x.txt", "content": "hi ☃"}
    )
    assert written.status_code == 200, written.text
    assert written.json() == {"ok": True, "bytes": len("hi ☃".encode())}
    assert (package / "x.txt").read_text(encoding="utf-8") == "hi ☃"
    read = client.get("/api/assets", params={"path": "traduceri/modu-ch01/x.txt"}).json()
    assert read["content"] == "hi ☃"
    # Nothing of the atomic write is left behind.
    assert [p.name for p in package.iterdir()] == ["x.txt"]

    # Overwriting replaces the whole file.
    client.put("/api/assets", json={"path": "traduceri/modu-ch01/x.txt", "content": "bye"})
    assert (package / "x.txt").read_text() == "bye"

    # Escaping the root, a parent that does not exist, and the root itself.
    for path in ["../x.txt", "traduceri/modu-ch01/../../../x.txt", "/etc/x.txt"]:
        response = client.put("/api/assets", json={"path": path, "content": "no"})
        assert 400 <= response.status_code < 500, (path, response.status_code)
    missing = client.put(
        "/api/assets", json={"path": "traduceri/no-such-package/x.txt", "content": "no"}
    )
    assert missing.status_code == 404
    assert not (root / "traduceri" / "no-such-package").exists()
    assert client.put("/api/assets", json={"path": "x.txt", "content": "no"}).status_code == 403
    assert not (root / "x.txt").exists()
    # Binary never goes through here.
    binary = client.put("/api/assets", json={"path": "traduceri/modu-ch01/x.gif", "content": "no"})
    assert binary.status_code == 415


def test_newlines_survive_a_widget_save_and_the_read_back(client):
    """An editor's line breaks reach the file exactly as typed, and come back
    the same: LF, CRLF, blank lines and a trailing newline are all kept, so a
    round trip through the viewer rewrites nothing."""
    root: Path = client.config.assets_dir  # type: ignore[attr-defined]
    package = root / "traduceri" / "modu-ch01"
    package.mkdir(parents=True, exist_ok=True)
    text = "line one\nline two\r\n\nparagraph after a blank line\n  indented\ttab\n"

    saved = client.put("/api/assets", json={"path": "traduceri/modu-ch01/x.md", "content": text})
    assert saved.status_code == 200, saved.text
    assert (package / "x.md").read_bytes() == text.encode("utf-8")

    read = client.get("/api/assets", params={"path": "traduceri/modu-ch01/x.md"}).json()
    assert read["content"] == text

    # The same for newlines inside a JSON string, which is what the bitext
    # widget edits: the escape is what travels, and the file keeps it.
    body = '{"ro": "prima\\nlinie\\n"}\n'
    client.put("/api/assets", json={"path": "traduceri/modu-ch01/x.json", "content": body})
    assert (package / "x.json").read_bytes().decode("utf-8") == body


def test_a_parked_task_reports_what_it_is_waiting_on(client):
    """Rows carry durable state; what the agent is parked on is in the process."""
    import asyncio

    created = client.post("/api/tasks", json={"problem": "Two Sum"}).json()["task"]
    wait_for_terminal(client, created["id"])

    manager = client.app.state.tasks
    stored = client.portal.call(manager.tasks.get, created["id"])  # type: ignore[attr-defined]
    stored.pending = {"question-1": asyncio.Future()}
    manager.live[created["id"]] = stored

    body = client.get(f"/api/tasks/{created['id']}").json()["task"]
    assert body["pending"] == ["question-1"]
    manager.live.pop(created["id"], None)


@pytest.fixture
def ui_client(config, db, monkeypatch):
    """An app whose workspace actually has a built UI to serve."""
    monkeypatch.setattr("dex.queue.TaskRunner", __import__(
        "tests.conftest", fromlist=["InstantRunner"]).InstantRunner)
    dist = config.workspace / "web" / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><title>dex</title>")
    (dist / "assets").mkdir(exist_ok=True)
    (dist / "assets" / "real.js").write_text("// built")
    with TestClient(create_app(config)) as c:
        yield c


def test_a_deep_ui_path_serves_the_app_shell(ui_client):
    """The UI keeps its place in the URL, so a reload asks for a client route.

    Without a fallback `StaticFiles` answers 404 and the reload fails, which is
    exactly the case putting state in the URL is meant to support.
    """
    for path in ("/yoga", "/yoga/threads/abc123"):
        response = ui_client.get(path)
        assert response.status_code == 200, path
        assert "<!doctype html" in response.text.lower(), path


def test_the_app_shell_is_revalidated_on_every_visit(ui_client):
    """Without a Cache-Control a browser may reuse a stale shell and run the
    previous build; the hashed scripts it names can be cached as usual."""
    for path in ("/", "/yoga/threads/abc123"):
        assert ui_client.get(path).headers["cache-control"] == "no-cache", path
    assert "cache-control" not in ui_client.get("/assets/real.js").headers


def test_a_missing_asset_is_still_a_404(ui_client):
    """Only extensionless routes fall back; a broken build must stay obvious."""
    assert ui_client.get("/assets/real.js").status_code == 200
    for path in ("/assets/nope.js", "/assets/nope.css"):
        assert ui_client.get(path).status_code == 404, path


def test_the_api_is_not_shadowed_by_the_fallback(ui_client):
    assert ui_client.get("/api/health").status_code == 200
    assert ui_client.get("/api/definitely-not-a-route").status_code == 404


async def test_removing_a_thread_hides_it_rather_than_destroying_it(client):
    """A mis-tap used to cascade a thread's messages away and orphan its tasks."""
    thread = client.post("/api/threads", json={}).json()["thread"]
    client.post(f"/api/threads/{thread['id']}/messages", json={"text": "something vague"})

    assert client.delete(f"/api/threads/{thread['id']}").json() == {"ok": True}

    # Out of the list, but still readable, with its messages intact.
    listed = [t["id"] for t in client.get("/api/threads").json()["threads"]]
    assert thread["id"] not in listed
    detail = client.get(f"/api/threads/{thread['id']}")
    assert detail.status_code == 200
    assert len(detail.json()["thread"]["messages"]) > 0

    assert client.post(f"/api/threads/{thread['id']}/unhide").json() == {"ok": True}
    assert thread["id"] in [t["id"] for t in client.get("/api/threads").json()["threads"]]


def test_packages_carry_the_tags_from_their_manifests(client):
    project = client.config.assets_dir / "algorithms"
    (project / "two-sum").mkdir(parents=True, exist_ok=True)
    (project / "two-sum" / "manifest.json").write_text(
        '{"tags": ["medium", "arrays", "hash-map"]}', encoding="utf-8"
    )
    (project / "reverse-string").mkdir(parents=True, exist_ok=True)
    (project / "reverse-string" / "manifest.json").write_text(
        '{"tags": ["easy", "strings"]}', encoding="utf-8"
    )

    body = client.get("/api/packages?project=algorithms").json()

    tags = {p["slug"]: p["tags"] for p in body["packages"]}
    assert tags["two-sum"] == ["medium", "arrays", "hash-map"]
    assert tags["reverse-string"] == ["easy", "strings"]
    # Counted across the project, commonest first, so the pills that actually
    # divide the library lead.
    assert {t["name"]: t["count"] for t in body["tags"]}["arrays"] == 1
    assert [t["name"] for t in body["tags"]][0] in {"arrays", "easy", "hash-map", "medium", "strings"}


def test_a_package_names_the_newest_task_that_made_it(client):
    """The Library's Activity tab opens, and continues, the run behind a package.

    That is the newest task writing into it: a later change to the package is
    its own task with `updates` set, and a follow-up should continue that one,
    not the first attempt.
    """
    project = client.config.assets_dir / "algorithms"
    (project / "two-sum").mkdir(parents=True, exist_ok=True)
    (project / "orphan").mkdir(parents=True, exist_ok=True)
    first = client.post(
        "/api/tasks", json={"problem": "Two Sum", "slug": "two-sum", "project": "algorithms"}
    ).json()["task"]
    change = client.post(
        "/api/tasks",
        json={"problem": "Faster Two Sum", "updates": "two-sum", "project": "algorithms"},
    ).json()["task"]

    listed = {p["slug"]: p for p in client.get("/api/packages?project=algorithms").json()["packages"]}

    assert first["id"] != change["id"]
    assert listed["two-sum"]["taskId"] == change["id"]
    # Nothing made it that dex still knows of: listed, with no activity.
    assert listed["orphan"]["taskId"] is None


def test_a_package_without_a_usable_manifest_still_lists(client):
    project = client.config.assets_dir / "algorithms"
    (project / "no-manifest").mkdir(parents=True, exist_ok=True)
    (project / "no-manifest" / "solutions.py").write_text("x = 1", encoding="utf-8")
    (project / "bad-manifest").mkdir(parents=True, exist_ok=True)
    (project / "bad-manifest" / "manifest.json").write_text("{ not json", encoding="utf-8")
    (project / "odd-tags").mkdir(parents=True, exist_ok=True)
    (project / "odd-tags" / "manifest.json").write_text(
        '{"tags": {"difficulty": "easy"}}', encoding="utf-8"
    )

    listed = {p["slug"]: p for p in client.get("/api/packages?project=algorithms").json()["packages"]}

    # A package written before tags existed, or one whose manifest is broken,
    # drops out of the filters rather than out of the library.
    assert listed["no-manifest"]["tags"] == []
    assert listed["bad-manifest"]["tags"] == []
    assert listed["odd-tags"]["tags"] == []


def test_a_started_task_records_the_plan_row_it_came_from(client):
    """The slug a task gets is not always the slug the plan asked for.

    `slugify` resolves a collision by appending a suffix, so a plan row for
    `two-sum` can produce `two-sum-2`. Without the planned slug recorded, the
    plan card looked its own row up, found nothing, and offered to run work
    that was already queued.
    """
    thread = client.post("/api/threads", json={}).json()["thread"]
    # Take the slug first, so the plan's choice collides with it.
    client.post("/api/tasks", json={"problem": "Something else", "slug": "two-sum"})

    body = client.post(
        "/api/chat/confirm",
        json={"thread_id": thread["id"],
              "tasks": [{"problem": "Two Sum full statement", "title": "Two Sum", "slug": "two-sum"}]},
    ).json()

    task = body["tasks"][0]
    assert task["slug"] != "two-sum"  # it collided and was suffixed
    assert task["plannedSlug"] == "two-sum"  # but the row it came from is known

    # And it survives a reload, because it is stored on the thread message.
    messages = client.get(f"/api/threads/{thread['id']}").json()["thread"]["messages"]
    started = [m for m in messages if m["kind"] == "tasks"][-1]
    assert started["data"]["tasks"][0]["plannedSlug"] == "two-sum"


def test_a_thread_returns_every_one_of_its_tasks(client):
    """The plan cards judge their rows against these.

    The store's default limit is 200; a thread of 546 delivered its oldest 200,
    so a plan card looked up rows whose tasks the browser had never been sent,
    read them as never started, and offered to run queued work again.
    """
    thread = client.post("/api/threads", json={}).json()["thread"]
    for n in range(205):
        client.post("/api/tasks", json={"problem": f"Problem {n}", "thread_id": thread["id"]})

    body = client.get(f"/api/threads/{thread['id']}").json()

    assert len(body["tasks"]) == 205


def test_health_reports_the_live_limit_not_a_startup_guess(client):
    """It used to report the config value — 3, while 6 workers were running.

    The limit is a setting now, so a number fixed when the process started is
    wrong the moment anyone changes it.
    """
    from dex.config import MAX_WORKERS

    client.put("/api/settings", json={"task_concurrency": 5})

    health = client.get("/api/health").json()

    assert health["concurrency"] == 5
    assert health["maxConcurrency"] == MAX_WORKERS


def test_the_library_lists_the_latest_activity_first(client):
    project = client.config.assets_dir / "algorithms"
    (project / "a-orphan").mkdir(parents=True, exist_ok=True)
    for slug in ("older", "newer"):
        client.post("/api/tasks", json={"problem": slug, "slug": slug, "project": "algorithms"})
        (project / slug).mkdir(parents=True, exist_ok=True)

    listed = client.get("/api/packages?project=algorithms").json()["packages"]
    slugs = [p["slug"] for p in listed]
    assert slugs.index("newer") < slugs.index("older") < slugs.index("a-orphan")
    assert listed[slugs.index("a-orphan")]["lastActivity"] is None


def test_the_ideation_switch_reaches_the_project(client):
    """It has a project in its path, not a task: guarded by a task's id it
    answered 422 before it ran, and the checkbox in Settings silently did
    nothing."""
    response = client.put("/api/projects/algorithms/ideation", json={"enabled": True})

    # Refused by the switch itself: this project does not have the Power skill.
    assert response.status_code == 409
    assert "Power skill" in response.json()["detail"]
    assert client.post("/api/projects/algorithms/ideation", json={}).status_code == 409

    directory = client.config.project_dir("algorithms")
    # Both skills a real project has: the switch arms an ideation run, which
    # starts in the ideation skill's thread.
    (directory / "skills.json").write_text(
        '{"skills": {"power": "abc", "ideation": "abc"}}', encoding="utf-8")

    assert client.put("/api/projects/algorithms/ideation", json={"enabled": True}).json()["enabled"] is True
    assert client.get("/api/projects/algorithms/ideation/status").json()["enabled"] is True
    assert client.put("/api/projects/algorithms/ideation", json={"enabled": False}).json()["enabled"] is False


def test_the_ideation_switch_needs_the_power_skill_and_takes_json(client):
    (client.config.assets_dir / "algorithms").mkdir(parents=True, exist_ok=True)
    assert client.get("/api/projects/algorithms/ideation/status").json()["available"] is False
    response = client.put("/api/projects/algorithms/ideation", json={"enabled": True})
    assert response.status_code == 409 and "Power" in response.json()["detail"]
    doubled = client.put("/api/projects/algorithms/ideation", content='{"enabled": true}',
                         headers={"content-type": "application/json, application/json"})
    assert doubled.status_code == 422


def test_a_plain_package_earns_no_tags(client):
    project = client.config.assets_dir / "algorithms"
    (project / "plain").mkdir(parents=True, exist_ok=True)
    client.post("/api/tasks", json={"problem": "plain", "slug": "plain", "project": "algorithms"})
    listed = {p["slug"]: p for p in client.get("/api/packages?project=algorithms").json()["packages"]}
    assert listed["plain"]["tags"] == [] and listed["plain"]["earnedTags"] == []


def test_a_proposals_files_are_listed(client):
    """Ideas are beside the assets: the listing kept only what was under them."""
    idea = client.config.ideas_dir / "algorithms" / "todo-one"
    idea.mkdir(parents=True)
    (idea / "SPEC.md").write_text("# Spec\n", encoding="utf-8")

    listed = client.get("/api/assets", params={"path": "ideas/algorithms/todo-one", "match": "**/*"}).json()

    assert [e["name"] for e in listed["entries"]] == ["ideas/algorithms/todo-one/SPEC.md"]



def test_actual_sizes_replace_an_estimate_in_a_packages_tags():
    from dex.api import _with_earned
    estimate = ["code-lines:3c", "asset-lines:1a"]
    actual = ["code-lines:2c", "asset-lines:0a"]
    assert _with_earned([*estimate, "todo:done"], ["origin:ideation", *actual]) == ["todo:done", "origin:ideation", *actual]
    assert _with_earned([*estimate, "todo:approved"], ["origin:ideation"]) == [*estimate, "todo:approved", "origin:ideation"]

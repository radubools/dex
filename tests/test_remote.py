"""The dex-remote bridge (remote.py): what it says, and what it does with a request."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from dex.bus import EventBus
from dex.models import Event, TaskState
from dex.queue import TaskManager
from dex.remote import (
    RemoteBridge,
    RemoteConfig,
    field_path,
    from_value,
    scan_files,
    setting_key,
    summarize,
    to_value,
)
from dex.store import SettingsStore, ThreadStore

# ------------------------------------------------------------------ one-liners

#: A task's own package, as the bridge hands it to the translation: paths
#: under it are cut to what tells them apart, as in local dex's Activity.
PKG = "/x/dex/assets/ml/mypkg"


@pytest.mark.parametrize(("name", "data", "line"), [
    ("Read", {"file_path": PKG + "/utils.py"}, "Read utils.py"),
    ("Write", {"file_path": PKG + "/SPEC.md", "content": "secret code"}, "Write SPEC.md"),
    ("Edit", {"file_path": "x/y.ts", "old_string": "a", "new_string": "b"}, "Edit x/y.ts"),
    ("Bash", {"command": "rm -rf /tmp/x", "description": "Clean the scratch dir"}, "Clean the scratch dir"),
    ("Bash", {"command": f"cd {PKG} && FOO=1 .venv/bin/python -m pytest tests -q"}, "Run tests"),
    ("Bash", {"command": "ffmpeg -i a.mp4 -c copy b.mp4"}, "Convert a.mp4 to b.mp4"),
    ("Grep", {"pattern": "password"}, "Search for password"),
    ("mcp__dex__start_task", {"title": "x"}, "Start a task: x"),
])
def test_tool_lines_name_the_step_not_its_content(name, data, line):
    """The line the page gets for one tool call: dex's own translation of the
    step (`steps.step_title`, what local Activity shows) -- a verb and the
    paths it names, never a file's content."""
    assert summarize("tool", {"name": name, "input": data}, None,
                     project="ml", output_dir=PKG) == ("step", line)


def test_summaries_drop_prose_and_dedupe_states():
    assert summarize("text_delta", {"delta": "I think"}) is None
    assert summarize("thinking", {"text": "hmm"}) is None
    assert summarize("diff", {"patch": "+x"}) is None
    assert summarize("task_state", {"state": "running"}) == ("state", "Running")
    assert summarize("task_state", {"state": "running"}, "running") is None
    assert summarize("result", {"summary": "Built the package.\n- a.py"}) == (
        "summary", "Built the package.\n- a.py")
    assert summarize("error", {"message": "boom\nTraceback..."})[0] == "error"
    assert summarize("approval", {"auto": True}) is None
    assert summarize("tool", {"name": "Write", "input": {}, "title": "Write solutions.py"}) == (
        "step", "Write solutions.py")


def test_firestore_values_round_trip():
    value = {"a": 1, "b": [True, None, 2.5, "x"], "c": {"d": "e"}}
    assert from_value(to_value(value)) == value
    assert field_path("projects", "ml-x") == "projects.`ml-x`"
    assert field_path("machines", "mac_studio") == "machines.mac_studio"


def test_scan_skips_hidden_tool_dirs_and_fresh_files(tmp_path: Path):
    (tmp_path / "a.py").write_text("x")
    (tmp_path / ".cues").mkdir()
    (tmp_path / ".cues" / "c.wav").write_text("x")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "a.pyc").write_text("x")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "v.mp4").write_text("xyz")
    old = time.time() - 60
    for p in tmp_path.rglob("*"):
        os.utime(p, (old, old))
    (tmp_path / "fresh.txt").write_text("being written")
    found = scan_files(tmp_path)
    assert sorted(found) == ["a.py", "out/v.mp4"]
    assert found["out/v.mp4"][0] == 3


def test_config_absent_means_no_bridge(tmp_path: Path):
    assert RemoteConfig.load(tmp_path / "nope.json") is None
    (tmp_path / "sa.json").write_text(json.dumps({"type": "service_account", "project_id": "p"}))
    (tmp_path / "remote.json").write_text(json.dumps({"bucket": "b", "credentials": "sa.json"}))
    loaded = RemoteConfig.load(tmp_path / "remote.json")
    assert loaded and loaded.gcp_project == "p" and loaded.topic == "dex-tasks"


# ---------------------------------------------------------------- the bridge


class FakeGoogle:
    """Firestore, Pub/Sub and Storage, in memory."""

    @staticmethod
    def _document(path: str) -> str:
        """The real API rejects a document name that does not end on a
        document: segments alternate collection and document, so a document
        path has an even number of them. The fake must fail like the real
        one, or a wrong path passes the tests and fails in production."""
        if len(path.split("/")) % 2:
            raise ValueError(f"not a document path: {path}")
        return path

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.queue: dict[str, list[dict[str, Any]]] = {}
        self.acked: list[str] = []
        self.nacked: list[str] = []
        self.objects: dict[str, bytes] = {}
        self.fetched: list[str] = []
        self.subscriptions: set[str] = set()
        self.commits: list[list[dict[str, Any]]] = []

    def doc_name(self, path: str) -> str:
        return path

    async def get_doc(self, path: str):
        self._document(path)
        return self.docs.get(path)

    async def delete_doc(self, path: str):
        self._document(path)
        self.docs.pop(path, None)

    def update(self, path, fields, mask=None):
        self._document(path)
        return {"path": path, "fields": fields, "mask": mask}

    async def commit(self, writes):
        for w in writes:
            self._document(w["path"])
        self.commits.append(writes)
        for w in writes:
            doc = self.docs.setdefault(w["path"], {})
            if w["mask"] is None:
                doc.clear()
                doc.update(w["fields"])
                continue
            for path in w["mask"]:
                parts = [p.strip("`") for p in path.split(".")]
                src: Any = w["fields"]
                for part in parts:
                    src = src.get(part) if isinstance(src, dict) else None
                dst = doc
                for part in parts[:-1]:
                    dst = dst.setdefault(part, {})
                if src is None:
                    dst.pop(parts[-1], None)
                else:
                    dst[parts[-1]] = src

    async def ensure_subscription(self, project):
        self.subscriptions.add(project)

    async def pull(self, project, limit=10):
        out, self.queue[project] = self.queue.get(project, [])[:limit], self.queue.get(project, [])[limit:]
        return out

    async def ack(self, project, ack_ids):
        self.acked += ack_ids

    async def nack(self, project, ack_ids):
        self.nacked += ack_ids

    async def upload(self, name, path):
        self.objects[name] = path.read_bytes()

    async def upload_bytes(self, name, data, content_type="application/json"):
        self.objects[name] = data

    async def set_token(self, name, token):
        assert name in self.objects
        return f"https://dl/{name}?token={token}"

    async def delete_object(self, name):
        self.objects.pop(name, None)

    async def close(self):
        pass

    async def list_docs(self, collection):
        return {p.split("/", 1)[1]: d for p, d in self.docs.items() if p.startswith(collection + "/") and p.count("/") == 1}

    async def topic_publishers(self, emails):
        self.publishers = set(emails)
        return []

    async def download(self, name, limit=None):
        self.fetched.append(name)
        return self.objects.get(name, b"")

    def request(self, slug: str, rid: str, token: str = "", **body: Any) -> None:
        data = json.dumps({"requestId": rid, "idToken": token, **body})
        self.queue.setdefault(slug, []).append({
            "ackId": f"ack-{rid}",
            "message": {"data": base64.b64encode(data.encode()).decode(), "attributes": {"project": slug},
                        "publishTime": "2026-11-27T10:00:00.123456789Z"},
        })


class FakeVerifier:
    """Token "<email>|<uid>" is valid; anything else is not."""

    async def verify(self, token: str, at: float):
        if "|" not in token:
            raise ValueError("no sign-in token")
        email, uid = token.split("|")
        return {"email": email, "email_verified": True, "user_id": uid, "sub": uid}


def _authorise(google, email: str, role: str, *projects: str) -> None:
    """A users/<email> document, as the operator writes it in the Firebase console."""
    google.docs[f"users/{email}"] = {"role": role, "projects": {p: True for p in projects}}


@pytest.fixture
async def bridge(db, config):
    await db.pool.execute("DELETE FROM remote_tasks")
    await db.pool.execute("INSERT INTO projects (slug, name) VALUES ('ml', 'Machine learning')")
    bus = EventBus(db)
    manager = TaskManager(config, bus, db)  # not started: nothing runs
    google = FakeGoogle()
    made = RemoteBridge(config, db, manager, ThreadStore(db),
                        remote=RemoteConfig("p", "b", "dex-tasks", {}), google=google)  # type: ignore[arg-type]
    made.verifier = FakeVerifier()
    await SettingsStore(db).set(setting_key("ml"), True)
    yield made, google, manager, bus
    await bus.stop()


async def test_projects_and_publishers_follow_the_firebase_user_list(bridge, db):
    made, google, *_ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    _authorise(google, "boss@x.com", "admin")
    _authorise(google, "knocking@x.com", "pending")
    await made.sync_access(await made.enabled_projects())
    assert google.publishers == {"op@x.com", "boss@x.com"}
    assert google.docs["projects/ml"]["name"] == "Machine learning"
    assert made.status.machine in google.docs["projects/ml"]["machines"]
    assert google.subscriptions == {"ml"}

    # A project on the page that no machine serves yet gets its subscription
    # too, so what is sent to it waits for a machine instead of being dropped.
    google.docs["projects/romans"] = {"slug": "romans", "name": "Romans"}
    google.docs["projects/Bad Slug!"] = {"name": "typed by hand"}
    await made.sync_access(await made.enabled_projects())
    assert google.subscriptions == {"ml", "romans"}

    # Switched off: this machine is taken off the project.
    await SettingsStore(db).set(setting_key("ml"), False)
    await made.sync_access(await made.enabled_projects())
    assert google.docs["projects/ml"].get("machines") == {}


def test_who_is_allowed():
    allows = RemoteBridge.allows
    assert allows({"role": "admin"}, "ml")
    assert allows({"role": "user", "projects": {"ml": True}}, "ml")
    assert not allows({"role": "user", "projects": {"ml": True}}, "other")
    assert not allows({"role": "pending", "projects": {"ml": True}}, "ml")
    assert not allows(None, "ml")


async def test_a_request_becomes_one_local_task_and_is_acked(bridge, db):
    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    google.request("ml", "req-0001", token="op@x.com|u1", title="Plot it", problem="Plot the loss curve")
    await made.poll("ml")
    assert google.acked == ["ack-req-0001"]
    row = await db.pool.fetchrow("SELECT task_id, email FROM remote_tasks")
    task = await manager.tasks.get(row["task_id"])
    assert task.project == "ml" and task.title == "Plot it" and task.state is TaskState.QUEUED
    # The sender's email is who the task is attributed to, as a local
    # sign-in's username is — the runner passes it on to the run.
    assert task.created_by == "op@x.com"
    assert google.docs["projects/ml/requests/req-0001"]["status"] == "accepted"
    assert google.docs[f"projects/ml/tasks/{task.id}"]["email"] == "op@x.com"

    # Redelivered: acked again, no second task.
    google.request("ml", "req-0001", token="op@x.com|u1", title="Plot it", problem="again")
    await made.poll("ml")
    assert await db.pool.fetchval("SELECT count(*) FROM tasks WHERE project = 'ml'") == 1


async def test_a_long_mirror_pass_does_not_hold_up_new_requests(bridge, db, monkeypatch):
    made, google, *_ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    made._last_access = time.monotonic()  # no access sync in this test
    release = asyncio.Event()
    passes = 0

    async def slow_mirror_all():
        nonlocal passes
        passes += 1
        await release.wait()

    monkeypatch.setattr(made, "mirror_all", slow_mirror_all)
    await made.tick()
    await asyncio.sleep(0)
    assert passes == 1
    # The first pass is still writing; a request sent now is pulled anyway,
    # and no second pass starts over the first.
    google.request("ml", "req-0002", token="op@x.com|u1", title="Plot it", problem="Plot")
    await made.tick()
    await asyncio.sleep(0)
    assert google.docs["projects/ml/requests/req-0002"]["status"] == "accepted"
    assert passes == 1
    release.set()
    await made._mirroring
    await made.tick()
    await asyncio.sleep(0)
    assert passes == 2
    await made.stop()


async def test_a_request_from_someone_without_a_grant_is_rejected(bridge, db):
    made, google, *_ = bridge
    _authorise(google, "other@x.com", "user", "algorithms")
    google.request("ml", "req-0002", token="other@x.com|u2", title="x", problem="y")
    await made.poll("ml")
    assert google.acked == ["ack-req-0002"]
    assert google.docs["projects/ml/requests/req-0002"]["status"] == "rejected"
    assert await db.pool.fetchval("SELECT count(*) FROM tasks WHERE project = 'ml'") == 0


async def test_mirror_sends_one_liners_and_files(bridge, db, config):
    made, google, manager, bus = bridge
    _authorise(google, "op@x.com", "admin")
    google.request("ml", "req-0003", token="op@x.com|u1", title="Fit", problem="Fit a model")
    await made.poll("ml")
    task_id = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    task = await manager.tasks.get(task_id)

    await bus.start()
    for type_, data in [
        ("task_state", {"state": "running"}),
        ("thinking_delta", {"delta": "secret reasoning"}),
        ("tool", {"name": "Bash", "input": {"command": "python -m pytest -q"}}),
        ("text", {"text": "a long explanation"}),
        ("question", {"id": "q1", "question": "Which loss?", "options": ["mse", "mae"]}),
        ("question_answered", {"id": "q1", "answer": "mse"}),
        ("result", {"summary": "Fitted the model."}),
        ("task_state", {"state": "succeeded"}),
    ]:
        bus.publish(Event(type=type_, data=data, task_id=task_id, project="ml"))
    await bus.stop()
    await manager.tasks.set_state(task_id, TaskState.SUCCEEDED)

    out = task.output_dir(config.assets_dir)
    (out / "plots").mkdir(parents=True)
    (out / "plots" / "loss.png").write_bytes(b"png")
    old = time.time() - 60
    os.utime(out / "plots" / "loss.png", (old, old))

    await made.mirror_all()
    doc = google.docs[f"projects/ml/tasks/{task_id}"]
    events = sorted((p, d) for p, d in google.docs.items() if p.startswith(f"projects/ml/tasks/{task_id}/events/"))
    assert [d["text"] for _, d in events] == ["Running", "Run tests", "Asked: Which loss?", "Answered: mse",
                                              "Fitted the model.", "Succeeded"]
    assert doc["state"] == "succeeded" and doc["summary"] == "Fitted the model."
    assert doc.get("question") is None
    [entry] = doc["files"]
    assert {k: v for k, v in entry.items() if k != "url"} == {
        "path": "plots/loss.png", "size": 3, "available": True,
        "object": f"projects/ml/tasks/{task_id}/files/plots/loss.png"}
    assert entry["url"].startswith(f"https://dl/projects/ml/tasks/{task_id}/files/plots/loss.png?token=")
    assert google.objects[f"projects/ml/tasks/{task_id}/files/plots/loss.png"] == b"png"
    assert await db.pool.fetchval("SELECT done FROM remote_tasks") is True

    # Nothing new: nothing written.
    before = len(google.commits)
    await made.mirror_all()
    assert len(google.commits) == before


async def test_files_carry_what_the_viewers_need(bridge, db, config, monkeypatch):
    from dex import widgets

    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "admin")
    google.request("ml", "req-0013", token="op@x.com|u1", title="Pose", problem="Make a pose")
    await made.poll("ml")
    task_id = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    task = await manager.tasks.get(task_id)
    out = task.output_dir(config.assets_dir)
    (out / "poses").mkdir(parents=True)
    (out / "poses" / "warrior.json").write_text('{"landmarks": []}')
    (out / "scores.csv").write_text("name,score\nwarrior,9\ntree,7\n")
    (out / "notes.json").write_text('{"not": "a table"}')
    old = time.time() - 60
    for f in out.rglob("*"):
        os.utime(f, (old, old))

    bundle = config.workspace / "bundle.js"
    bundle.write_text("export function mount() {}")
    widget = widgets.Widget(name="pose-viewer", title="Pose", skill="yoga-pose", skill_version="abc123",
                            version="17", built=True)
    asked: list[list[str]] = []

    def resolve_many(assets_dir, workspace, paths):
        asked.append(paths)
        return {p: widget for p in paths if p.endswith("/poses/warrior.json")}

    monkeypatch.setattr(widgets, "resolve_many", resolve_many)
    monkeypatch.setattr(widgets, "bundle_path", lambda *a: bundle)

    await made.mirror_all()
    files = {f["path"]: f for f in google.docs[f"projects/ml/tasks/{task_id}"]["files"]}
    base = out.relative_to(config.assets_dir).as_posix()
    assert sorted(asked[0]) == [f"{base}/notes.json", f"{base}/poses/warrior.json", f"{base}/scores.csv"]
    bundle_object = "projects/ml/widgets/yoga-pose/abc123/pose-viewer/17.js"
    assert files["poses/warrior.json"]["widget"]["name"] == "pose-viewer"
    assert files["poses/warrior.json"]["widget"]["url"].startswith(f"https://dl/{bundle_object}?token=")
    assert google.objects[bundle_object] == b"export function mount() {}"
    table = json.loads(google.objects[f"projects/ml/tasks/{task_id}/view/scores.csv.table.json"])
    assert table["pages"][""] == {"columns": ["name", "score"], "rows": [["warrior", "9"], ["tree", "7"]], "total": 2}
    assert files["scores.csv"]["table"].startswith("https://dl/")
    assert "table" not in files["notes.json"] and "widget" not in files["scores.csv"]

    # A second package of the same project reuses the uploaded bundle.
    uploads = len([o for o in google.objects if o.endswith(".js")])
    (out / "poses" / "tree.json").write_text("{}")
    os.utime(out / "poses" / "tree.json", (old, old))
    monkeypatch.setattr(widgets, "resolve_many", lambda a, w, paths: {p: widget for p in paths})
    await made.mirror_all()
    files = {f["path"]: f for f in google.docs[f"projects/ml/tasks/{task_id}"]["files"]}
    assert files["poses/tree.json"]["widget"]["url"] == files["poses/warrior.json"]["widget"]["url"]
    assert len([o for o in google.objects if o.endswith(".js")]) == uploads


async def test_the_token_not_the_body_says_who_sent_it(bridge, db):
    made, google, *_ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    # Claims to be the operator, but carries no valid token.
    google.request("ml", "req-0004", token="", email="op@x.com", title="x", problem="y")
    # Someone without a grant, naming the operator in the body.
    google.request("ml", "req-0005", token="mallory@x.com|u9", email="op@x.com", title="x", problem="y")
    await made.poll("ml")
    assert google.docs["projects/ml/requests/req-0004"]["status"] == "rejected"
    assert google.docs["projects/ml/requests/req-0005"]["status"] == "rejected"
    assert google.docs["projects/ml/requests/req-0005"]["email"] == "mallory@x.com"
    assert await db.pool.fetchval("SELECT count(*) FROM remote_tasks") == 0


def _sha(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


async def test_attachment_ids_are_fetched_from_the_senders_own_area_only(bridge, db, config):
    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    data, secret = b"a,b\n1,2\n", b"secret"
    google.objects[f"projects/ml/attachments/u1/{_sha(data)}"] = data
    google.objects[f"projects/ml/attachments/u2/{_sha(secret)}"] = secret
    google.request("ml", "req-0006", token="op@x.com|u1", title="Read", problem="Summarise the data",
                   attachments=[{"id": _sha(data), "name": "data.csv", "size": len(data)}])
    google.request("ml", "req-0007", token="op@x.com|u1", title="Peek", problem="Read theirs",
                   attachments=[{"id": _sha(secret), "name": "secret.csv", "size": len(secret)}])
    await made.poll("ml")
    task = await manager.tasks.get(await db.pool.fetchval("SELECT task_id FROM remote_tasks"))
    stored = config.project_datasets("ml") / "remote" / "attachments" / _sha(data) / "data.csv"
    assert stored.read_bytes() == data and str(stored) in task.problem
    # Someone else's attachment is not in this sender's area: refused, nothing runs.
    assert google.docs["projects/ml/requests/req-0007"]["status"] == "rejected"
    assert "secret.csv" in google.docs["projects/ml/requests/req-0007"]["reason"]
    assert await db.pool.fetchval("SELECT count(*) FROM remote_tasks") == 1
    doc = google.docs[f"projects/ml/tasks/{task.id}"]
    assert doc["attachments"] == [{"id": _sha(data), "name": "data.csv", "size": len(data)}]


async def test_attachments_are_looked_up_locally_before_downloading(bridge, db, config):
    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    data = b"%PDF-1.7 the contract\n"
    local = config.project_datasets("ml") / "contracts" / "contract.pdf"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(data)
    (local.parent / "other.pdf").write_bytes(b"x" * len(data))  # same size, different bytes
    google.request("ml", "req-0008", token="op@x.com|u1", title="Read", problem="Translate it",
                   attachments=[{"id": _sha(data), "name": "renamed.pdf", "size": len(data)}])
    await made.poll("ml")
    task = await manager.tasks.get(await db.pool.fetchval("SELECT task_id FROM remote_tasks"))
    assert str(local) in task.problem
    assert google.fetched == []


async def test_a_downloaded_attachment_is_reused_and_checked(bridge, db, config):
    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    data = b"rows\n"
    google.objects[f"projects/ml/attachments/u1/{_sha(data)}"] = data
    bogus = "0" * 64
    google.objects[f"projects/ml/attachments/u1/{bogus}"] = b"not what the id says"
    item = {"id": _sha(data), "name": "rows.txt", "size": len(data)}
    google.request("ml", "req-0009", token="op@x.com|u1", title="One", problem="First", attachments=[item])
    google.request("ml", "req-0010", token="op@x.com|u1", title="Two", problem="Second", attachments=[item])
    google.request("ml", "req-0011", token="op@x.com|u1", title="Bad", problem="Third",
                   attachments=[{"id": bogus, "name": "bad.txt", "size": 20}])
    google.request("ml", "req-0012", token="op@x.com|u1", title="Odd", problem="Fourth",
                   attachments=[{"id": "../../etc/passwd", "name": "x"}])
    await made.poll("ml")
    assert google.fetched.count(f"projects/ml/attachments/u1/{_sha(data)}") == 1
    assert made.status.downloaded == 1
    assert google.docs["projects/ml/requests/req-0011"]["status"] == "rejected"
    assert "does not match" in google.docs["projects/ml/requests/req-0011"]["reason"]
    assert google.docs["projects/ml/requests/req-0012"]["status"] == "rejected"
    assert await db.pool.fetchval("SELECT count(*) FROM remote_tasks") == 2


async def test_token_verifier_checks_signature_audience_and_time():
    import httpx
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.x509.oid import NameOID
    import datetime as dt

    from dex.remote import TokenVerifier, _b64url

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "t")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + dt.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"k1": pem})))

    def token(**claims):
        base = {"aud": "p", "iss": "https://securetoken.google.com/p", "email": "a@x.com",
                "email_verified": True, "iat": 1000, "exp": 4600, **claims}
        signing = f"{_b64url(json.dumps({'alg': 'RS256', 'kid': 'k1'}).encode())}.{_b64url(json.dumps(base).encode())}"
        return f"{signing}.{_b64url(key.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256()))}"

    verifier = TokenVerifier("p", http)
    assert (await verifier.verify(token(), at=2000))["email"] == "a@x.com"
    for bad, at in [(token(aud="other"), 2000), (token(), 9000), (token(email_verified=False), 2000),
                    (token()[:-4] + "AAAA", 2000)]:
        with pytest.raises(ValueError):
            await verifier.verify(bad, at=at)


async def test_an_open_question_is_mirrored_and_answered_from_the_page(bridge, db):
    made, google, manager, bus = bridge
    _authorise(google, "op@x.com", "user", "ml")
    _authorise(google, "other@x.com", "user", "algorithms")
    google.request("ml", "req-0007", token="op@x.com|u1", title="Ask", problem="Ask me something")
    await made.poll("ml")
    task_id = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    await bus.start()
    bus.publish(Event(type="question", data={"id": "q9", "question": "Indices or values?",
                                             "options": ["indices", "values"]}, task_id=task_id, project="ml"))
    await bus.stop()
    await made.mirror_all()
    assert google.docs[f"projects/ml/tasks/{task_id}"]["question"] == {
        "id": "q9", "text": "Indices or values?", "options": ["indices", "values"]}

    answered = []
    manager.answer = lambda tid, qid, value: answered.append((tid, qid, value)) or True

    def answer(rid, token, **body):
        data = json.dumps({"kind": "answer", "taskId": task_id, "questionId": "q9", "idToken": token, **body})
        google.queue.setdefault("ml", []).append({"ackId": f"ack-{rid}", "message": {
            "data": base64.b64encode(data.encode()).decode(), "publishTime": "2026-11-27T10:00:00Z"}})

    answer("a1", "other@x.com|u2", answer="values")   # not authorised for ml
    answer("a2", "", answer="values")                 # no token
    answer("a3", "op@x.com|u1", answer="indices")
    await made.poll("ml")
    assert answered == [(task_id, "q9", "indices")]
    assert set(google.acked) >= {"ack-a1", "ack-a2", "ack-a3"}


async def test_a_follow_up_continues_the_same_task(bridge, db, config):
    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    google.request("ml", "req-0020", token="op@x.com|u1", title="Fit", problem="Fit a model")
    await made.poll("ml")
    root = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    await manager.tasks.set_state(root, TaskState.SUCCEEDED)
    data = b"more rows\n"
    google.objects[f"projects/ml/attachments/u1/{_sha(data)}"] = data

    def followup(rid, token, text, **body):
        payload = json.dumps({"kind": "followup", "taskId": root, "text": text, "idToken": token, **body})
        google.queue.setdefault("ml", []).append({"ackId": f"ack-{rid}", "message": {
            "data": base64.b64encode(payload.encode()).decode(), "publishTime": "2026-11-27T10:00:00Z"}})

    followup("f1", "op@x.com|u1", "Now try a smaller learning rate",
             attachments=[{"id": _sha(data), "name": "more.csv", "size": len(data)}])
    followup("f3", "other@x.com|u2", "Delete everything")               # not authorised
    await made.poll("ml")

    attempts = await db.pool.fetch("SELECT id, problem FROM tasks WHERE parent_id = $1", root)
    assert len(attempts) == 1
    assert "Now try a smaller learning rate" in attempts[0]["problem"]
    assert "more.csv" in attempts[0]["problem"] and "Delete everything" not in attempts[0]["problem"]
    lines = sorted((d["seq"], d["kind"], d["text"]) for p, d in google.docs.items()
                   if p.startswith(f"projects/ml/tasks/{root}/events/"))
    assert lines[0][0] < lines[1][0]
    assert [(kind, text) for _, kind, text in lines] == [
        ("followup", "Follow-up from op: Now try a smaller learning rate (attached: more.csv)"),
        ("error", "A follow-up was refused: its sender is not authorised for this project."),
    ]
    assert set(google.acked) >= {"ack-f1", "ack-f3"}

    # The mirror follows the new attempt under the same remote task.
    await made.mirror_all()
    doc = google.docs[f"projects/ml/tasks/{root}"]
    assert doc["attempts"] == 2 and doc["state"] == "queued"


async def test_stop_cancels_the_task_and_others_go_back_to_the_queue(bridge, db):
    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    google.request("ml", "req-0030", token="op@x.com|u1", title="Fit", problem="Fit a model")
    await made.poll("ml")
    root = await db.pool.fetchval("SELECT task_id FROM remote_tasks")

    def send(rid, token, kind, task_id, **body):
        payload = json.dumps({"kind": kind, "taskId": task_id, "idToken": token, **body})
        google.queue.setdefault("ml", []).append({"ackId": f"ack-{rid}", "message": {
            "data": base64.b64encode(payload.encode()).decode(), "publishTime": "2026-11-27T10:00:00Z"}})

    send("s1", "other@x.com|u2", "stop", root)             # not authorised
    send("s2", "op@x.com|u1", "stop", "elsewhere01")       # a task another machine accepted
    send("s3", "op@x.com|u1", "followup", "elsewhere01", text="more")
    send("s4", "op@x.com|u1", "answer", "elsewhere01", questionId="q1", answer="yes")
    send("s5", "op@x.com|u1", "stop", root)
    send("s6", "op@x.com|u1", "stop", root)                # again: already finished
    await made.poll("ml")

    assert (await manager.tasks.get(root)).state is TaskState.CANCELLED
    assert google.nacked == ["ack-s2", "ack-s3", "ack-s4"]
    assert {"ack-s1", "ack-s5", "ack-s6"} <= set(google.acked) and "ack-s2" not in google.acked
    lines = sorted((d["seq"], d["kind"], d["text"]) for p, d in google.docs.items()
                   if p.startswith(f"projects/ml/tasks/{root}/events/"))
    assert [(k, t) for _, k, t in lines] == [
        ("error", "A stop was refused: its sender is not authorised for this project."),
        ("stop", "Stopped by op"),
        ("stop", "op asked to stop it, but it had already finished"),
    ]


# ------------------------------------------------- task graphs and game chats

def _send(google, rid, token, kind, task_id, **body):
    payload = json.dumps({"kind": kind, "taskId": task_id, "idToken": token, **body})
    google.queue.setdefault("ml", []).append({"ackId": f"ack-{rid}", "message": {
        "data": base64.b64encode(payload.encode()).decode(), "publishTime": "2026-11-27T10:00:00Z"}})


async def _family(made, google, manager, db):
    """A remote root that started a child (two attempts, the second asking a
    question), which started a grandchild; and an unrelated task."""
    from dex.models import Task

    _authorise(google, "op@x.com", "user", "ml")
    google.request("ml", "req-0040", token="op@x.com|u1", title="Build", problem="Build the lesson")
    await made.poll("ml")
    root = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    child = await manager.tasks.create(Task(problem="a model", title="Model", slug="model-x", project="ml",
                                            state=TaskState.SUCCEEDED))
    child2 = await manager.tasks.create(Task(problem="again", title="Model", slug="model-x-2", project="ml",
                                             attempt=2, parent_id=child.id, state=TaskState.AWAITING_INPUT))
    grand = await manager.tasks.create(Task(problem="a texture", title="Texture", slug="tex-x", project="ml"))
    stranger = await manager.tasks.create(Task(problem="other", title="Other", slug="other", project="ml"))
    for a, b in [(root, child.id), (child2.id, grand.id)]:
        await db.pool.execute("INSERT INTO task_deps (task_id, depends_on, kind) VALUES ($1, $2, 'started')", a, b)
    return root, child, child2, grand, stranger


async def test_the_tasks_under_a_remote_task_are_mirrored_as_a_graph(bridge, db):
    made, google, manager, bus = bridge
    root, child, child2, grand, stranger = await _family(made, google, manager, db)
    await bus.start()
    bus.publish(Event(type="question", data={"id": "q1", "question": "Which mesh?", "options": ["low", "high"]},
                      task_id=child2.id, project="ml"))
    bus.publish(Event(type="tool", data={"name": "Write", "input": {"file_path": "/x/tex.png"}},
                      task_id=grand.id, project="ml"))
    await bus.stop()
    await made.mirror_all()

    doc = google.docs[f"projects/ml/tasks/{root}"]
    nodes = {n["id"]: n for n in doc["graph"]["nodes"]}
    assert set(nodes) == {root, child.id, child2.id, grand.id}
    assert stranger.id not in nodes
    assert nodes[child2.id]["chain"] == child.id and nodes[child2.id]["question"] is True
    assert {(e["from"], e["to"], e["kind"]) for e in doc["graph"]["edges"]} == {
        (root, child.id, "started"), (child.id, child2.id, "attempt"), (child2.id, grand.id, "started")}
    assert doc["subtasks"] == [child.id, grand.id]

    sub = google.docs[f"projects/ml/tasks/{root}/subtasks/{child.id}"]
    assert sub["parent"] == root and sub["attempts"] == 2 and sub["state"] == "awaiting_input"
    assert sub["question"] == {"id": "q1", "text": "Which mesh?", "options": ["low", "high"]}
    assert google.docs[f"projects/ml/tasks/{root}/subtasks/{grand.id}"]["parent"] == child.id
    steps = [d["text"] for p, d in google.docs.items() if p.startswith(f"projects/ml/tasks/{root}/subtasks/{grand.id}/events/")]
    assert len(steps) == 1 and "tex.png" in steps[0]

    # Nothing changed: the graph is not written again.
    before = sum(1 for c in google.commits for w in c if "graph" in (w["mask"] or []))
    await made.mirror_all()
    assert sum(1 for c in google.commits for w in c if "graph" in (w["mask"] or [])) == before


async def test_the_graph_shows_the_final_states_once_everything_finished(bridge, db):
    made, google, manager, _ = bridge
    root, child, child2, grand, _ = await _family(made, google, manager, db)
    await made.mirror_all()
    ids = [root, child.id, child2.id, grand.id]
    # Everything finishes between two passes, the root last: the pass that sees
    # the root finished still writes its final state into the graph.
    await db.pool.execute("UPDATE tasks SET state = 'succeeded' WHERE id = ANY($1::text[])", ids)
    for _ in range(3):
        await made.mirror_all()
    nodes = {n["id"]: n["state"] for n in google.docs[f"projects/ml/tasks/{root}"]["graph"]["nodes"]}
    assert nodes == {i: "succeeded" for i in ids}
    assert await db.pool.fetchval("SELECT graph_settled FROM remote_tasks WHERE task_id = $1", root) is True
    # Settled: further passes write nothing.
    before = len(google.commits)
    await made.mirror_all()
    assert len(google.commits) == before


async def _settle_all(made, db, ids):
    """Finish every task in the family and mirror until the row settles."""
    await db.pool.execute("UPDATE tasks SET state = 'succeeded' WHERE id = ANY($1::text[])", ids)
    for _ in range(3):
        await made.mirror_all()


async def test_a_settled_remote_task_is_not_polled_again(bridge, db):
    made, google, manager, _ = bridge
    root, child, child2, grand, _ = await _family(made, google, manager, db)
    await _settle_all(made, db, [root, child.id, child2.id, grand.id])
    assert await db.pool.fetchval("SELECT settled FROM remote_tasks WHERE task_id = $1", root) is True

    # The mirror pass does not even look at a settled row: no chain query, no
    # events query, no subtask lookup — the row is filtered out of the query.
    seen = []
    real = made.mirror

    async def spy(row):
        seen.append(row["task_id"])
        await real(row)

    made.mirror = spy
    await made.mirror_all()
    assert seen == []


async def test_a_new_attempt_under_a_settled_task_reopens_it(bridge, db):
    from dex.models import Task

    made, google, manager, _ = bridge
    root, child, child2, grand, _ = await _family(made, google, manager, db)
    await _settle_all(made, db, [root, child.id, child2.id, grand.id])
    assert await db.pool.fetchval("SELECT settled FROM remote_tasks WHERE task_id = $1", root) is True

    # A follow-up attempt under the root re-opens it (the walk up finds the
    # root through parent_id)…
    await manager.tasks.create(Task(problem="more", title="Build", slug="build-2", project="ml",
                                    attempt=2, parent_id=root))
    assert await db.pool.fetchval("SELECT settled FROM remote_tasks WHERE task_id = $1", root) is False
    # …and one under a subtask does too, through the `started` edge that ties
    # the subtask's chain to the root's.
    await manager.tasks.create(Task(problem="darker", title="Texture", slug="tex-x-2", project="ml",
                                    attempt=2, parent_id=grand.id))
    assert await db.pool.fetchval("SELECT settled FROM remote_tasks WHERE task_id = $1", root) is False

    # And the mirror follows the new attempt under the same remote task.
    await made.mirror_all()
    doc = google.docs[f"projects/ml/tasks/{root}"]
    assert doc["state"] == "queued" and doc["attempts"] == 2


async def test_a_settled_task_is_not_settled_away_while_a_follow_up_lands(bridge, db):
    """The settle must not overwrite an un-settle that happened mid-pass.

    A follow-up creating an attempt between the pass reading the chain and
    the pass marking the row settled re-opened the row already; the settle
    then has to see the new task under the tree and leave the row alone."""
    made, google, manager, _ = bridge
    root, child, child2, grand, _ = await _family(made, google, manager, db)
    await _settle_all(made, db, [root, child.id, child2.id, grand.id])
    assert await db.pool.fetchval("SELECT settled FROM remote_tasks WHERE task_id = $1", root) is True

    # Re-open it, then mirror: mid-pass, a follow-up attempt lands under the
    # root after the chain was read — exactly the window the settle guards.
    await db.pool.execute("UPDATE remote_tasks SET settled = false WHERE task_id = $1", root)
    real_chain = made.chain
    landed = []

    async def chain_with_late_attempt(task_id):
        result = await real_chain(task_id)
        if task_id == root and not landed:
            landed.append(True)
            await manager.tasks.create(Task(problem="more", title="Build", slug="build-3", project="ml",
                                            attempt=3, parent_id=root))
        return result

    made.chain = chain_with_late_attempt
    await made.mirror_all()
    made.chain = real_chain
    # The settle saw the new attempt and left the row open for the next pass.
    assert await db.pool.fetchval("SELECT settled FROM remote_tasks WHERE task_id = $1", root) is False


async def test_answers_follow_ups_and_stops_reach_a_subtask(bridge, db):
    made, google, manager, _ = bridge
    root, child, child2, grand, stranger = await _family(made, google, manager, db)
    await made.mirror_all()
    answered = []
    manager.answer = lambda tid, qid, value: answered.append((tid, qid, value)) or True

    _send(google, "a1", "op@x.com|u1", "answer", root, subtaskId=child.id, questionId="q1", answer="high")
    _send(google, "a2", "op@x.com|u1", "answer", root, subtaskId=stranger.id, questionId="q1", answer="x")
    _send(google, "f1", "op@x.com|u1", "followup", root, subtaskId=grand.id, text="Make it darker")
    _send(google, "s1", "op@x.com|u1", "stop", root, subtaskId=stranger.id)
    await made.poll("ml")

    assert answered == [(child2.id, "q1", "high")]          # the subtask's latest attempt, not the stranger
    lines = [(d["kind"], d["text"]) for p, d in google.docs.items()
             if p.startswith(f"projects/ml/tasks/{root}/subtasks/{grand.id}/events/")]
    assert ("followup", "Follow-up from op: Make it darker") in lines
    assert (await manager.tasks.get(stranger.id)).state is TaskState.QUEUED   # not under the root: untouched
    assert {"ack-a1", "ack-a2", "ack-f1", "ack-s1"} <= set(google.acked)


async def test_a_game_chat_message_becomes_a_chat_task(bridge, db, tmp_path, monkeypatch):
    made, google, manager, bus = bridge
    game = tmp_path / "games" / "workshop"
    game.mkdir(parents=True)
    (game / "dex-assets.json").write_text(json.dumps({"project": "ml", "include": ["*"]}))
    monkeypatch.setenv("DEX_GAMES_DIR", str(tmp_path / "games"))
    _authorise(google, "op@x.com", "user", "ml")

    payload = json.dumps({"kind": "chat", "requestId": "chat-0001", "text": "Make the guide wave",
                          "context": {"view": "lab", "e2e": False}, "idToken": "op@x.com|u1"})
    google.queue.setdefault("ml", []).append({"ackId": "ack-c1", "message": {
        "data": base64.b64encode(payload.encode()).decode(), "publishTime": "2026-11-27T10:00:00Z"}})
    await made.poll("ml")

    assert google.docs["projects/ml/requests/chat-0001"]["status"] == "accepted"
    task = await manager.tasks.get(google.docs["projects/ml/requests/chat-0001"]["taskId"])
    assert task.is_chat and "Make the guide wave" in task.problem
    assert task.created_by == "op@x.com"
    thread = await ThreadStore(db).get(task.thread_id)
    assert thread.title == "Chats" and thread.project == "ml"
    doc = google.docs[f"projects/ml/tasks/{task.id}"]
    assert doc["kind"] == "chat"

    # A chat mirrors what its agent says, without the hidden context.
    await bus.start()
    bus.publish(Event(type="text", data={"text": "Waving now.<dex-context>secret</dex-context>"},
                      task_id=task.id, project="ml"))
    await bus.stop()
    await made.mirror_all()
    says = [d["text"] for p, d in google.docs.items()
            if p.startswith(f"projects/ml/tasks/{task.id}/events/") and d["kind"] == "say"]
    assert says == ["Waving now."]

    # No game for the project: refused, with the reason on the request.
    monkeypatch.setenv("DEX_GAMES_DIR", str(tmp_path / "nowhere"))
    payload = json.dumps({"kind": "chat", "requestId": "chat-0002", "text": "hi", "idToken": "op@x.com|u1"})
    google.queue.setdefault("ml", []).append({"ackId": "ack-c2", "message": {
        "data": base64.b64encode(payload.encode()).decode(), "publishTime": "2026-11-27T10:00:00Z"}})
    await made.poll("ml")
    assert google.docs["projects/ml/requests/chat-0002"]["status"] == "rejected"
    assert "no game chat" in google.docs["projects/ml/requests/chat-0002"]["reason"]


async def test_the_knowledge_graph_is_mirrored_only_when_it_changes(bridge, db, graph_db, kg_dsn):
    made, google, *_ = bridge
    await SettingsStore(db).set("kg:ml", kg_dsn)

    # An empty graph mirrors as an empty graph, once.
    await made.mirror_ontology("ml")
    doc = google.docs["projects/ml/ontology/graph"]
    assert doc["project"] == "ml" and doc["nodes"] == [] and doc["edges"] == []
    commits = len(google.commits)

    # Unchanged, it is not written again — an idle project costs one read.
    await made.mirror_ontology("ml")
    assert len(google.commits) == commits

    # What a task wrote lands on the page, with its attribution.
    await graph_db.execute(
        """INSERT INTO kg.entities (id, type, name, normal_name, created_by)
           VALUES (1, 'civilization', 'Rome', 'rome', 'dex'),
                  (2, 'figure', 'Augustus', 'augustus', 'stefana')""")
    await graph_db.execute(
        """INSERT INTO kg.relations (src, dst, relation, confidence, created_by)
           VALUES (1, 2, 'ruled', 0.9, 'dex')""")
    await made.mirror_ontology("ml")
    doc = google.docs["projects/ml/ontology/graph"]
    assert [n["title"] for n in doc["nodes"]] == ["Rome", "Augustus"]
    assert doc["nodes"][0]["createdBy"] == "dex"
    assert [(e["from"], e["to"], e["relation"]) for e in doc["edges"]] == [("1", "2", "ruled")]
    assert len(google.commits) == commits + 1

    # A project with no graph database at all is skipped, not failed.
    await made.mirror_ontology("nosuchproject")
    assert "projects/nosuchproject/ontology/graph" not in google.docs


async def test_page_tasks_still_never_mirror_prose(bridge, db):
    made, google, manager, bus = bridge
    _authorise(google, "op@x.com", "user", "ml")
    google.request("ml", "req-0050", token="op@x.com|u1", title="Fit", problem="Fit")
    await made.poll("ml")
    root = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    await bus.start()
    bus.publish(Event(type="text", data={"text": "private reasoning out loud"}, task_id=root, project="ml"))
    await bus.stop()
    await made.mirror_all()
    assert not [d for p, d in google.docs.items() if p.startswith(f"projects/ml/tasks/{root}/events/")
                and d.get("kind") == "say"]


async def test_a_task_asked_for_a_change_joins_the_graph_from_that_attempt(bridge, db):
    from dex.models import Task

    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    google.request("ml", "req-0060", token="op@x.com|u1", title="Wave", problem="Make the guide wave")
    await made.poll("ml")
    root = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    guide = await manager.tasks.create(Task(problem="guide", title="Guide", slug="guide", project="ml",
                                            state=TaskState.SUCCEEDED))
    await db.pool.execute("UPDATE tasks SET created_at = now() - interval '1 day' WHERE id = $1", guide.id)
    await db.pool.execute("INSERT INTO task_deps (task_id, depends_on, kind) VALUES ($1, $2, 'continued')", root, guide.id)
    redo = await manager.tasks.create(Task(problem="wave", title="Guide", slug="guide-2", project="ml",
                                           attempt=2, parent_id=guide.id))
    await made.mirror_all()

    doc = google.docs[f"projects/ml/tasks/{root}"]
    assert {n["id"] for n in doc["graph"]["nodes"]} == {root, redo.id}       # not the guide's history
    assert {(e["from"], e["to"], e["kind"]) for e in doc["graph"]["edges"]} == {(root, redo.id, "continued")}
    assert doc["subtasks"] == [redo.id]
    assert google.docs[f"projects/ml/tasks/{root}/subtasks/{redo.id}"]["parent"] == root


# ------------------------------------------------- every task, and the views


async def test_every_root_task_of_a_project_is_swept_for_mirroring(bridge, db):
    """Not only the requests: a task made in local dex, by ideation or on
    another machine gets a mirror row too -- its own id as the request id,
    its creator as the email, a game chat mirrored as a conversation.
    Attempts are not swept; they travel with their root's chain."""
    from dex.models import Task

    made, google, manager, _ = bridge
    await db.pool.execute("INSERT INTO projects (slug, name) VALUES ('romans', 'Romans')")
    local = await manager.tasks.create(Task(problem="p", title="Local", slug="local-one", project="ml",
                                            state=TaskState.SUCCEEDED, created_by="op@x.com"))
    await manager.tasks.create(Task(problem="p", title="Local", slug="local-two", project="ml",
                                    state=TaskState.SUCCEEDED, attempt=2, parent_id=local.id))
    chat = await manager.tasks.create(Task(problem="p", title="Chat", slug="chat-one", project="ml",
                                           state=TaskState.SUCCEEDED, scope="chat"))
    await manager.tasks.create(Task(problem="p", title="Elsewhere", slug="elsewhere-one", project="romans",
                                    state=TaskState.SUCCEEDED))
    await manager.tasks.create(Task(problem="p", title="No project", slug="no-project-one",
                                    state=TaskState.SUCCEEDED))

    await made.sweep_tasks("ml")
    rows = {r["task_id"]: r for r in await db.pool.fetch("SELECT * FROM remote_tasks")}
    assert set(rows) == {local.id, chat.id}
    assert rows[local.id]["request_id"] == local.id
    assert rows[local.id]["email"] == "op@x.com"
    assert rows[chat.id]["kind"] == "chat"
    # A task submitted from the page keeps its row: the sweep adds nothing over it.
    await made.sweep_tasks("ml")
    assert len(rows) == await db.pool.fetchval("SELECT count(*) FROM remote_tasks")


async def test_a_swept_task_mirrors_with_its_creator_and_its_todo_state(bridge, db):
    from dex.models import Task

    made, google, manager, _ = bridge
    todo = await manager.tasks.create(Task(problem="p", title="A proposal", slug="proposal", project="ml",
                                           state=TaskState.TODO,
                                           options={"proposed": True, "approval": "pending"}))
    await made.sweep_tasks("ml")
    await made.mirror_all()
    doc = google.docs[f"projects/ml/tasks/{todo.id}"]
    assert doc.get("createdBy") is None       # made locally, by no one in particular
    assert doc["proposed"] is True
    assert doc["approval"] == "pending"
    assert doc["state"] == "todo"


async def test_the_request_travels_with_every_mirrored_task(bridge, db):
    """The task card shows the request beside the steps, as it shows the
    closing summary: every mirrored task document carries its problem, not
    only the ones sent from the page."""
    from dex.models import Task

    made, google, manager, _ = bridge
    local = await manager.tasks.create(Task(problem="Plot the loss curve", title="Fit",
                                            slug="req-carried", project="ml",
                                            state=TaskState.SUCCEEDED, created_by="op@x.com"))
    await made.sweep_tasks("ml")
    await made.mirror_all()
    assert google.docs[f"projects/ml/tasks/{local.id}"]["problem"] == "Plot the loss curve"


async def test_a_running_task_reaches_the_page_within_a_tick(bridge, db, monkeypatch):
    """A task running here is mirrored every tick by the live pass, not when
    the hours-long backfill pass happens to reach the row: its turns land in
    Firestore within a tick of being written, thoughts never. The mirror pass
    leaves the row to the live pass while it holds it — one writer per row —
    and takes it over again once the task is no longer running here."""
    from dex.models import Task

    made, google, manager, bus = bridge
    task = await manager.tasks.create(Task(problem="Fit a model", title="Fit", slug="live-one",
                                           project="ml", state=TaskState.RUNNING,
                                           created_by="op@x.com"))
    await made.sweep_tasks("ml")
    manager.live[task.id] = task  # the queue has claimed it: running from here

    await bus.start()
    bus.publish(Event(type="thinking_delta", data={"delta": "secret reasoning"},
                      task_id=task.id, project="ml"))
    bus.publish(Event(type="tool", data={"name": "Bash", "input": {"command": "python -m pytest -q"}},
                      task_id=task.id, project="ml"))
    await bus.stop()

    await made.mirror_live(["ml"])
    doc = google.docs[f"projects/ml/tasks/{task.id}"]
    assert doc["problem"] == "Fit a model"
    events = [d for p, d in google.docs.items() if p.startswith(f"projects/ml/tasks/{task.id}/events/")]
    assert [e["text"] for e in events] == ["Run tests"]  # the thought never left
    # Still running: the row is neither done nor settled.
    row = await db.pool.fetchrow("SELECT done, settled FROM remote_tasks WHERE task_id = $1", task.id)
    assert row["done"] is False and row["settled"] is False

    # The mirror pass does not write a row the live pass holds.
    release = asyncio.Event()
    calls: list[str] = []
    real = made.mirror

    async def slow_mirror(row):
        calls.append(row["task_id"])
        await release.wait()
        return await real(row)

    monkeypatch.setattr(made, "mirror", slow_mirror)
    live_pass = asyncio.create_task(made.mirror_live(["ml"]))
    deadline = time.monotonic() + 5
    while not made._hot and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert made._hot == {task.id}
    await made.mirror_all()
    assert calls == [task.id]  # the pass skipped it; only the live pass wrote
    release.set()
    await live_pass
    assert made._hot == set()

    # The task ends and leaves the live set: the live pass has nothing here
    # any more, and the mirror pass takes the row over for its last events
    # and settles it.
    manager.live.pop(task.id)
    await manager.tasks.set_state(task.id, TaskState.SUCCEEDED)
    await made.mirror_live(["ml"])
    await made.mirror_all()
    await made.mirror_all()
    assert google.docs[f"projects/ml/tasks/{task.id}"]["state"] == "succeeded"
    assert await db.pool.fetchval("SELECT settled FROM remote_tasks WHERE task_id = $1", task.id) is True


async def test_the_live_loop_beats_on_its_own_and_stops_with_the_bridge(bridge):
    """The live mirror is a loop beside the bridge loop — the loop's pulls,
    sweeps, views and costs can take longer than a tick, and a running task's
    turns must not wait for them — and stop() takes it down with the rest."""
    made, *_ = bridge
    made._live_runtime = asyncio.create_task(made._live_loop(), name="test-live")
    await asyncio.sleep(0)  # it starts, mirrors (nothing is live), and sleeps
    await made.stop()
    assert made._live_runtime is None


async def test_an_idea_is_approved_or_rejected_from_the_page(bridge, db, config):
    """The decision runs dex's own call, and its outcome -- the badge, or the
    refusal and why -- is written to the task's `todoDecision` document."""
    from dex.models import Task

    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    _authorise(google, "elsewhere@x.com", "user", "romans")
    reject = await manager.tasks.create(Task(problem="p", title="Reject me", slug="reject-me", project="ml",
                                             state=TaskState.TODO,
                                             options={"proposed": True, "approval": "pending"}))
    approve = await manager.tasks.create(Task(problem="p", title="Approve me", slug="approve-me", project="ml",
                                              state=TaskState.TODO,
                                              options={"proposed": True, "approval": "pending"}))
    stranger = await manager.tasks.create(Task(problem="p", title="Not yours", slug="not-yours",
                                               project="ml", state=TaskState.TODO,
                                               options={"proposed": True, "approval": "pending"}))
    await made.sweep_tasks("ml")

    google.request("ml", "req-0070", token="op@x.com|u1", kind="todo", taskId=reject.id, decision="rejected")
    google.request("ml", "req-0071", token="op@x.com|u1", kind="todo", taskId=approve.id, decision="approved")
    google.request("ml", "req-0072", token="elsewhere@x.com|u2", kind="todo", taskId=stranger.id,
                   decision="approved")
    await made.poll("ml")

    done = google.docs[f"projects/ml/tasks/{reject.id}"]["todoDecision"]
    assert done["ok"] is True and done["decision"] == "rejected" and done["by"] == "op@x.com"
    assert (await manager.tasks.get(reject.id)).options.get("approval") == "rejected"
    # Approving needs a SPEC.md to approve: without one, dex refuses, and the
    # page sees the refusal instead of a badge that never moved.
    refused = google.docs[f"projects/ml/tasks/{approve.id}"]["todoDecision"]
    assert refused["ok"] is False and "SPEC.md" in refused["error"]
    assert (await manager.tasks.get(approve.id)).options.get("approval") == "pending"
    # Not this project's people: refused, and nothing decided.
    barred = google.docs[f"projects/ml/tasks/{stranger.id}"]["todoDecision"]
    assert barred["ok"] is False and "authorised" in barred["error"]
    assert (await manager.tasks.get(stranger.id)).options.get("approval") == "pending"


async def test_costs_mirror_as_raw_rows_and_the_tasks_they_belong_to(bridge, db):
    from dex.models import Task

    made, google, manager, _ = bridge
    task = await manager.tasks.create(Task(problem="p", title="Fit", slug="fit", project="ml",
                                           state=TaskState.SUCCEEDED, model="opus"))
    await db.pool.execute(
        """INSERT INTO task_usage (task_id, hour, skill, cost_usd, input_tokens, output_tokens)
           VALUES ($1, now() - interval '1 hour', '', 0.25, 1000, 200)""", task.id)
    await made.mirror_costs("ml")
    doc = google.docs["projects/ml/views/costs"]
    assert doc["rowChunks"] == 1 and doc["taskChunks"] == 1
    [row] = google.docs["projects/ml/views/costs/rows/0"]["rows"]
    assert (row["t"], row["c"], row["i"], row["o"]) == (task.id, 0.25, 1000, 200)
    listed = google.docs["projects/ml/views/costs/tasks/0"]["tasks"][task.id]
    assert listed["title"] == "Fit" and listed["model"] == "opus" and listed["state"] == "succeeded"
    # The chain's root beside the task: usage is per attempt, and the page's
    # task documents are keyed by the root.
    assert listed["root"] == task.id
    # Nothing changed: nothing recomputed.
    before = len(google.commits)
    await made.mirror_costs("ml")
    assert len(google.commits) == before


async def test_the_guide_and_the_skills_list_are_mirrored(bridge, db, config):
    made, google, *_ = bridge
    guide = config.assets_dir / "ml" / "AGENTS.md"
    guide.parent.mkdir(parents=True, exist_ok=True)
    guide.write_text("# The guide\n\nRead me.\n")
    # A skill the project has on, with a doc: its SKILL.md is mirrored too,
    # under its own name and version -- a path shape the fake now checks.
    skill = config.workspace / "skills" / "greet" / "abc123"
    skill.mkdir(parents=True)
    (skill / "skill.json").write_text("{}")
    (skill / "SKILL.md").write_text("# Greet\n\nSay hi.\n")
    (config.project_dir("ml") / "skills.json").write_text(json.dumps({"skills": {"greet": "abc123"}}))
    await made.mirror_guide("ml")
    assert google.docs["projects/ml/views/guide"]["text"] == "# The guide\n\nRead me.\n"
    skills = google.docs["projects/ml/views/skills"]["skills"]
    assert [s["name"] for s in skills] == ["greet"] and skills[0]["doc"] is True
    doc = google.docs["projects/ml/views/skilldocs/greet/abc123"]
    assert doc["text"] == "# Greet\n\nSay hi.\n" and doc["version"] == "abc123"
    before = len(google.commits)
    await made.mirror_guide("ml")
    assert len(google.commits) == before                        # unchanged: nothing written


async def test_the_library_mirror_lists_the_packages_on_disk(bridge, db, config):
    made, google, *_ = bridge
    pkg = config.assets_dir / "ml" / "wave-form"
    pkg.mkdir(parents=True)
    (pkg / "manifest.json").write_text(json.dumps({"title": "Wave form", "tags": ["type:animation"]}))
    (pkg / "a.py").write_text("x")
    await made.mirror_packages("ml")
    doc = google.docs["projects/ml/views/packages"]
    [entry] = doc["packages"]
    assert entry["slug"] == "wave-form" and entry["displayName"] == "Wave form"
    assert entry["files"] == 2 and entry["taskId"] is None and entry["path"] == "ml/wave-form"
    assert {"name": "type:animation", "count": 1} in doc["tags"]


async def test_the_ideas_mirror_carries_the_list_the_log_and_the_files(bridge, db, config):
    made, google, *_ = bridge
    idea = config.ideas_dir / "ml" / "wave-problem"
    idea.mkdir(parents=True)
    (idea / "explanation.md").write_text("Why.\n")
    old = time.time() - 60
    os.utime(idea / "explanation.md", (old, old))
    (config.ideas_dir / "ml" / "IDEAS.md").write_text("# Ideas\n")
    await made.mirror_ideas("ml")
    doc = google.docs["projects/ml/views/ideas"]
    assert doc["log"] == "ideas/ml/IDEAS.md" and doc["logText"] == "# Ideas\n"
    assert doc["entryChunks"] == 1
    [entry] = google.docs["projects/ml/views/ideas/entries/0"]["entries"]
    assert entry["slug"] == "wave-problem" and entry["displayName"] == "wave-problem"
    assert entry["tags"] == ["origin:ideation"] and entry["path"] == "ideas/ml/wave-problem"
    # The count the library lists by stays a count; the uploaded documents are
    # their own field (a list in `files` would crash the row that renders it).
    assert entry["files"] == 1
    [f] = entry["uploads"]
    assert f["path"] == "explanation.md" and f["available"] is True and f["url"]
    assert google.objects["projects/ml/views/ideas/wave-problem/files/explanation.md"] == b"Why.\n"


async def test_the_ideas_list_is_chunked_when_it_grows(bridge, db, config):
    """A project's ideas with their uploaded documents can outgrow a Firestore
    document's megabyte — chinese sits at 1.1 MiB — and the write is refused
    whole; the entries go into chunks, and the main document names how many
    there are."""
    from dex.remote import IDEA_ENTRIES_PER_DOC

    made, google, *_ = bridge
    for i in range(IDEA_ENTRIES_PER_DOC + 50):
        (config.ideas_dir / "ml" / f"idea-{i:04d}").mkdir(parents=True)
    await made.mirror_ideas("ml")
    doc = google.docs["projects/ml/views/ideas"]
    assert doc["entryChunks"] == 2
    assert len(google.docs["projects/ml/views/ideas/entries/0"]["entries"]) == IDEA_ENTRIES_PER_DOC
    assert len(google.docs["projects/ml/views/ideas/entries/1"]["entries"]) == 50


async def test_the_task_graph_is_mirrored_a_day_at_a_time(bridge, db):
    from dex.models import Task

    made, google, manager, _ = bridge
    task = await manager.tasks.create(Task(problem="p", title="Fit", slug="fit", project="ml",
                                           state=TaskState.SUCCEEDED))
    await made.mirror_graph_days("ml")
    day = datetime.now(timezone.utc).date().isoformat()
    doc = google.docs[f"projects/ml/views/graph/days/{day}"]
    assert any(n["id"] == task.id and n["title"] == "Fit" for n in doc["nodes"])
    # Nothing changed: nothing rewritten.
    before = len(google.commits)
    await made.mirror_graph_days("ml")
    assert len(google.commits) == before


async def test_swept_tasks_mirror_no_thoughts_and_no_file_content(bridge, db):
    """The boundary the whole mirror keeps: thinking never reaches Firestore
    at all, and a tool event's input -- a file's content -- is translated to a
    line that names the file and nothing more."""
    from dex.models import Task

    made, google, manager, bus = bridge
    task = await manager.tasks.create(Task(problem="p", title="Fit", slug="fit", project="ml",
                                           state=TaskState.SUCCEEDED))
    await made.sweep_tasks("ml")
    await bus.start()
    bus.publish(Event(type="thinking", data={"text": "the secret reasoning"}, task_id=task.id, project="ml"))
    bus.publish(Event(type="thinking_delta", data={"delta": "more secret"}, task_id=task.id, project="ml"))
    bus.publish(Event(type="tool", data={
        "name": "Write", "input": {"file_path": "a.py", "content": "SECRET FILE BODY"},
        "title": "Write a.py"}, task_id=task.id, project="ml"))
    await bus.stop()
    await made.mirror_all()
    mirrored = str([d for p, d in google.docs.items() if p.startswith(f"projects/ml/tasks/{task.id}")])
    assert "secret reasoning" not in mirrored and "more secret" not in mirrored
    assert "SECRET FILE BODY" not in mirrored
    steps = [d for p, d in google.docs.items()
             if p.startswith(f"projects/ml/tasks/{task.id}/events/") and d.get("kind") == "step"]
    assert [d["text"] for d in steps] == ["Write a.py"]


async def test_a_page_task_is_mirrored_before_the_backfill(bridge, db, monkeypatch):
    """A request submitted while a long backfill runs must not wait for the
    pass to end: page and chat rows go first, every cycle, whatever their
    age against the rows being backfilled."""
    from dex.models import Task

    made, google, manager, _ = bridge
    _authorise(google, "op@x.com", "admin")
    google.request("ml", "req-0080", token="op@x.com|u1", title="Fresh", problem="Fresh task")
    await made.poll("ml")
    page_row = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    olds = [(await manager.tasks.create(Task(problem="p", title=f"Old {i}", slug=f"old-{i}", project="ml",
                                             state=TaskState.SUCCEEDED))).id for i in range(5)]
    await made.sweep_tasks("ml")
    order: list[str] = []

    async def record(row):
        order.append(row["task_id"])

    monkeypatch.setattr(made, "mirror", record)
    await made.mirror_all()
    # The request first, every cycle: with `mirror` stubbed no row settles, so
    # the page row is taken again once the backfill is exhausted -- what matters
    # is that it precedes every backfilled row, whatever their age.
    assert order[0] == page_row
    assert set(order[:6]) == {page_row, *olds}


async def test_a_row_added_during_the_pass_is_mirrored_by_it(bridge, db, monkeypatch):
    """The queue is re-read between batches: a row that arrives while the
    pass is working -- a request pulled mid-backfill, or a settled row a
    follow-up reopened -- is taken by this pass, not the next one."""
    from dex.models import Task

    made, google, manager, _ = bridge
    for i in range(12):  # more than one batch
        await manager.tasks.create(Task(problem="p", title=f"Old {i}", slug=f"mid-{i}", project="ml",
                                        state=TaskState.SUCCEEDED))
    await made.sweep_tasks("ml")
    seen: list[str] = []
    late: str | None = None

    async def inject(row):
        nonlocal late
        seen.append(row["task_id"])
        if len(seen) == 3 and late is None:
            task = await manager.tasks.create(Task(problem="p", title="Late", slug="late-arrival",
                                                   project="ml", state=TaskState.SUCCEEDED))
            await db.pool.execute(
                "INSERT INTO remote_tasks (task_id, project, request_id, email, kind)"
                " VALUES ($1, 'ml', $1, '', 'task')", task.id)
            late = task.id

    monkeypatch.setattr(made, "mirror", inject)
    await made.mirror_all()
    assert late is not None and late in seen


# -------------------------------------------------------------------- admin

async def test_an_admin_s_guide_save_writes_the_guide_and_answers(bridge, db, config):
    """The page is public and the database is not: the guide an admin saves
    travels as an admin message, runs on dex's own store, and the outcome
    lands in adminResults for the page to poll. Anyone else is refused at
    the gate, and the guide on disk is theirs untouched."""
    made, google, *_ = bridge
    _authorise(google, "boss@x.com", "admin")
    _authorise(google, "op@x.com", "user", "ml")
    guide = config.guide_path("ml")

    google.request("ml", "admin-guid01", token="boss@x.com|u1", kind="admin",
                   action="guide.save", text="# ml, rewritten from the page\n")
    await made.poll("ml")
    result = google.docs["adminResults/admin-guid01"]
    assert result["status"] == "ok" and result["project"] == "ml"
    assert guide.read_text() == "# ml, rewritten from the page\n"

    guide.write_text("# untouched\n")
    google.request("ml", "admin-guid02", token="op@x.com|u2", kind="admin",
                   action="guide.save", text="# nope\n")
    await made.poll("ml")
    result = google.docs["adminResults/admin-guid02"]
    assert result["status"] == "refused"
    assert guide.read_text() == "# untouched\n"


async def test_setting_set_takes_the_side_effects_the_local_api_gives(bridge, db):
    made, google, *_ = bridge
    _authorise(google, "boss@x.com", "admin")
    google.request("ml", "admin-set01", token="boss@x.com|u1", kind="admin",
                   action="setting.set", key="remote:ml", value=True)
    google.request("ml", "admin-set02", token="boss@x.com|u1", kind="admin",
                   action="setting.set", key="task_concurrency", value=2)
    google.request("ml", "admin-set03", token="boss@x.com|u1", kind="admin",
                   action="setting.set", key="nope", value=1)
    await made.poll("ml")
    settings = SettingsStore(db)
    assert await settings.get(setting_key("ml")) is True
    assert made._wake.is_set()  # the remote switch wakes the bridge
    assert await settings.get(SettingsStore.TASK_CONCURRENCY) == 2
    assert google.docs["adminResults/admin-set03"]["status"] == "error"


async def test_users_are_added_and_removed_on_the_firebase_list(bridge, db):
    made, google, *_ = bridge
    _authorise(google, "boss@x.com", "admin")
    google.request("ml", "admin-usr01", token="boss@x.com|u1", kind="admin",
                   action="user.set", email="new@x.com", role="user", projects=["ml"])
    google.request("ml", "admin-usr02", token="boss@x.com|u1", kind="admin",
                   action="user.set", email="new@x.com", role="admin", projects=[])
    await made.poll("ml")
    doc = google.docs["users/new@x.com"]
    assert doc["role"] == "admin" and doc["projects"] == {}
    google.request("ml", "admin-usr03", token="boss@x.com|u1", kind="admin",
                   action="user.remove", email="new@x.com")
    await made.poll("ml")
    assert "users/new@x.com" not in google.docs


async def test_a_design_message_becomes_a_turn_of_the_design_thread(bridge, db):
    made, google, manager, *_ = bridge
    _authorise(google, "boss@x.com", "admin")
    google.request("ml", "admin-dsg01", token="boss@x.com|u1", kind="admin",
                   action="design.message",
                   text="Name the epochs the graph should filter on.")
    await made.poll("ml")
    result = google.docs["adminResults/admin-dsg01"]
    assert result["status"] == "ok"
    task = await manager.tasks.get(result["taskId"])
    assert task.scope == "design" and task.project == "ml"
    assert task.created_by == "boss@x.com"
    thread = await db.pool.fetchrow("SELECT kind FROM threads WHERE id = $1", task.thread_id)
    assert thread["kind"] == "project_design"


async def test_a_project_listed_power_takes_page_requests_as_power_tasks(bridge, db):
    made, google, manager, *_ = bridge
    _authorise(google, "op@x.com", "user", "ml")
    await SettingsStore(db).set("remote_power_projects", ["ml"])
    google.request("ml", "req-0009", token="op@x.com|u1", title="Patch dex",
                   problem="Fix the mirror pass")
    await made.poll("ml")
    task_id = await db.pool.fetchval("SELECT task_id FROM remote_tasks")
    task = await manager.tasks.get(task_id)
    assert task.scope == "power"


async def test_a_skill_doc_edit_publishes_a_version_and_activates_it_there_only(
        bridge, db, config):
    """The page's editor publishes a new version of the skill and moves the
    project that asked onto it; the projects still on the version before stay
    there — the versions beside each other exist for exactly that."""
    from dex import skills as skillmod

    made, google, *_ = bridge
    _authorise(google, "boss@x.com", "admin")
    # A skill on disk, enabled in two projects, on its first version.
    skill_dir = config.workspace / "skills" / "greet" / "v1"
    (skill_dir / "utils").mkdir(parents=True)
    (skill_dir / "utils" / "hi.py").write_text("def hi():\n    return 1\n")
    first = skillmod.publish(skillmod.Skill(name="greet", path=skill_dir, version="v1"))
    v1 = first.version
    for slug in ("ml", "other"):
        await db.pool.execute(
            "INSERT INTO projects (slug, name) VALUES ($1, $2) ON CONFLICT (slug) DO NOTHING",
            slug, slug)
        skillmod.materialise(config.workspace, config.project_dir(slug),
                             ["greet"], versions={"greet": v1})

    google.request("ml", "admin-doc01", token="boss@x.com|u1", kind="admin",
                   action="skill.doc", project="ml", skill="greet", version=v1,
                   text="# greet, rewritten\n")
    await made.poll("ml")
    result = google.docs["adminResults/admin-doc01"]
    assert result["status"] == "ok"
    v2 = result["version"]
    assert v2 != v1
    assert (config.workspace / "skills" / "greet" / v2 / "SKILL.md").read_text() == "# greet, rewritten\n"
    assert skillmod.read_enabled(config.project_dir("ml")).skills["greet"] == v2
    assert skillmod.read_enabled(config.project_dir("other")).skills["greet"] == v1


async def test_mirror_admin_writes_the_state_once_and_skips_unchanged(bridge, db):
    made, google, *_ = bridge
    _authorise(google, "boss@x.com", "admin")
    await made.mirror_admin()
    assert {"admin/skills", "admin/settings", "admin/users", "admin/projects"} <= set(google.docs)
    assert google.docs["admin/projects"]["served"] == ["ml"]
    assert google.docs["admin/users"]["boss@x.com"]["role"] == "admin"
    assert "ml" in google.docs["admin/settings"]["projects"]
    assert "versions" in google.docs["admin/skills"]
    before = len(google.commits)
    await made.mirror_admin()
    assert len(google.commits) == before  # unchanged state: nothing written

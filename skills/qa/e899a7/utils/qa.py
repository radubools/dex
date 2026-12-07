"""dex's end-to-end QA: flows that drive a real dex server, each recorded as a result.

Every group starts its own dex: its own port (4400-4499), its own database
(`dex_qa_<group>`, dropped and made afresh), a temporary workspace and assets
directory, and `DEX_FAKE_AGENT=1`, so no task spends a token and nothing touches
the operator's dex (`dex`, `assets/`, ports 4317/4318). The flows talk to it over
its HTTP API like the web app does; the `browser` group drives the web app
itself with Playwright (`qa_browser.mjs`).

    <python> -m utils.qa list                         # the groups and their flows
    <python> -m utils.qa run core --out results/core.json
    <python> -m utils.qa report results/ --out results/   # results.md + results.json

A result is {id, title, group, ok, seconds, comment}: `comment` says what was
checked when it passes and what went wrong when it fails. `report` aggregates
every group's file into one list with the pass rate.

Scripted runs: a task brief may carry a `dex-fake` block (see dex's
`fake_agent.py`): steps the fake agent performs (say, write, ask, approval,
notes, start_task, wait, sleep, fail). That is how the flows make dex start
subtasks, block and wake without a model.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

PSQL_DIR = Path("/Applications/Postgres.app/Contents/Versions/latest/bin")
PORTS = range(4400, 4500)
FORBIDDEN_DBS = {"dex", "postgres", "template0", "template1"}
FORBIDDEN_PORTS = {4317, 4318}


def dex_root() -> Path:
    """The dex checkout whose server the flows run: DEX_QA_ROOT, else the one this Python
    imports dex from, else ~/dex."""
    if os.environ.get("DEX_QA_ROOT"):
        return Path(os.environ["DEX_QA_ROOT"]).expanduser().resolve()
    try:
        import dex  # noqa: PLC0415

        return Path(dex.__file__).resolve().parents[2]
    except ImportError:
        return Path.home() / "dex"


def dex_python() -> str:
    venv = dex_root() / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def commit() -> str:
    try:
        root = dex_root()
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "src", "web/src"], cwd=root,
                               capture_output=True, text=True).stdout.strip()
        return head + ("+dirty" if dirty else "")
    except OSError:
        return "?"


# ------------------------------------------------------------------ the server ----

def free_port(preferred: int | None = None) -> int:
    """A port in 4400-4499 nothing listens on (never 4317/4318)."""
    candidates = ([preferred] if preferred else []) + [p for p in PORTS if p != preferred]
    for port in candidates:
        if port in FORBIDDEN_PORTS or port not in PORTS:
            continue
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                continue
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RuntimeError("no free port in 4400-4499")


def psql(sql: str, db: str = "postgres") -> None:
    exe = PSQL_DIR / "psql" if (PSQL_DIR / "psql").exists() else Path(shutil.which("psql") or "psql")
    p = subprocess.run([str(exe), "-h", "127.0.0.1", "-d", db, "-qc", sql], capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f"psql: {p.stderr.strip()}")


def fresh_database(name: str) -> str:
    """Drop and create `name` (a QA database: never dex's own)."""
    if name in FORBIDDEN_DBS or not name.startswith("dex_qa_"):
        raise ValueError(f"refusing to recreate database {name!r}: QA databases are named dex_qa_*")
    psql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    psql(f'CREATE DATABASE "{name}"')
    return f"postgresql://127.0.0.1/{name}"


def web_dist() -> Path:
    """dex's web app, built once per source state into a cache, for the browser group."""
    root = dex_root()
    key = commit().replace("+", "-")
    cache = Path(tempfile.gettempdir()) / "dex-qa-web" / key
    if (cache / "index.html").exists() and "dirty" not in key:
        return cache
    if not (root / "node_modules").exists():  # a worktree: vite.config resolves `vite` upward from web/
        (root / "node_modules").symlink_to(node_modules())
    node_bin = node_modules() / ".bin"
    vite = node_bin / "vite"
    cmd = [str(vite)] if vite.exists() else ["npx", "vite"]
    p = subprocess.run([*cmd, "build", "--outDir", str(cache), "--emptyOutDir"], cwd=root / "web",
                       capture_output=True, text=True, env={**os.environ, "PATH": _path()})
    if p.returncode or not (cache / "index.html").exists():
        raise RuntimeError(f"web build failed: {(p.stdout + p.stderr)[-2000:]}")
    return cache


def node_modules() -> Path:
    """dex's node_modules: the checkout's own, else (a git worktree has none) the main checkout's."""
    root = dex_root()
    if (root / "node_modules").is_dir():
        return root / "node_modules"
    p = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root,
                       capture_output=True, text=True)
    main = Path(p.stdout.strip()).parent / "node_modules" if p.returncode == 0 else root / "node_modules"
    return main


def claude_token() -> str:
    """The operator's Claude credential, from where dex-api takes it (scripts/run_api.py):
    ~/.zshrc, else .env.claude. Only the `models` group's server gets it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("dex_run_api", dex_root() / "scripts" / "run_api.py")
    if spec is None or spec.loader is None:
        return ""
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.token_from_zshrc() or mod.token_from_env_file()


def _path() -> str:
    extra = [str(Path.home() / ".local/node/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    return ":".join(dict.fromkeys([*extra, *os.environ.get("PATH", "").split(":")]))


@dataclass
class Server:
    """One QA dex: started by `start`, stopped (by its own PID) by `stop`."""

    group: str
    port: int = 0
    db: str = ""
    root: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="dex-qa-")).resolve())
    proc: subprocess.Popen | None = None
    web: bool = False
    #: The real agent instead of the fake one (the `models` group only). Effort low, few
    #: turns, no skills: the smallest run a model can make.
    real: bool = False

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, fresh: bool = True) -> "Server":
        if fresh:
            self.db = fresh_database(f"dex_qa_{self.group}".replace("-", "_"))
        # Each group starts its search in its own block, so groups started at once
        # (one task each) do not race for the same free port.
        block = GROUPS.index(self.group) if self.group in GROUPS else len(GROUPS)
        self.port = self.port or free_port(4400 + 20 * block)
        (self.root / "assets").mkdir(parents=True, exist_ok=True)
        if self.web and not (self.root / "web" / "dist").exists():
            (self.root / "web").mkdir(exist_ok=True)
            (self.root / "web" / "dist").symlink_to(web_dist())
        env = {
            "HOME": str(Path.home()), "PATH": _path(), "LANG": "en_US.UTF-8",
            "PYTHONPATH": str(dex_root() / "src"),
            "DEX_PORT": str(self.port), "DEX_HOST": "127.0.0.1", "DEX_DATABASE_URL": self.db,
            "DEX_FAKE_AGENT": "1", "DEX_WORKSPACE": str(self.root), "DEX_ASSETS": str(self.root / "assets"),
            "DEX_STATE": str(self.root / ".dex"), "DEX_PROJECT": "sandbox",
            "DEX_PUBLIC_ORIGIN": self.url,
            # No restart grace (work starts at once), and never the remote queue: a QA dex must
            # not sync or poll the operator's dex-remote projects.
            "DEX_STARTUP_GRACE_S": "0",
            "DEX_REMOTE_CONFIG": str(self.root / "no-remote.json"),
            "TMPDIR": os.environ.get("TMPDIR", tempfile.gettempdir()),
        }
        if self.real:
            del env["DEX_FAKE_AGENT"]
            env.update({"DEX_EFFORT": "low", "DEX_MAX_TURNS": str(MODEL_MAX_TURNS), "DEX_TASK_TIMEOUT": "300"})
            for key in ("DEX_LOCAL_MODELS", "DEX_MODEL_ROUTER", "DEX_OC_BIN", "DEX_OC_HOME"):
                if os.environ.get(key):
                    env[key] = os.environ[key]
            token = claude_token()
            if token:
                env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        log = open(self.root / "server.log", "ab")
        self.proc = subprocess.Popen([dex_python(), "-m", "dex"], cwd=self.root, env=env, stdout=log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"dex exited {self.proc.returncode}:\n{self.log_tail()}")
            try:
                if httpx.get(self.url + "/api/health", timeout=2).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        raise RuntimeError(f"dex did not answer on {self.url} in 60 s:\n{self.log_tail()}")

    def stop(self, hard: bool = False) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL if hard else signal.SIGTERM)
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)
        self.proc = None

    def cleanup(self) -> None:
        self.stop()
        shutil.rmtree(self.root, ignore_errors=True)
        if self.db:
            with contextlib.suppress(Exception):
                psql(f'DROP DATABASE IF EXISTS "{self.db.rsplit("/", 1)[1]}" WITH (FORCE)')

    def log_tail(self, n: int = 4000) -> str:
        p = self.root / "server.log"
        return p.read_text(errors="replace")[-n:] if p.exists() else ""


# ------------------------------------------------------------------- the client ----

TERMINAL = {"succeeded", "failed", "cancelled", "archived"}


class Dex:
    """A thin client for the flows: JSON in and out, every error an AssertionError."""

    def __init__(self, server: Server) -> None:
        self.server = server
        self.http = httpx.Client(base_url=server.url, timeout=30)

    def call(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200,)) -> Any:
        r = self.http.request(method, path, json=body)
        assert r.status_code in ok, f"{method} {path} -> {r.status_code}: {r.text[:400]}"
        return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else None

    def get(self, path: str) -> Any:
        return self.call("GET", path)

    def post(self, path: str, body: Any = None) -> Any:
        return self.call("POST", path, body if body is not None else {})

    def put(self, path: str, body: Any) -> Any:
        return self.call("PUT", path, body)

    # tasks
    def task(self, task_id: str) -> dict:
        return self.get(f"/api/tasks/{task_id}")["task"]

    def submit(self, problem: str, title: str, slug: str | None = None, thread_id: str | None = None,
               project: str | None = None) -> dict:
        return self.post("/api/tasks", {"problem": problem, "title": title, "slug": slug,
                                        "thread_id": thread_id, "project": project})["task"]

    def events(self, task_id: str) -> list[dict]:
        """The task's event history, oldest first. Each event is flat ({seq, ts, type, taskId,
        ...its fields}); a `data` key is added holding the same fields, for symmetry."""
        out = self.get(f"/api/tasks/{task_id}/events?limit=5000")
        evs = out.get("events", out) if isinstance(out, dict) else out
        for e in evs:
            e.setdefault("data", {k: v for k, v in e.items() if k not in ("seq", "ts", "type", "taskId")})
        return evs

    def said(self, task_id: str) -> str:
        """Everything the run said: streamed deltas and whole text events."""
        return " ".join(str(e.get("delta") or e.get("text") or "") for e in self.events(task_id)
                        if e["type"] in ("text_delta", "text"))

    def wait(self, task_id: str, *states: str, timeout: float = 60) -> dict:
        deadline = time.time() + timeout
        t = self.task(task_id)
        while time.time() < deadline:
            t = self.task(task_id)
            if t["state"] in states:
                return t
            if t["state"] in TERMINAL and t["state"] not in states:
                break
            time.sleep(0.25)
        raise AssertionError(f"task {t.get('slug')} is {t['state']} (wanted {'/'.join(states)})"
                             + (f": {t.get('error')}" if t.get("error") else ""))

    def pending(self, task_id: str, kind: str, timeout: float = 30) -> dict:
        """The latest unanswered `question` or `approval` event of a task."""
        done = {"question": "question_answered", "approval": "approval_resolved"}[kind]
        deadline = time.time() + timeout
        while time.time() < deadline:
            evs = self.events(task_id)
            asked = [e for e in evs if e["type"] == kind]
            answered = {e.get("data", {}).get("id") for e in evs if e["type"] == done}
            open_ = [e for e in asked if e.get("data", {}).get("id") not in answered]
            if open_:
                return open_[-1]["data"]
            time.sleep(0.25)
        raise AssertionError(f"no open {kind} on the task in {timeout:g} s")

    def thread(self, title: str, project: str | None = None) -> dict:
        """The project's thread with this title, made if there is none yet."""
        q = f"?project={project}" if project else ""
        for t in self.get(f"/api/threads{q}")["threads"]:
            if t.get("title") == title:
                return t
        return self.post("/api/threads", {"title": title, "project": project})["thread"]


def script(*steps: dict) -> str:
    """A brief the fake agent performs step by step (dex-fake block)."""
    return "QA scripted run.\n\n```dex-fake\n" + json.dumps(list(steps)) + "\n```\n"


def check(cond: Any, message: str) -> None:
    if not cond:
        raise AssertionError(message)


# --------------------------------------------------------------------- the flows ----

@dataclass
class Flow:
    id: str
    title: str
    group: str
    fn: Callable[["Dex"], str]
    tags: tuple[str, ...] = ()


FLOWS: list[Flow] = []

#: Feature areas, for replaying part of the suite (`run --tags`). A flow's group is the
#: server it shares; its tags say what it exercises, across groups.
TAGS = {
    "health_and_settings": ("settings",),
    "projects_and_threads": ("projects",),
    "chat_plan_confirm": ("chat", "parallel"),
    "question_and_answer": ("questions",),
    "state_writes_in_order": ("questions", "state", "parallel"),
    "approvals": ("approvals",),
    "note_to_running_task": ("notes",),
    "cancel_resume_rerun": ("lifecycle",),
    "event_log": ("events", "state"),
    "subtasks_block_and_wake": ("graph",),
    "failed_subtask": ("graph", "lifecycle"),
    "subtree_pause_resume": ("graph", "lifecycle"),
    "prioritize": ("queue",),
    "concurrency_ceiling": ("queue", "parallel"),
    "restart_mid_run": ("recovery", "lifecycle"),
    "packages": ("packages",),
    "live_stream": ("events",),
    "browser_chat_to_tasks": ("ui", "chat", "parallel"),
    "browser_task_panel": ("ui", "questions"),
    "browser_stop_confirm": ("ui", "lifecycle"),
    "browser_phone_back": ("ui", "phone"),
    "model_tool_write": ("models", "tools"),
    "model_question": ("models", "questions", "tools"),
}


def flow(group: str, title: str) -> Callable:
    def register(fn: Callable[[Dex], str]) -> Callable[[Dex], str]:
        FLOWS.append(Flow(fn.__name__, title, group, fn, TAGS.get(fn.__name__, ())))
        return fn
    return register


# core: what an operator does every day ------------------------------------------

@flow("core", "Server health, settings round-trip")
def health_and_settings(d: Dex) -> str:
    h = d.get("/api/health")
    check(h.get("ok") is True, f"health not ok: {h}")
    d.put("/api/settings", {"auto_approve": True, "task_concurrency": 4})
    s = d.get("/api/settings")["settings"]
    check(s.get("auto_approve") is True, f"auto_approve did not stick: {s}")
    d.put("/api/settings", {"auto_approve": False})
    check(d.get("/api/settings")["settings"].get("auto_approve") is False, "auto_approve did not turn off")
    return "health ok; auto_approve on/off and task_concurrency persisted"


@flow("core", "Projects and threads: create, list, hide, unhide")
def projects_and_threads(d: Dex) -> str:
    p = d.post("/api/projects", {"name": "QA Alpha", "description": "made by QA"})
    slug = (p.get("project") or p)["slug"]
    check(slug in {x["slug"] for x in d.get("/api/projects")["projects"]}, "new project not listed")
    t = d.thread("QA thread", project=slug)
    listed = d.get(f"/api/threads?project={slug}")["threads"]
    check(any(x["id"] == t["id"] for x in listed), "new thread not listed")
    d.call("DELETE", f"/api/threads/{t['id']}")
    check(not any(x["id"] == t["id"] for x in d.get(f"/api/threads?project={slug}")["threads"]), "hidden thread still listed")
    d.post(f"/api/threads/{t['id']}/unhide")
    check(any(x["id"] == t["id"] for x in d.get(f"/api/threads?project={slug}")["threads"]), "unhidden thread missing")
    return f"project {slug} created; thread listed, hidden and brought back"


@flow("core", "Chat: plan a request, confirm it, tasks run in parallel to success")
def chat_plan_confirm(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": True, "task_concurrency": 3})
    t = d.thread("QA chat")
    plan = d.post("/api/chat/plan", {"message": "Make the alpha, the beta and the gamma"})["plan"]
    check(len(plan["tasks"]) == 3, f"offline planner gave {len(plan['tasks'])} tasks, not 3")
    for task in plan["tasks"]:
        task["problem"] = script({"say": "working"}, {"sleep": 1.5}, {"write": "out.md", "body": "# " + task["title"]})
    made = d.post("/api/chat/confirm", {"tasks": plan["tasks"], "thread_id": t["id"]})
    ids = [x["id"] for x in made["tasks"]]
    time.sleep(1.0)
    running = sum(1 for i in ids if d.task(i)["state"] == "running")
    for i in ids:
        d.wait(i, "succeeded", timeout=60)
    th = d.get(f"/api/threads/{t['id']}")
    kinds = [m.get("kind") for m in th["thread"]["messages"]]
    check("tasks" in kinds, f"thread has no tasks message: {kinds}")
    check(running >= 2, f"only {running} of 3 ran at once with concurrency 3")
    return f"3 planned tasks confirmed into the thread; {running} ran at once; all succeeded"


@flow("core", "A task asks a question; the answer resumes it")
def question_and_answer(d: Dex) -> str:
    t = d.submit(script({"say": "reading"}, {"ask": "Indices or values?", "options": ["Indices", "Values"]},
                        {"say": "ok"}), "QA question")
    q = d.pending(t["id"], "question")
    d.wait(t["id"], "awaiting_input", timeout=10)
    d.post(f"/api/tasks/{t['id']}/answer", {"id": q["id"], "answer": "Values"})
    d.wait(t["id"], "succeeded")
    said = d.said(t["id"])
    check("Values" in said, "the run did not see the answer")
    return "awaiting_input -> answered -> succeeded; the run read the answer"


@flow("core", "Stored state matches the event log when a run changes state fast")
def state_writes_in_order(d: Dex) -> str:
    """A run that asks at once changes state twice within milliseconds (running, then
    awaiting_input). The task's row must end on the last one, as its events do."""
    d.put("/api/settings", {"task_concurrency": 8})
    ids = [d.submit(script({"ask": "Now?", "options": ["Yes"]}), f"QA fast state {i}")["id"] for i in range(8)]
    wrong = []
    try:
        for i in ids:
            d.pending(i, "question")
        time.sleep(1.5)
        for i in ids:
            stored = d.task(i)["state"]
            last = [e["data"].get("state") for e in d.events(i) if e["type"] == "task_state"][-1:]
            if stored != "awaiting_input":
                wrong.append(f"{stored} (events say {last[0] if last else '?'})")
    finally:
        for i in ids:
            d.post(f"/api/tasks/{i}/cancel")
        d.put("/api/settings", {"task_concurrency": 3})
    check(not wrong, f"{len(wrong)} of {len(ids)} tasks waiting on a question are stored as "
          f"{', '.join(sorted(set(wrong)))}: the runner's background state writes "
          "(runner.set_state -> _persist_state) can land out of order")
    return f"all {len(ids)} fast-asking tasks stored as awaiting_input, matching their events"


@flow("core", "Approvals: allow continues, deny is reported; auto-approve skips the ask")
def approvals(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": False})
    a = d.submit(script({"approval": "Install a dependency"}), "QA approve")
    b = d.submit(script({"approval": "Delete a file"}), "QA deny")
    for t, decision in ((a, "allow"), (b, "deny")):
        d.wait(t["id"], "awaiting_input")
        ap = d.pending(t["id"], "approval")
        d.post(f"/api/tasks/{t['id']}/approve", {"id": ap["id"], "decision": decision})
        d.wait(t["id"], "succeeded")
        said = d.said(t["id"])
        check(f"Approval: {decision}" in said, f"{decision} not seen by the run")
    d.put("/api/settings", {"auto_approve": True})
    c = d.submit(script({"approval": "Anything"}), "QA auto")
    d.wait(c["id"], "succeeded")
    auto = [e for e in d.events(c["id"]) if e["type"] == "approval"]
    check(auto and auto[0]["data"].get("auto"), "auto-approve still asked")
    return "allow and deny reached the run; with auto-approve on nothing was asked"


@flow("core", "A note to a running task is delivered at its next step")
def note_to_running_task(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": True})
    t = d.submit(script({"say": "start"}, {"sleep": 2.5}, {"notes": True}), "QA notes")
    d.wait(t["id"], "running")
    time.sleep(0.5)
    d.post(f"/api/tasks/{t['id']}/messages", {"text": "use blue"})
    d.wait(t["id"], "succeeded")
    evs = d.events(t["id"])
    said = d.said(t["id"])
    check(any(e["type"] == "task_message_delivered" for e in evs), "no task_message_delivered event")
    check("use blue" in said, "the run did not read the note")
    return "note queued while running, delivered (event) and read by the run"


@flow("core", "Stop a running task, then Resume and Re-run it")
def cancel_resume_rerun(d: Dex) -> str:
    t = d.submit(script({"say": "long"}, {"sleep": 30}), "QA cancel", slug="qa-cancel")
    d.wait(t["id"], "running")
    d.post(f"/api/tasks/{t['id']}/cancel")
    done = d.wait(t["id"], "cancelled")
    check(done.get("canResume") and done.get("canRerun"), f"cancelled task offers no resume/re-run: {done}")
    rerun = d.post(f"/api/tasks/{t['id']}/rerun")
    new = (rerun.get("task") or rerun)
    check(new["id"] != t["id"], "re-run did not make a new attempt")
    d.call("POST", f"/api/tasks/{new['id']}/cancel")
    d.wait(new["id"], "cancelled", "succeeded", timeout=40)
    res = d.post(f"/api/tasks/{t['id']}/resume")
    resumed = res.get("task") or res
    check(resumed.get("attempt", 1) >= 2 or resumed["id"] != t["id"], f"resume made nothing new: {res}")
    d.call("POST", f"/api/tasks/{resumed['id']}/cancel")
    return f"cancelled while running; re-run made attempt {new.get('attempt')}; resume made a follow-up"


@flow("core", "Event log: a task's history replays in order and matches its state")
def event_log(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": True})
    t = d.submit(script({"say": "a"}, {"write": "x.md", "body": "x"}, {"say": "b"}), "QA events")
    d.wait(t["id"], "succeeded")
    evs = d.events(t["id"])
    seqs = [e.get("seq") for e in evs if e.get("seq") is not None]
    check(seqs == sorted(seqs) and len(set(seqs)) == len(seqs), "event seqs out of order or repeated")
    # History keeps only a task's latest state change (older ones are thinned out).
    states = [e["data"].get("state") for e in evs if e["type"] == "task_state"]
    check(evs[0]["type"] == "task_created", f"history starts with {evs[0]['type']}, not task_created")
    check(states and states[-1] == "succeeded", f"last task_state is {states[-1:]} not succeeded")
    types = {e["type"] for e in evs}
    for need in ("diff", "tool", "result"):
        check(need in types, f"no {need} event")
    files = d.get(f"/api/assets?path=sandbox/{t['slug']}/x.md")
    check("x" in json.dumps(files), "written file not readable through /api/assets")
    return f"{len(evs)} events in strict seq order, task_created first, succeeded last; diff/tool/result present; file served"


# graph: tasks that start tasks, wait, and give way --------------------------------

@flow("graph", "A task starts two subtasks, blocks, and is woken when they finish")
def subtasks_block_and_wake(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": True, "task_concurrency": 3})
    d.thread("QA parts")
    child = script({"sleep": 1}, {"write": "part.md", "body": "# part"})
    p = d.submit(script(
        {"start_task": {"title": "Part A", "slug": "qa-part-a", "thread": "QA parts", "brief": child}},
        {"start_task": {"title": "Part B", "slug": "qa-part-b", "thread": "QA parts", "brief": child}},
        {"wait": True}, {"write": "whole.md", "body": "# whole"}), "QA whole", slug="qa-whole")
    d.wait(p["id"], "blocked")
    done = d.wait(p["id"], "succeeded", timeout=60)
    fam = d.get(f"/api/tasks/{p['id']}/family")
    titles = {n.get("title") for n in fam.get("nodes", [])}
    check({"Part A", "Part B"} <= titles, f"family lacks the parts: {titles}")
    deps = [e for e in d.events(p["id"]) if e["type"] == "task_dependency"]
    check(len(deps) == 2, f"{len(deps)} dependency events, not 2")
    return f"blocked on 2 subtasks, woken, succeeded (attempt {done.get('attempt')}); family graph has both"


@flow("graph", "A failed subtask is reported to the waiting task, which still finishes")
def failed_subtask(d: Dex) -> str:
    d.thread("QA parts")
    p = d.submit(script(
        {"start_task": {"title": "Broken part", "slug": "qa-broken", "thread": "QA parts",
                        "brief": script({"fail": "boom"})}},
        {"wait": True}, {"say": "carrying on"}), "QA waiter", slug="qa-waiter")
    d.wait(p["id"], "succeeded", timeout=60)
    kid = next(t for t in d.get("/api/tasks")["tasks"] if t["slug"].startswith("qa-broken"))
    check(kid["state"] == "failed" and "boom" in (kid.get("error") or ""), f"child is {kid['state']}: {kid.get('error')}")
    return "child failed with its error recorded; the waiter was woken and finished"


@flow("graph", "Pause and resume a whole family of tasks")
def subtree_pause_resume(d: Dex) -> str:
    d.thread("QA parts")
    slow = script({"sleep": 8}, {"write": "p.md", "body": "p"})
    p = d.submit(script(
        {"start_task": {"title": "Slow A", "slug": "qa-slow-a", "thread": "QA parts", "brief": slow}},
        {"start_task": {"title": "Slow B", "slug": "qa-slow-b", "thread": "QA parts", "brief": slow}},
        {"wait": True}), "QA family", slug="qa-family")
    d.wait(p["id"], "blocked")
    time.sleep(1)
    d.post(f"/api/tasks/{p['id']}/subtree", {"action": "pause"})
    time.sleep(1.5)
    kids = [t for t in d.get("/api/tasks")["tasks"] if t["slug"].startswith("qa-slow")]
    check(kids and all(k["state"] == "paused" for k in kids), f"children not paused: {[k['state'] for k in kids]}")
    d.post(f"/api/tasks/{p['id']}/subtree", {"action": "resume"})
    d.wait(p["id"], "succeeded", timeout=90)
    return "both running children paused with the family, resumed, and the parent finished"


@flow("graph", "Prioritize: a queued task jumps the queue")
def prioritize(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": True, "task_concurrency": 1})
    busy = d.submit(script({"sleep": 4}), "QA busy")
    d.wait(busy["id"], "running")
    a = d.submit(script({"sleep": 0.5}), "QA first in line")
    b = d.submit(script({"sleep": 0.5}), "QA prioritized")
    d.post(f"/api/tasks/{b['id']}/prioritize")
    d.wait(b["id"], "succeeded", timeout=40)
    a_now = d.task(a["id"])["state"]
    d.wait(a["id"], "succeeded", timeout=40)
    d.put("/api/settings", {"task_concurrency": 3})
    check(a_now in ("queued", "running"), f"the earlier task was already {a_now} when the prioritized one finished")
    return f"with one slot, the prioritized task finished while the earlier one was still {a_now}"


@flow("graph", "Concurrency ceiling: no more than N run at once")
def concurrency_ceiling(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": True, "task_concurrency": 2})
    ids = [d.submit(script({"sleep": 2}), f"QA slot {i}")["id"] for i in range(5)]
    peak = 0
    deadline = time.time() + 60
    while time.time() < deadline:
        states = [d.task(i)["state"] for i in ids]
        peak = max(peak, states.count("running"))
        if all(s == "succeeded" for s in states):
            break
        time.sleep(0.2)
    d.put("/api/settings", {"task_concurrency": 3})
    check(all(d.task(i)["state"] == "succeeded" for i in ids), "not all five finished")
    check(peak <= 2, f"{peak} ran at once with a ceiling of 2")
    return f"5 tasks with a ceiling of 2: peak {peak} running, all succeeded"


# recovery: what the operator's restarts and reloads do ----------------------------

@flow("recovery", "A server restart mid-run: the task is paused and carries on")
def restart_mid_run(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": True})
    t = d.submit(script({"say": "before"}, {"sleep": 4}, {"write": "after.md", "body": "after"}), "QA restart")
    d.wait(t["id"], "running")
    time.sleep(1)
    d.server.stop()
    d.server.start(fresh=False)
    d.http = httpx.Client(base_url=d.server.url, timeout=30)
    after = d.task(t["id"])["state"]
    done = d.wait(t["id"], "succeeded", timeout=90)
    return f"after the restart the task was {after}, then succeeded (attempt {done.get('attempt')})"


@flow("recovery", "Packages: a finished task's package is listed and its files served")
def packages(d: Dex) -> str:
    d.put("/api/settings", {"auto_approve": True})
    t = d.submit(script({"write": "manifest.json", "body": json.dumps({"name": "qa-pkg"})},
                        {"write": "README.md", "body": "# QA package"}), "QA package", slug="qa-pkg")
    d.wait(t["id"], "succeeded")
    pk = json.dumps(d.get("/api/packages"))
    check("qa-pkg" in pk, "package not listed by /api/packages")
    check("QA package" in json.dumps(d.get("/api/assets?path=sandbox/qa-pkg/README.md")), "file not served")
    return "package listed and its README served"


@flow("recovery", "Live events: the stream delivers a task's events as they happen")
def live_stream(d: Dex) -> str:
    seen: list[str] = []
    with httpx.Client(base_url=d.server.url, timeout=None) as c:
        with c.stream("GET", "/api/events") as r:
            check(r.status_code == 200, f"/api/events -> {r.status_code}")
            t = d.submit(script({"say": "streamed"}), "QA stream")
            deadline = time.time() + 30
            for line in r.iter_lines():
                if line.startswith("data:") and t["id"] in line:
                    seen.append(json.loads(line[5:]).get("type", "?"))
                    if "result" in seen or time.time() > deadline:
                        break
    check("task_created" in seen or "task_state" in seen, f"no task events on the stream: {seen}")
    return f"stream carried {len(seen)} events for the task ({', '.join(dict.fromkeys(seen))})"


# models: the real agent on a chosen model, at the smallest cost ---------------------

#: Turns a model run may take: enough for a tool call and an answer, not for wandering.
MODEL_MAX_TURNS = 6

MODEL_FLOWS: list[Flow] = []


def model_flow(title: str) -> Callable:
    def register(fn: Callable[["Dex", str], str]) -> Callable:
        MODEL_FLOWS.append(Flow(fn.__name__, title, "models", fn, TAGS.get(fn.__name__, ())))
        return fn
    return register


def spent(d: Dex, t: dict) -> str:
    """What a run cost: tokens in/out (cached reads apart) and dollars."""
    tok = t.get("tokens") or {}
    cost = t.get("costUsd")
    if not any(tok.values()):  # stored after the result; read the row again
        time.sleep(1)
        tok = d.task(t["id"]).get("tokens") or {}
    parts = [f"{tok.get('input_tokens', 0) + tok.get('cache_write_tokens', 0)} in",
             f"{tok.get('cache_read_tokens', 0)} cached", f"{tok.get('output_tokens', 0)} out"]
    money = f"${cost:.4f}" if isinstance(cost, (int, float)) else "no cost reported"
    return (", ".join(parts) + ", " if any(tok.values()) else "tokens not reported, ") + money


def trace(d: Dex, task_id: str) -> str:
    """What a real run did, for a failure's comment: its tools and the last thing it said."""
    evs = d.events(task_id)
    def where(e: dict) -> str:
        inp = e.get("input") if isinstance(e.get("input"), dict) else {}
        path = inp.get("file_path") or inp.get("path") or inp.get("filePath") or ""
        return f"{e.get('name') or e.get('tool') or '?'}" + (f"({path})" if path else "")
    tools = [where(e) for e in evs if e["type"] == "tool"]
    said = d.said(task_id).strip()
    errs = [str(e.get("message") or e.get("error") or "") for e in evs if e["type"] in ("error", "agent_error")]
    return (f"tools: {', '.join(tools) or 'none'}; said: {said[-240:]!r}"
            + (f"; errors: {' | '.join(errs)[:300]}" if errs else ""))


def finished(d: Dex, task_id: str, timeout: float = 240) -> dict:
    try:
        return d.wait(task_id, "succeeded", timeout=timeout)
    except AssertionError as e:
        raise AssertionError(f"{e} [{trace(d, task_id)}]") from None


def file_text(d: Dex, slug: str, name: str) -> str:
    out = d.get(f"/api/assets?path=sandbox/{slug}/{name}")
    return json.dumps(out)


@model_flow("Model writes a file with a tool and finishes")
def model_tool_write(d: Dex, model: str) -> str:
    slug = "qa-model-write"
    t = d.submit("Create a file named answer.md in your package containing exactly: 42\n"
                 "Use one tool call, then stop. Say nothing else.", "QA model write", slug=slug)
    done = finished(d, t["id"])
    check("42" in file_text(d, done["slug"], "answer.md"), "answer.md is missing or does not hold 42")
    return f"{model}: wrote answer.md in attempt {done.get('attempt', 1)}; {spent(d, done)}"


@model_flow("Model asks through dex's ask_user, reads the answer, acts on it")
def model_question(d: Dex, model: str) -> str:
    slug = "qa-model-ask"
    t = d.submit("Use the ask_user tool once to ask: 'Red or Blue?' with the options Red and Blue. "
                 "Then create choice.md in your package containing only the option chosen, and stop.",
                 "QA model question", slug=slug)
    try:
        q = d.pending(t["id"], "question", timeout=180)
    except AssertionError as e:
        raise AssertionError(f"{e} [{trace(d, t['id'])}]") from None
    d.post(f"/api/tasks/{t['id']}/answer", {"id": q["id"], "answer": "Blue"})
    done = finished(d, t["id"])
    check("Blue" in file_text(d, done["slug"], "choice.md"), "choice.md is missing or does not say Blue")
    return f"{model}: asked {q.get('question', '')!r}, got Blue, wrote it; {spent(d, done)}"


def run_models(d: Dex, models: list[str], only: set[str] | None) -> list[dict]:
    """Every model flow on every model: results `<flow>[<model>]`."""
    results = []
    for model in models:
        d.put("/api/settings", {"model": model, "auto_approve": True, "task_concurrency": 2})
        for f in MODEL_FLOWS:
            rid = f"{f.id}[{model}]"
            if only is not None and f.id not in only and rid not in only:
                continue
            results.append(_run_one(d, f, rid, lambda f=f: f.fn(d, model)))
    return results


# browser: the web app, driven by Playwright ---------------------------------------

BROWSER_FLOWS = [
    ("browser_chat_to_tasks", "Web app: type a request, confirm the plan, task chips appear"),
    ("browser_task_panel", "Web app: task pane shows status, stats, model; answer a question"),
    ("browser_stop_confirm", "Web app: Stop asks first; Cancel keeps it running, Stop task stops it"),
    ("browser_phone_back", "Web app on a phone: open a task and go back"),
]


def run_browser(d: Dex, only: set[str] | None = None) -> list[dict]:
    """Run qa_browser.mjs against this server; one result per browser flow."""
    root = dex_root()
    script_path = Path(__file__).with_name("qa_browser.mjs")
    env = {**os.environ, "PATH": _path(), "QA_URL": d.server.url, "QA_NODE_MODULES": str(node_modules()),
           "QA_SHOTS": tempfile.gettempdir()}
    wanted = [fid for fid, _ in BROWSER_FLOWS if only is None or fid in only]
    if not wanted:
        return []
    env["QA_ONLY"] = ",".join(wanted)
    p = subprocess.run([shutil.which("node", path=_path()) or "node", str(script_path)], cwd=root, env=env,
                       capture_output=True, text=True, timeout=600)
    lines = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
    results = [json.loads(ln) for ln in lines]
    titles = dict(BROWSER_FLOWS)
    for r in results:
        r.setdefault("group", "browser")
        r.setdefault("title", titles.get(r["id"], r["id"]))
        r["tags"] = list(TAGS.get(r["id"], ()))
    got = {r["id"] for r in results}
    for fid, title in BROWSER_FLOWS:
        if fid in wanted and fid not in got:
            results.append({"id": fid, "title": title, "group": "browser", "ok": False, "seconds": 0,
                            "comment": f"did not run: {(p.stderr or p.stdout)[-600:]}"})
    return results


# ---------------------------------------------------------------------- running ----

GROUPS = ("core", "graph", "recovery", "browser", "models")  # `all` leaves out models (real tokens)


def settle(d: Dex) -> None:
    """Between flows: stop whatever a flow left unfinished and restore the defaults, so
    one failure does not hold the queue for the flows after it."""
    try:
        for t in d.get("/api/tasks")["tasks"]:
            if t["state"] not in TERMINAL:
                d.post(f"/api/tasks/{t['id']}/cancel")
        d.put("/api/settings", {"auto_approve": True, "task_concurrency": 3})
    except Exception:  # noqa: BLE001 - the next flow reports a dead server
        pass


def _run_one(d: Dex, f: Flow, rid: str, call: Callable[[], str]) -> dict:
    t0 = time.time()
    try:
        comment = call()
        r = {"ok": True, "comment": comment}
    except Exception as e:  # noqa: BLE001 - every failure is a result
        tb = traceback.extract_tb(e.__traceback__)
        where = next((f"line {fr.lineno}" for fr in reversed(tb) if fr.filename == __file__), "")
        r = {"ok": False, "comment": f"{type(e).__name__}: {e} ({where})"}
    finally:
        settle(d)
    return {"id": rid, "title": f.title, "group": f.group, "tags": list(f.tags),
            "seconds": round(time.time() - t0, 1), **r}


def run_group(group: str, only: set[str] | None = None, models: list[str] | None = None) -> dict:
    """Start a QA dex for `group`, run its flows (those in `only`, if given), stop it."""
    started = time.time()
    if group == "models" and not models:
        raise SystemExit("the models group runs real models: name them with --models")
    server = Server(group, web=group == "browser", real=group == "models")
    results: list[dict] = []
    log = ""
    try:
        server.start()
        d = Dex(server)
        if group == "browser":
            results = run_browser(d, only)
        elif group == "models":
            results = run_models(d, models or [], only)
        for f in [f for f in FLOWS if f.group == group and (only is None or f.id in only)]:
            results.append(_run_one(d, f, f.id, lambda f=f: f.fn(d)))
    except Exception as e:  # noqa: BLE001 - the server itself did not start
        results.append({"id": f"{group}_server", "title": f"{group}: start a QA dex", "group": group, "ok": False,
                        "tags": [], "seconds": round(time.time() - started, 1), "comment": f"{e}"[:2000]})
    finally:
        log = server.log_tail(6000)
        server.cleanup()
    errors = [ln for ln in log.splitlines() if "Traceback" in ln or " ERROR " in ln]
    return {"group": group, "commit": commit(), "started": started, "seconds": round(time.time() - started, 1),
            "models": models or [], "passed": sum(r["ok"] for r in results), "total": len(results),
            "results": results, "server_errors": errors[-20:]}


def all_flows() -> list[Flow]:
    """Every flow, browser ones included (models flows once, without a model)."""
    browser = [Flow(i, t, "browser", lambda d: "", TAGS.get(i, ())) for i, t in BROWSER_FLOWS]
    return [*FLOWS, *browser, *MODEL_FLOWS]


def failed_ids(paths: list[Path]) -> set[str]:
    """The flows that failed in earlier results (group files, directories, or a report)."""
    return {r["id"] for r in report(paths)["results"] if not r["ok"]}


def select(groups: list[str], only: list[str] | None, tags: list[str] | None,
           failed: list[Path] | None) -> tuple[list[str], set[str] | None, list[str]]:
    """Which groups to start and which flows to run in them, and models named by failed ids."""
    wanted: set[str] | None = None
    models: list[str] = []
    if only or tags or failed:
        wanted = set(only or [])
        if tags:
            wanted |= {f.id for f in all_flows() if set(tags) & set(f.tags)}
        if failed:
            for rid in failed_ids(failed):
                wanted.add(rid)
                m = re.match(r"(.+)\[(.+)\]$", rid)
                if m and m.group(2) not in models:
                    models.append(m.group(2))
    base = {re.sub(r"\[.*\]$", "", x) for x in (wanted or set())}
    if "all" in groups:
        groups = [g for g in GROUPS if g != "models"]
    if not groups:
        by_id = {f.id: f.group for f in all_flows()}
        groups = [g for g in GROUPS if any(by_id.get(b) == g for b in base)]
        groups += sorted({b.split("_server")[0] for b in base if b.endswith("_server")} - set(groups))
    if wanted is not None:  # a failed `<group>_server` means the whole group again
        for b in list(base):
            if b.endswith("_server"):
                g = b[: -len("_server")]
                wanted |= {f.id for f in all_flows() if f.group == g}
    return groups, wanted, models


def report(paths: list[Path]) -> dict:
    """Aggregate group files (or directories of them) into one result list with the pass rate."""
    files: list[Path] = []
    for p in paths:
        files += sorted(p.glob("*.json")) if p.is_dir() else [p]
    groups = []
    for f in files:
        try:
            data = json.loads(f.read_text())
        except ValueError:
            continue
        if isinstance(data, dict) and "results" in data and "group" in data:
            groups.append(data)
    results = [r for g in groups for r in g["results"]]
    passed = sum(r["ok"] for r in results)
    return {"commit": groups[0]["commit"] if groups else commit(), "groups": [g["group"] for g in groups],
            "passed": passed, "failed": len(results) - passed, "total": len(results),
            "pass_rate": round(100 * passed / len(results), 1) if results else 0.0,
            "results": results,
            "server_errors": {g["group"]: g.get("server_errors", []) for g in groups if g.get("server_errors")}}


def markdown(rep: dict) -> str:
    lines = [f"# dex QA results — {rep['passed']}/{rep['total']} passed ({rep['pass_rate']}%)", "",
             f"Commit `{rep['commit']}`; groups: {', '.join(rep['groups'])}.", "",
             "| | Group | Flow | Time | Comment |", "|---|---|---|---|---|"]
    for r in sorted(rep["results"], key=lambda r: (r["ok"], r["group"])):
        comment = str(r["comment"]).replace("|", "\\|").replace("\n", " ")[:300]
        lines.append(f"| {'✅' if r['ok'] else '❌'} | {r['group']} | {r['title']} | {r['seconds']} s | {comment} |")
    tags: dict[str, list[int]] = {}
    for r in rep["results"]:
        for t in r.get("tags") or ["untagged"]:
            tags.setdefault(t, [0, 0])[0 if r["ok"] else 1] += 1
    if tags:
        lines += ["", "## By feature", "", "| Tag | Passed | Failed |", "|---|---|---|"]
        lines += [f"| {t} | {p} | {f} |" for t, (p, f) in sorted(tags.items())]
    failed = [r["id"] for r in rep["results"] if not r["ok"]]
    if failed:
        lines += ["", "Replay the failures: `<python> -m utils.qa run --failed <this directory>`"]
    if rep.get("server_errors"):
        lines += ["", "## Server errors seen", ""]
        for g, errs in rep["server_errors"].items():
            lines += [f"- **{g}**: " + "; ".join(e.strip()[:160] for e in errs[:5])]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="utils.qa", description="dex end-to-end QA")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--tags", nargs="*", help="only flows with these tags")
    r = sub.add_parser("run")
    r.add_argument("groups", nargs="*", choices=[*GROUPS, "all"],
                   help="groups to run; left out, the groups of the flows selected below")
    r.add_argument("--only", nargs="*", help="flow ids (a model flow as <id> or <id>[<model>])")
    r.add_argument("--tags", nargs="*", help="every flow with one of these tags")
    r.add_argument("--failed", nargs="*", type=Path, help="replay what failed in these results")
    r.add_argument("--models", help="comma-separated model ids for the models group (real tokens)")
    r.add_argument("--out", nargs="*", type=Path,
                   help="where to write results: a .json file (one group) or a directory; several allowed")
    rp = sub.add_parser("report")
    rp.add_argument("paths", nargs="+", type=Path)
    rp.add_argument("--out", type=Path, help="directory for results.md and results.json")
    a = ap.parse_args(argv)
    if a.cmd == "list":
        for g in GROUPS:
            flows = [f for f in all_flows() if f.group == g and (not a.tags or set(a.tags) & set(f.tags))]
            if flows:
                print(g)
            for f in flows:
                print(f"  {f.id} [{', '.join(f.tags)}]: {f.title}")
        return 0
    if a.cmd == "run":
        groups, wanted, failed_models = select(a.groups, a.only, a.tags, a.failed)
        models = [m for m in (a.models or "").split(",") if m] or failed_models
        if wanted is not None and not wanted:
            print("nothing selected")
            return 0
        if "models" in groups and not models:
            groups.remove("models")
            print("skipping the models group: it runs real models; name them with --models")
        failures = 0
        for g in groups:
            res = run_group(g, wanted, models if g == "models" else None)
            failures += res["total"] - res["passed"]
            print(json.dumps({"group": g, "passed": res["passed"], "total": res["total"], "seconds": res["seconds"]}))
            for x in res["results"]:
                print(f"  {'PASS' if x['ok'] else 'FAIL'} {x['id']}: {x['comment']}")
            for out in a.out or []:
                target = out if (len(groups) == 1 and out.suffix == ".json") else out / f"{g}.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(res, indent=1))
        return 0
    rep = report(a.paths)
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "results.json").write_text(json.dumps(rep, indent=1))
        (a.out / "results.md").write_text(markdown(rep))
    print(markdown(rep))
    return 0 if rep["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

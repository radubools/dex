"""Ideas mirrored to Linear, and Linear driving them (design/32_linear.md).

Every idea (a proposed power todo, design/24) in a project that maps to a
Linear project has one issue there, created in Backlog. From then on:

- dex -> Linear: approve -> Todo, reject -> Canceled, a run under way ->
  In Progress, finished and shipped -> Done, a failed run -> a comment.
- Linear -> dex: Todo approves the idea, Backlog takes approval back,
  Canceled (or Duplicate) rejects it and stops a run, Todo after a run ended
  (Done, failed or stopped) starts a follow-up attempt, approved: the run
  reads the issue's description and comments (`FOLLOWUP.md`) for what is
  asked now. An issue the operator creates in a mapped
  project, in Backlog or Todo, becomes an idea of its own. The issue's
  priority orders the approved ideas waiting to run.

A finished run ships (`ship.py`): its branch is pushed, a pull request opened,
the pull request's text posted to the issue, and the branch merged into the
repository's local `develop`.

The loop polls Linear (no webhooks: dex runs on a laptop with no public URL).
It runs only while the `linear:enabled` setting is on and a key is found: the
environment's LINEAR_API_KEY, else the last `export LINEAR_API_KEY=` in
~/.zshrc (dex-api's environment is kept clean, scripts/run_api.py, and a
restart is the only time it is read).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .changes import magnitude
from .models import Task, TaskState

if TYPE_CHECKING:
    from .db import Database
    from .queue import TaskManager

log = logging.getLogger("dex.linear")

URL = "https://api.linear.app/graphql"
TOKEN_URL = "https://api.linear.app/oauth/token"
#: What dex's app asks for: reading, and writing issues and comments.
APP_SCOPES = "read,write"
#: The app's token (client credentials, 30 days, no refresh token), kept between restarts.
TOKEN_FILE = Path.home() / ".dex" / "linear-token.json"
#: A token this close to expiring is replaced.
TOKEN_MARGIN_S = 86400.0
TICK_S = 30.0
#: The setting that turns the mirror on (scripts/backfill_linear_ideas.py --enable).
ENABLED = "linear:enabled"
#: The setting holding the newest `updatedAt` read from Linear.
CURSOR = "linear:cursor"
#: The setting holding the newest comment's `createdAt` read from Linear.
COMMENTS_CURSOR = "linear:comments-cursor"
#: The states an operator's comment moves an issue out of, to Todo: it is a
#: request (or a question) for dex, and Todo is what runs it. Not Todo or In
#: Progress: the issue is waiting to run or running, and the run reads it.
COMMENT_STARTS = ("Backlog", "In Review", "Done", "Canceled")
#: At most this many issues created per tick; the backfill script has no cap.
CREATE_PER_TICK = 100
BATCH = 50
CONFIG_FILE = Path.home() / ".dex" / "linear.json"
#: Where an issue links back to: the dex web UI as the operator reaches it.
DEX_URL = "http://radus-mac-studio.tail4c49c.ts.net:4318/"
#: At most this many issues given their dex link per tick (the first ticks
#: after this shipped link every issue made before it).
LINKS_PER_TICK = 20
#: Linear limits how fast attachments are made, apart from its hourly request
#: budget: when it says so, linking waits this long and the rest of the sync
#: carries on.
LINK_PAUSE_S = 600

#: dex project -> Linear project (by name). Projects not here are not mirrored.
PROJECTS = {
    "power": "dex", "dex": "dex",
    "ml": "ml-workshop", "romans": "romans", "chinese": "chinese", "games": "many-builders",
    "investments": "investments",
    "interviews": "interviews",
}
#: Linear project -> the dex project an issue made in Linear goes to, unless a
#: "dex project" label names another.
HOMES = {"dex": "dex", "ml-workshop": "ml", "romans": "romans", "chinese": "chinese",
         "many-builders": "games", "investments": "investments", "interviews": "interviews"}
#: Linear project -> the repository its code changes go to (ship.py).
REPOS = {"dex": "~/dex", "ml-workshop": "~/games", "romans": "~/games", "chinese": "~/games",
         "many-builders": "~/games"}

BACKLOG, TODO, IN_PROGRESS, IN_REVIEW, DONE, CANCELED, DUPLICATE = (
    "Backlog", "Todo", "In Progress", "In Review", "Done", "Canceled", "Duplicate")
#: The state each name stands for, should a team rename them.
STATE_TYPES = {BACKLOG: "backlog", TODO: "unstarted", IN_PROGRESS: "started", IN_REVIEW: "started", DONE: "completed",
               CANCELED: "canceled", DUPLICATE: "duplicate"}

#: An idea's severity (todos.SEVERITIES) as Linear priority: 1 urgent ... 4 low, 0 none.
PRIORITY = {"high": 2, "medium": 3, "low": 4, "incremental": 0}
SIZE_NAMES = ["≤1", "≤10", "≤100", "≤1k", "≤10k", "≤100k", "≤1M"]
CODE_GROUP, ASSET_GROUP, PROJECT_GROUP = "Code size", "Asset size", "dex project"

#: A run that ended: Todo in Linear starts a follow-up attempt.
ENDED = (TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED)
FOLLOWUP = "FOLLOWUP.md"
ANSWER = "ANSWER.md"
ANSWERED = "**dex's answer:**"
REJECTED = "REJECTED.md"
CANCELED_NOTE = "**dex canceled this:**"
QUESTION_NOTE = "**dex has a question:**"
ANSWERED_IN_DEX = "**Answered in dex:**"
#: How often a run waiting on a question reads its issue for a reply.
QUESTION_POLL_S = 15.0
PICKED_UP = "dex is running a follow-up,"
#: How the comments dex posts begin (ship.py, push), told apart from the operator's.
DEX_COMMENTS = ("**Pull request:**", "dex's run failed", "dex finished this", "dex could not ship",
                "Not merged locally", "Could not merge", PICKED_UP, ANSWERED, CANCELED_NOTE,
                QUESTION_NOTE, ANSWERED_IN_DEX)
ACTIVE = (TaskState.QUEUED, TaskState.RUNNING, TaskState.AWAITING_INPUT, TaskState.BLOCKED, TaskState.PAUSED)
#: dex's footer, as written and as Linear gives it back: it rewrites Markdown
#: it stores (`_a `b` c_` comes back as `*a* `b` *c*`, links in `<>`).
FOOTER = re.compile(r"\n*---\s*\n\s*[_*]?Mirrored from dex: task[_*]?\s*`([0-9a-f]+)`.*\Z", re.S)
#: What Linear's rewriting leaves alone: words, not spacing or emphasis.
_FORMATTING = re.compile(r"[\s*_`<>\\-]+")


def same_text(a: str, b: str) -> bool:
    """Whether two specs differ only in formatting (Linear's rewrite of one)."""
    return _FORMATTING.sub("", a) == _FORMATTING.sub("", b)


class LinearError(RuntimeError):
    pass


def _zshrc_var(name: str, zshrc: Path) -> str:
    """The last `export NAME=` in ~/.zshrc, unquoted."""
    try:
        lines = zshrc.read_text().splitlines()
    except OSError:
        return ""
    found = ""
    for line in lines:
        m = re.match(rf"\s*(?:export\s+)?{name}=(.*)$", line)
        if m:
            value = m.group(1).strip()
            if value[:1] in "\"'" and value[-1:] == value[:1]:
                value = value[1:-1]
            found = value.split()[0] if value else ""
    return found


def api_key(zshrc: Path = Path.home() / ".zshrc") -> str:
    """LINEAR_API_KEY from the environment, else ~/.zshrc's last export of it."""
    return os.environ.get("LINEAR_API_KEY") or _zshrc_var("LINEAR_API_KEY", zshrc)


@dataclass(frozen=True)
class AppCredentials:
    """dex's own Linear OAuth app: it acts as itself (the app user), so what it
    posts is told apart from what the operator writes by who wrote it."""
    client_id: str
    client_secret: str


def credentials(zshrc: Path = Path.home() / ".zshrc") -> str | AppCredentials | None:
    """How dex signs in to Linear: its app (LINEAR_CLIENT_ID and
    LINEAR_CLIENT_SECRET), else the operator's key (LINEAR_API_KEY). The
    environment wins over ~/.zshrc, so a test's key is never swapped for the
    app found there."""
    env_id, env_secret = os.environ.get("LINEAR_CLIENT_ID"), os.environ.get("LINEAR_CLIENT_SECRET")
    if env_id and env_secret:
        return AppCredentials(env_id, env_secret)
    if os.environ.get("LINEAR_API_KEY"):
        return os.environ["LINEAR_API_KEY"]
    client_id, secret = _zshrc_var("LINEAR_CLIENT_ID", zshrc), _zshrc_var("LINEAR_CLIENT_SECRET", zshrc)
    if client_id and secret:
        return AppCredentials(client_id, secret)
    return _zshrc_var("LINEAR_API_KEY", zshrc) or None


def _cached_token(client_id: str) -> str | None:
    try:
        data = json.loads(TOKEN_FILE.read_text())
    except (OSError, ValueError):
        return None
    if data.get("client_id") == client_id and float(data.get("expires_at", 0)) > time.time() + TOKEN_MARGIN_S:
        return data.get("access_token")
    return None


def _store_token(client_id: str, token: str, expires_in: float) -> None:
    with contextlib.suppress(OSError):
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(json.dumps({"client_id": client_id, "access_token": token,
                                          "expires_at": time.time() + expires_in}))
        TOKEN_FILE.chmod(0o600)


@dataclass
class Mapping:
    """Which dex projects go where; ~/.dex/linear.json may override any part."""
    team: str = "DEX"
    projects: dict[str, str] = field(default_factory=lambda: dict(PROJECTS))
    homes: dict[str, str] = field(default_factory=lambda: dict(HOMES))
    repos: dict[str, str] = field(default_factory=lambda: dict(REPOS))
    dex_url: str = DEX_URL

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> Mapping:
        mapping = cls()
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return mapping
        for key in ("team", "projects", "homes", "repos", "dex_url"):
            if key in data:
                setattr(mapping, key, data[key])
        return mapping

    def repo(self, linear_project: str) -> Path | None:
        path = self.repos.get(linear_project)
        return Path(path).expanduser() if path else None


class Client:
    """Linear's GraphQL API, signed in with the operator's key or as dex's app
    (a bearer token from the client-credentials grant, fetched and renewed here)."""

    def __init__(self, auth: str | AppCredentials | None, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.auth = auth
        self._http = httpx.AsyncClient(timeout=30, transport=transport,
                                       headers={"Content-Type": "application/json"})

    @property
    def as_app(self) -> bool:
        return isinstance(self.auth, AppCredentials)

    async def close(self) -> None:
        await self._http.aclose()

    async def _authorization(self, *, fresh: bool = False) -> str:
        if not isinstance(self.auth, AppCredentials):
            return self.auth or ""
        creds = self.auth
        token = None if fresh else _cached_token(creds.client_id)
        if token is None:
            response = await self._http.post(
                TOKEN_URL, data={"grant_type": "client_credentials", "scope": APP_SCOPES},
                auth=(creds.client_id, creds.client_secret),
                headers={"Content-Type": "application/x-www-form-urlencoded"})
            try:
                body = response.json()
            except ValueError:
                body = {}
            if response.status_code >= 400 or not body.get("access_token"):
                raise LinearError(f"Linear refused dex's app a token ({response.status_code}): "
                                  f"{str(body.get('error_description') or body.get('error') or response.text)[:200]}")
            token = body["access_token"]
            _store_token(creds.client_id, token, float(body.get("expires_in") or 30 * 86400))
        return f"Bearer {token}"

    async def gql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = {"query": query, "variables": variables or {}}
        response = await self._http.post(URL, json=payload, headers={"Authorization": await self._authorization()})
        if response.status_code == 401 and self.as_app:
            # The token was revoked or ran out early: one fresh one, once.
            response = await self._http.post(URL, json=payload,
                                             headers={"Authorization": await self._authorization(fresh=True)})
        try:
            body = response.json()
        except ValueError:
            raise LinearError(f"Linear answered {response.status_code}: {response.text[:200]}") from None
        if body.get("errors"):
            raise LinearError("; ".join(str(e.get("message")) for e in body["errors"])[:500])
        if response.status_code >= 400:
            raise LinearError(f"Linear answered {response.status_code}")
        return body.get("data") or {}


@dataclass
class Workspace:
    """The team's ids: its states, projects and the labels dex uses."""
    team_id: str
    states: dict[str, str]
    projects: dict[str, str]
    labels: dict[tuple[str, str], str]

    @property
    def project_names(self) -> dict[str, str]:
        return {v: k for k, v in self.projects.items()}

    @classmethod
    async def load(cls, client: Client, mapping: Mapping, *, create_labels: bool = True) -> Workspace:
        # Three queries: one asking for all of it is refused as too complex.
        data = await client.gql("""query($key: String!) {
          teams(filter: {key: {eq: $key}}) { nodes { id states { nodes { id name type } } } } }""",
                                {"key": mapping.team})
        teams = data["teams"]["nodes"]
        if not teams:
            raise LinearError(f"no Linear team with key {mapping.team}")
        team = teams[0]
        found = {s["name"]: s["id"] for s in team["states"]["nodes"]}
        by_type: dict[str, str] = {}
        for s in team["states"]["nodes"]:
            by_type.setdefault(s["type"], s["id"])
        states = {name: found.get(name) or by_type.get(kind, "") for name, kind in STATE_TYPES.items()}
        data = await client.gql("{ projects(first: 100) { nodes { id name } } }")
        projects = {p["name"]: p["id"] for p in data["projects"]["nodes"]}
        labels: dict[tuple[str, str], str] = {}
        after = None
        while True:
            data = await client.gql("""query($id: String!, $after: String) { team(id: $id) {
              labels(first: 100, after: $after) { nodes { id name parent { name } }
                pageInfo { hasNextPage endCursor } } } }""", {"id": team["id"], "after": after})
            page = data["team"]["labels"]
            labels.update({((lab.get("parent") or {}).get("name") or "", lab["name"]): lab["id"]
                           for lab in page["nodes"]})
            if not page["pageInfo"]["hasNextPage"]:
                break
            after = page["pageInfo"]["endCursor"]
        space = cls(team["id"], states, projects, labels)
        if create_labels:
            await space._ensure_labels(client, sorted(set(mapping.projects)))
        return space

    async def _ensure_labels(self, client: Client, dex_projects: list[str]) -> None:
        wanted = {CODE_GROUP: [f"code {n}" for n in SIZE_NAMES],
                  ASSET_GROUP: [f"assets {n}" for n in SIZE_NAMES],
                  PROJECT_GROUP: dex_projects}
        for group, names in wanted.items():
            parent = self.labels.get(("", group))
            if parent is None:
                parent = await self._label(client, group, None, is_group=True)
                self.labels[("", group)] = parent
            for name in names:
                if (group, name) not in self.labels:
                    self.labels[(group, name)] = await self._label(client, name, parent)

    async def _label(self, client: Client, name: str, parent: str | None, *, is_group: bool = False) -> str:
        data = await client.gql("""mutation($input: IssueLabelCreateInput!) {
          issueLabelCreate(input: $input) { issueLabel { id } } }""",
                                {"input": {"name": name, "teamId": self.team_id, "isGroup": is_group,
                                           **({"parentId": parent} if parent else {})}})
        return data["issueLabelCreate"]["issueLabel"]["id"]


# ------------------------------------------------------------------ the ideas


@dataclass
class Idea:
    """What an issue is made from: the task, its spec and what its manifest says.

    An idea with no SPEC.md (those made before `ideas/` moved lost theirs) has
    an empty spec and is not mirrored."""
    task: Task
    spec: str
    code: int | None = None
    assets: int | None = None
    severity: str | None = None


#: A spec that mentions dex is about dex, whichever project proposed it: the word
#: itself, or a path into its own code (`~/dex/assets` and `~/dex/ideas` are the
#: projects' content, not dex).
DEX_PATHS = re.compile(r"\bdex\b(?!/(?:assets|ideas)\b)|\bsrc/dex/|/dex/src/|\bdex/web/|\bweb/src/")
GAME_PATHS = re.compile(r"~/games\b|\bengine/|\bpublic/assets/|\b(?:chinese|romans|many-builders|model-workshop)/")


def linear_project_for(task: Task, spec: str, mapping: Mapping) -> str | None:
    """The Linear project an idea goes to: its dex project's, unless its spec is
    about dex itself, which goes to dex's (and ships to dex's repository)."""
    home = mapping.projects.get(task.project or "")
    if home is None:
        return None
    dex = mapping.projects.get("power", "dex")
    if home != dex and len(DEX_PATHS.findall(spec)) > len(GAME_PATHS.findall(spec)):
        return dex
    return home


def idea_files(task: Task, assets_dir: Path, default_project: str) -> Idea:
    directory = task.output_dir(assets_dir, default_project)
    try:
        spec = (directory / "SPEC.md").read_text(encoding="utf-8").strip()
    except OSError:
        spec = ""
    code = assets = severity = None
    try:
        tags = json.loads((directory / "manifest.json").read_text(encoding="utf-8")).get("tags") or []
    except (OSError, ValueError, AttributeError):
        tags = []
    for tag in tags:
        group, _, value = str(tag).partition(":")
        if group == "code-lines" and value[:-1].isdigit():
            code = int(value[:-1])
        elif group == "asset-lines" and value[:-1].isdigit():
            assets = int(value[:-1])
        elif group == "severity":
            severity = value.split()[-1] if value.split() else None
    return Idea(task, spec, code, assets, severity)


def idea_url(base: str, task: Task) -> str:
    """The idea in dex's Ideas view, open (web/src/navigation.ts `urlFor`)."""
    project = task.project or ""
    return (f"{base.rstrip('/')}/?project={project}&view=ideas"
            f"&package=ideas/{project}/{task.output_slug or task.slug}")


def footer(task: Task, base: str = DEX_URL) -> str:
    return (f"\n\n---\n_Mirrored from dex: task `{task.id}` in project `{task.project}` · "
            f"[open in dex]({idea_url(base, task)})_")


def strip_footer(description: str) -> tuple[str, str | None]:
    """The description without dex's footer, and the task id the footer names."""
    m = FOOTER.search(description or "")
    if not m:
        return (description or "").strip(), None
    return description[:m.start()].strip(), m.group(1)


def spec_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()[:16]


def desired_state(task: Task, shipped: bool, review: bool = False, rejected: bool = False) -> str:
    """The Linear state a task's dex state stands for. A run that only answered
    questions (`review`, ship.py) waits In Review for the operator; one that
    found the operator rejected it (`rejected`) is Canceled."""
    approval = (task.options or {}).get("approval")
    if task.state is TaskState.TODO:
        if approval == "rejected":
            return CANCELED
        if approval == "approved":
            # Sent back to wait for regular work, it is still under way.
            return IN_PROGRESS if task.started_at else TODO
        return BACKLOG
    if task.state in ACTIVE or task.state is TaskState.FAILED:
        return IN_PROGRESS
    if task.state is TaskState.SUCCEEDED:
        if not shipped:
            return IN_PROGRESS
        if rejected:
            return CANCELED
        return IN_REVIEW if review else DONE
    return CANCELED


def issue_input(idea: Idea, space: Workspace, linear_project: str, state: str,
                dex_url: str = DEX_URL) -> dict[str, Any]:
    task = idea.task
    labels = [space.labels.get((PROJECT_GROUP, task.project or ""))]
    if idea.code is not None:
        labels.append(space.labels.get((CODE_GROUP, f"code {SIZE_NAMES[min(idea.code, 6)]}")))
    if idea.assets is not None:
        labels.append(space.labels.get((ASSET_GROUP, f"assets {SIZE_NAMES[min(idea.assets, 6)]}")))
    return {
        "teamId": space.team_id,
        "projectId": space.projects.get(linear_project),
        "title": task.title,
        "description": idea.spec + footer(task, dex_url),
        "stateId": space.states[state],
        "priority": PRIORITY.get(idea.severity or "", 0),
        "labelIds": [label for label in labels if label],
    }


def size_label(lines: int) -> str:
    """For callers holding a line count rather than a magnitude."""
    return SIZE_NAMES[magnitude(lines)]


# ------------------------------------------------------------------ the store


@dataclass
class Row:
    task_id: str
    issue_id: str
    identifier: str
    url: str
    project: str | None
    pushed_state: str | None
    seen_state: str | None
    priority: int
    spec_hash: str | None
    failed_noted: int
    ship: dict[str, Any]
    dex_link: str | None = None
    #: The ids of the issue's comments some run of the idea has been shown (linear_context).
    seen_comments: list[str] = field(default_factory=list)


class LinearStore:
    def __init__(self, db: "Database") -> None:
        self.db = db

    async def rows(self) -> dict[str, Row]:
        records = await self.db.pool.fetch(f"SELECT {ROW_COLUMNS} FROM linear_issues")
        return {r["task_id"]: _row(r) for r in records}

    async def get(self, task_id: str) -> Row | None:
        r = await self.db.pool.fetchrow(f"SELECT {ROW_COLUMNS} FROM linear_issues WHERE task_id = $1", task_id)
        return _row(r) if r else None

    async def add(self, task_id: str, issue: dict[str, Any], state: str, priority: int, digest: str,
                  project: str | None) -> None:
        await self.db.pool.execute(
            """INSERT INTO linear_issues (task_id, issue_id, identifier, url, pushed_state, seen_state,
                                          priority, spec_hash, project)
               VALUES ($1, $2, $3, $4, $5, $5, $6, $7, $8)
               ON CONFLICT (task_id) DO UPDATE SET issue_id = EXCLUDED.issue_id,
                 identifier = EXCLUDED.identifier, url = EXCLUDED.url, project = EXCLUDED.project,
                 updated_at = now()""",
            task_id, issue["id"], issue["identifier"], issue["url"], state, priority, digest, project)

    async def update(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        names = list(fields)
        sets = ", ".join(f"{name} = ${i + 2}{'::jsonb' if name in JSON_COLUMNS else ''}" for i, name in enumerate(names))
        values = [json.dumps(fields[n]) if n in JSON_COLUMNS else fields[n] for n in names]
        await self.db.pool.execute(f"UPDATE linear_issues SET {sets}, updated_at = now() WHERE task_id = $1",
                                   task_id, *values)

    async def priorities(self, task_ids: list[str]) -> dict[str, int]:
        records = await self.db.pool.fetch(
            "SELECT task_id, priority FROM linear_issues WHERE task_id = ANY($1::text[])", task_ids)
        return {r["task_id"]: r["priority"] for r in records}

    async def issues_for(self, task_ids: list[str]) -> dict[str, dict[str, str]]:
        """Each task's issue, for the Ideas view: {identifier, url}."""
        records = await self.db.pool.fetch(
            "SELECT task_id, identifier, url FROM linear_issues WHERE task_id = ANY($1::text[])", task_ids)
        return {r["task_id"]: {"identifier": r["identifier"], "url": r["url"]} for r in records}

    async def remove(self, task_id: str) -> None:
        await self.db.pool.execute("DELETE FROM linear_issues WHERE task_id = $1", task_id)


JSON_COLUMNS = ("ship", "seen_comments")
ROW_COLUMNS = ("task_id, issue_id, identifier, url, project, pushed_state, seen_state, priority, spec_hash, "
               "failed_noted, ship, dex_link, seen_comments")


def _row(r: Any) -> Row:
    ship = r["ship"]
    if isinstance(ship, str):
        ship = json.loads(ship or "{}")
    seen = r["seen_comments"]
    if isinstance(seen, str):
        seen = json.loads(seen or "[]")
    return Row(r["task_id"], r["issue_id"], r["identifier"], r["url"], r["project"], r["pushed_state"],
               r["seen_state"], r["priority"], r["spec_hash"], r["failed_noted"], ship or {}, r["dex_link"],
               list(seen or []))


def rank_key(priority: int) -> int:
    """Urgent first, no priority last."""
    return priority if priority > 0 else 5


# ------------------------------------------------------------------ the sync

ISSUE_FIELDS = "id identifier url title description priority updatedAt state { name } project { name } labels { nodes { name parent { name } } }"


class LinearSync:
    def __init__(self, manager: "TaskManager", *, transport: httpx.AsyncBaseTransport | None = None,
                 mapping: Mapping | None = None) -> None:
        self.m = manager
        self.store = LinearStore(manager.tasks.db)
        self.mapping = mapping or Mapping.load()
        self._transport = transport
        self._loop: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._shipping: asyncio.Task[Any] | None = None
        self._upstream: Any = None
        self.status: dict[str, Any] = {"lastSync": None, "error": None}
        self._links_paused_until = 0.0

    # ----------------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._loop is None:
            self._loop = asyncio.create_task(self._run(), name="dex-linear")

    async def stop(self) -> None:
        for task in (self._loop, self._shipping):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._loop = None

    def wake(self) -> None:
        self._wake.set()

    async def enabled(self) -> bool:
        return bool(await self.m.settings.get(ENABLED, False)) and bool(credentials())

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), TICK_S)
            self._wake.clear()
            try:
                if await self.enabled():
                    await self.sync()
                    self.status = {"lastSync": time.time(), "error": None}
                    await self.follow_upstream()
            except Exception as exc:
                log.exception("the Linear mirror could not sync")
                self.status = {"lastSync": self.status.get("lastSync"), "error": str(exc)[:300]}

    async def follow_upstream(self) -> None:
        """GitHub's `main` into the local `main` and `develop` (upstream.py),
        never while a ship is under way. Only the live loop calls it: a test's
        sync() must not touch the real checkouts."""
        from .upstream import Upstream  # noqa: PLC0415

        if self._shipping is not None and not self._shipping.done():
            return
        if self._upstream is None:
            self._upstream = Upstream(self)
        try:
            await self._upstream.tick()
        except Exception:
            log.exception("could not follow GitHub's main")

    async def move_projects(self, *, dry_run: bool = False,
                            to: str | None = None) -> list[tuple[str, str, str]]:
        """Move each issue to the Linear project its dex project maps to now
        (or every game issue to `to`), and record it. Issues sent to dex because
        their spec is about dex stay there. Returns (identifier, from, to)."""
        client = self.client()
        try:
            space = await Workspace.load(client, self.mapping, create_labels=False)
            moves: dict[str, list[Row]] = {}
            for row in (await self.store.rows()).values():
                if row.project == "dex":
                    continue
                task = await self.m.tasks.get(row.task_id)
                target = to or (self.mapping.projects.get(task.project or "") if task else None)
                if target and target != row.project and target in space.projects:
                    moves.setdefault(target, []).append(row)
            done = []
            for target, rows in moves.items():
                for i in range(0, len(rows), BATCH):
                    chunk = rows[i:i + BATCH]
                    if not dry_run:
                        await client.gql("""mutation($ids: [UUID!]!, $input: IssueUpdateInput!) {
                          issueBatchUpdate(ids: $ids, input: $input) { success } }""",
                                         {"ids": [r.issue_id for r in chunk],
                                          "input": {"projectId": space.projects[target]}})
                        for r in chunk:
                            await self.store.update(r.task_id, project=target)
                    done += [(r.identifier, r.project or "", target) for r in chunk]
            return done
        finally:
            await client.close()

    def client(self) -> Client:
        return Client(credentials(), transport=self._transport)

    # ---------------------------------------------------------------- sync

    async def sync(self, *, create_limit: int | None = CREATE_PER_TICK, dry_run: bool = False) -> dict[str, int]:
        """Pull what changed in Linear, then push what changed in dex."""
        client = self.client()
        try:
            space = await Workspace.load(client, self.mapping, create_labels=not dry_run)
            counts = {"pulled": 0, "imported": 0} if dry_run else await self.pull(client, space)
            if not dry_run:
                counts["commented"] = await self._comments(client, space)
            counts.update(await self.push(client, space, create_limit=create_limit, dry_run=dry_run))
            if not dry_run:
                await self._ship_next(client, space)
            return counts
        finally:
            await client.close()

    async def ideas(self) -> list[Task]:
        """Every task mirrored, or to be: proposed power todos in a mapped project."""
        from .store import TASK_COLUMNS, task_from_row  # noqa: PLC0415

        rows = await self.m.tasks.db.pool.fetch(
            f"""SELECT {TASK_COLUMNS} FROM tasks
                WHERE scope = 'power' AND options->>'proposed' = 'true' AND project = ANY($1::text[])
                   OR id IN (SELECT task_id FROM linear_issues)
                ORDER BY created_at""", list(self.mapping.projects))
        return [task_from_row(r) for r in rows]

    async def push(self, client: Client, space: Workspace, *, create_limit: int | None,
                   dry_run: bool = False) -> dict[str, int]:
        rows = await self.store.rows()
        cfg = self.m.config
        to_create: list[tuple[Idea, str]] = []
        updated = noted = skipped = 0
        for task in await self.ideas():
            row = rows.get(task.id)
            if row is None:
                idea = idea_files(task, cfg.assets_dir, cfg.default_project)
                where = linear_project_for(task, idea.spec, self.mapping)
                if not idea.spec:
                    skipped += 1  # its spec is gone: nothing to run, nothing to mirror
                elif where in space.projects:
                    to_create.append((idea, where))
                continue
            desired = desired_state(task, bool(row.ship.get("done")), bool(row.ship.get("review")),
                                    bool(row.ship.get("rejected")))
            if desired != row.pushed_state:
                updated += 1
                if not dry_run:
                    await self._set_state(client, space, row, desired)
            if task.state is TaskState.FAILED and row.failed_noted < task.attempt:
                noted += 1
                if not dry_run:
                    await comment(client, row.issue_id,
                                  f"dex's run failed (attempt {task.attempt}): {(task.error or 'no reason given')[:1500]}"
                                  "\n\nMove the issue to **Todo** to run it again; a comment first says what to do differently.")
                    await self.store.update(task.id, failed_noted=task.attempt)
        if create_limit is not None:
            to_create = to_create[:create_limit]
        created = 0
        for start in range(0, len(to_create), BATCH):
            batch = []
            for idea, where in to_create[start:start + BATCH]:
                state = desired_state(idea.task, False)
                batch.append((idea, state, where, issue_input(idea, space, where, state, self.mapping.dex_url)))
            if dry_run:
                created += len(batch)
                continue
            data = await client.gql("""mutation($input: IssueBatchCreateInput!) {
              issueBatchCreate(input: $input) { issues { id identifier url } } }""",
                                    {"input": {"issues": [b[3] for b in batch]}})
            for (idea, state, where, made), issue in zip(batch, data["issueBatchCreate"]["issues"], strict=True):
                await self.store.add(idea.task.id, issue, state, made["priority"], spec_hash(idea.spec), where)
                await self._tag(idea.task, issue["identifier"])
                created += 1
        linked = 0 if dry_run else await self._link_back(client, create_limit)
        if not dry_run:
            await self._note_issues()
        return {"created": created, "updated": updated, "failures noted": noted, "skipped, no spec": skipped,
                "linked": linked}

    async def _note_issues(self) -> None:
        """Each idea carries its issue's address (`options["linear"]`), so the
        task panel can name the issue (and say Todo there approves it)."""
        for row in (await self.store.rows()).values():
            task = await self.m.tasks.get(row.task_id)
            if task is not None and row.url and (task.options or {}).get("linear") != row.url:
                await self.m.tasks.set_option(task.id, "linear", row.url)

    async def _link_back(self, client: Client, limit: int | None) -> int:
        """Each issue links to its idea in dex: an attachment, re-made when the
        address changes (`dex_url`)."""
        linked = 0
        if time.monotonic() < self._links_paused_until:
            return 0
        for row in (await self.store.rows()).values():
            task = await self.m.tasks.get(row.task_id)
            if task is None:
                continue
            url = idea_url(self.mapping.dex_url, task)
            if row.dex_link == url:
                continue
            if limit is not None and linked >= min(limit, LINKS_PER_TICK):
                break
            try:
                await client.gql("""mutation($issueId: String!, $url: String!, $title: String) {
                  attachmentLinkURL(issueId: $issueId, url: $url, title: $title) { success } }""",
                                 {"issueId": row.issue_id, "url": url, "title": "dex idea"})
            except LinearError as exc:
                if "ratelimit" not in str(exc).lower().replace(" ", ""):
                    raise
                log.info("Linear is rate-limiting attachments: linking waits %d s", LINK_PAUSE_S)
                self._links_paused_until = time.monotonic() + LINK_PAUSE_S
                break
            await self.store.update(row.task_id, dex_link=url)
            linked += 1
        return linked

    async def _set_state(self, client: Client, space: Workspace, row: Row, state: str) -> None:
        await client.gql("""mutation($id: String!, $input: IssueUpdateInput!) {
          issueUpdate(id: $id, input: $input) { success } }""", {"id": row.issue_id, "input": {"stateId": space.states[state]}})
        await self.store.update(row.task_id, pushed_state=state, seen_state=state)

    async def _tag(self, task: Task, identifier: str) -> None:
        """`linear:DEX-12` in the idea's manifest, so the Library shows where it is."""
        directory = task.output_dir(self.m.config.assets_dir, self.m.config.default_project)
        path = directory / "manifest.json"
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
        if not isinstance(manifest, dict):
            manifest = {}
        manifest.setdefault("title", task.title)
        manifest["tags"] = [t for t in manifest.get("tags") or [] if not str(t).startswith("linear:")] + [f"linear:{identifier}"]
        with contextlib.suppress(OSError):
            directory.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    async def pull(self, client: Client, space: Workspace) -> dict[str, int]:
        cursor = await self.m.settings.get(CURSOR, None)
        issues = await changed_issues(client, space.team_id, cursor)
        if not issues:
            return {"pulled": 0, "imported": 0}
        rows = {r.issue_id: r for r in (await self.store.rows()).values()}
        pulled = imported = 0
        for issue in issues:
            row = rows.get(issue["id"])
            if row is None:
                imported += await self._maybe_import(issue, space)
                continue
            pulled += 1
            await self._pulled(client, issue, row)
        newest = max(i["updatedAt"] for i in issues)
        await self.m.settings.set(CURSOR, newest)
        return {"pulled": pulled, "imported": imported}

    async def _comments(self, client: Client, space: Workspace) -> int:
        """The operator's new comments: each moves its issue to Todo, from
        Backlog, In Review, Done or Canceled, which runs it (`_apply`). Only while dex
        signs in as its own app: with the operator's key, dex's comments and
        the operator's are one user's, and dex would wake itself."""
        me = await dex_user(client)
        if me is None:
            return 0
        cursor = await self.m.settings.get(COMMENTS_CURSOR, None)
        if cursor is None:
            # From now on: comments made before dex had its app are not requests.
            await self.m.settings.set(COMMENTS_CURSOR, time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()))
            return 0
        data = await client.gql("""query($filter: CommentFilter) {
          comments(filter: $filter, first: 100, orderBy: createdAt) {
            nodes { id body createdAt user { id } issue { id state { name } } } } }""",
                                {"filter": {"createdAt": {"gt": cursor}, "issue": {"team": {"id": {"eq": space.team_id}}}}})
        found = sorted(data["comments"]["nodes"], key=lambda c: c["createdAt"])
        if not found:
            return 0
        rows = {r.issue_id: r for r in (await self.store.rows()).values()}
        moved = 0
        for c in found:
            issue = c.get("issue") or {}
            row = rows.get(issue.get("id"))
            state = (issue.get("state") or {}).get("name")
            if row is None or from_dex(c, me) or state not in COMMENT_STARTS:
                continue
            task = await self.m.tasks.get(row.task_id)
            if task is None:
                continue
            await self._apply(task, TODO, client, row)
            await self._set_state(client, space, row, TODO)
            row = await self.store.get(row.task_id) or row
            rows[row.issue_id] = row
            moved += 1
            # The issue is in Todo now: more comments on it this tick move nothing.
            issue["state"] = {"name": TODO}
            for later in found:
                if (later.get("issue") or {}).get("id") == row.issue_id:
                    later["issue"]["state"] = {"name": TODO}
        await self.m.settings.set(COMMENTS_CURSOR, found[-1]["createdAt"])
        return moved

    async def _pulled(self, client: Client, issue: dict[str, Any], row: Row) -> None:
        """One issue that changed in Linear: its state, priority and spec."""
        task = await self.m.tasks.get(row.task_id)
        if task is None:
            return
        state = (issue.get("state") or {}).get("name")
        fields: dict[str, Any] = {}
        if issue.get("priority") is not None and issue["priority"] != row.priority:
            fields["priority"] = int(issue["priority"])
        if state and state != row.seen_state:
            fields["seen_state"] = state
            await self._apply(task, state, client, row)
        spec, _ = strip_footer(issue.get("description") or "")
        digest = spec_hash(spec)
        if spec and digest != row.spec_hash and task.state is TaskState.TODO and not task.started_at:
            directory = task.output_dir(self.m.config.assets_dir, self.m.config.default_project)
            try:
                current = (directory / "SPEC.md").read_text(encoding="utf-8")
            except OSError:
                current = ""
            # Linear rewrites the Markdown it is given, and adding a link to an
            # issue changes it too: only an edit to the words is the operator's.
            if not same_text(strip_footer(current)[0], spec):
                with contextlib.suppress(OSError):
                    directory.mkdir(parents=True, exist_ok=True)
                    (directory / "SPEC.md").write_text(spec + "\n", encoding="utf-8")
            fields["spec_hash"] = digest
        await self.store.update(row.task_id, **fields)

    async def _apply(self, task: Task, state: str, client: Client, row: Row) -> None:
        """What the operator did in Linear, done to the idea in dex."""
        from .deps import Refused  # noqa: PLC0415
        from .todos import APPROVED, PENDING, REJECTED  # noqa: PLC0415

        todos = self.m.todos
        approval = (task.options or {}).get("approval")
        try:
            if state == TODO:
                if task.state is TaskState.TODO and approval != APPROVED:
                    await todos.decide(task.id, APPROVED, by="Linear")
                elif task.state in ENDED:
                    if task.state is TaskState.SUCCEEDED and not row.ship.get("done"):
                        # Still shipping: the follow-up would race it. Linear shows
                        # In Progress until it ships; move it to Todo after that.
                        log.info("%s moved to Todo while it ships: left alone", row.identifier)
                    else:
                        await self._follow_up(task, client, row)
            elif state == BACKLOG:
                if task.state is TaskState.TODO and approval != PENDING:
                    await todos.decide(task.id, PENDING, by="Linear")
            elif state in (CANCELED, DUPLICATE):
                if task.state is TaskState.TODO and approval != REJECTED:
                    await todos.decide(task.id, REJECTED, by="Linear")
                elif task.state in ACTIVE:
                    await self.m.cancel(task.id)
                    await self.m.tasks.set_option(task.id, "approval", REJECTED)
        except Refused as exc:
            log.info("Linear's %s for %s could not be applied: %s", state, task.slug, exc)

    async def _follow_up(self, task: Task, client: Client, row: Row, *, request: str | None = None,
                         ship: dict[str, Any] | None = None) -> None:
        """An idea whose run ended (Done, failed or stopped), moved to Todo: a
        follow-up attempt, approved, that runs as soon as the queue lets it.

        What the operator wants now is in the issue: an edited description, or
        (most often) a comment. The run reads both when it starts
        (`linear_context`, FOLLOWUP.md) and works out the request itself; the
        last attempt's report.md (PR.md, from older runs) and ANSWER.md move to
        `previous/attempt-<n>/` so a run that writes none cannot ship them again.

        dex starts one itself with a `request` (upstream.py, a pull request
        that conflicts with `main`): that is the request, not the comments.
        """
        directory = task.output_dir(self.m.config.assets_dir, self.m.config.default_project)
        attempt = task.attempt + 1
        previous = directory / "previous" / f"attempt-{task.attempt}"
        with contextlib.suppress(OSError):
            for name in ("PR.md", "report.md", ANSWER, REJECTED):
                if (directory / name).exists():
                    previous.mkdir(parents=True, exist_ok=True)
                    (directory / name).replace(previous / name)
        await self.m.tasks.set_option(task.id, "approval", "approved")
        # The attempt that is the follow-up (options hold text): later attempts are not.
        await self.m.tasks.set_option(task.id, "follow_up", str(attempt))
        await self.m.tasks.set_option(task.id, "follow_up_request", request or "")
        # Where the branch stands now: the follow-up ships a pull request only
        # if it adds commits of its own (ship.py), not for the last attempt's.
        head = await self._branch_head(row)
        await self.store.update(task.id, ship={**({"since": head} if head else {}), **(ship or {})})
        await self.m.tasks.set_state(task.id, TaskState.TODO, session_id=None, resumed_from=None,
                                     attempt=attempt, started_at=None, finished_at=None,
                                     error=None, activity="follow-up: moved to Todo in Linear", held=False)
        await comment(client, row.issue_id, f"{PICKED_UP} attempt {attempt}: " + (
            f"{request} It starts as soon as nothing else is running." if request else
            "it reads this issue's description and comments for what to change now, and starts as soon as "
            "nothing else is running."))
        self.m.todos.log(task.project or self.m.config.default_project,
                         f"follow-up from Linear {row.identifier}: attempt {attempt} of {task.title} ({task.slug})")
        self.m.todos.wake()

    async def _branch_head(self, row: Row) -> str | None:
        """The commit `dex/<issue>` is at in its repository, if it exists."""
        from .ship import git  # noqa: PLC0415

        repo = self.mapping.repo(row.project or "")
        if repo is None:
            return None
        code, out = await git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name(row.identifier)}")
        return out.strip() if code == 0 and out.strip() else None

    async def _maybe_import(self, issue: dict[str, Any], space: Workspace) -> int:
        """An issue made in Linear, in a mapped project: an idea of its own."""
        from .deps import POWER_SKILL  # noqa: PLC0415

        state = (issue.get("state") or {}).get("name")
        linear_project = (issue.get("project") or {}).get("name")
        if state not in (BACKLOG, TODO) or linear_project not in self.mapping.homes:
            return 0
        spec, footer_task = strip_footer(issue.get("description") or "")
        if footer_task and await self.m.tasks.get(footer_task) is not None:
            # dex made it and lost the answer before recording it: link it.
            task = await self.m.tasks.get(footer_task)
            await self.store.add(task.id, issue, state, int(issue.get("priority") or 0), spec_hash(spec),
                                 linear_project)
            return 0
        named = [lab["name"] for lab in (issue.get("labels") or {}).get("nodes") or []
                 if (lab.get("parent") or {}).get("name") == PROJECT_GROUP]
        project = next((n for n in named if self.mapping.projects.get(n) == linear_project),
                       self.mapping.homes[linear_project])
        title = issue.get("title") or issue["identifier"]
        thread = await self.m.graph.skill_thread(project, POWER_SKILL)
        task = await self.m.submit(
            f"{title}\n\nCarry out `SPEC.md` in your directory: it says what to change and why.",
            title=title[:80], slug=f"todo-{title}"[:60], thread_id=thread["id"], project=project,
            scope="power", state=TaskState.TODO,
            options={"todo": f"linear:{issue['identifier']}", "proposed": True,
                     "approval": "approved" if state == TODO else "pending"})
        directory = task.output_dir(self.m.config.assets_dir, self.m.config.default_project)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SPEC.md").write_text((spec or title) + "\n", encoding="utf-8")
        await self.store.add(task.id, issue, state, int(issue.get("priority") or 0), spec_hash(spec),
                             linear_project)
        await self._tag(task, issue["identifier"])
        self.m.todos.log(project, f"imported from Linear {issue['identifier']}: {task.title} ({task.slug})")
        self.m.todos.wake()
        return 1

    # ---------------------------------------------------------------- ship

    async def _ship_next(self, client: Client, space: Workspace) -> None:
        """Ship one finished idea at a time, in the background of the loop."""
        from . import ship  # noqa: PLC0415

        if self._shipping is not None and not self._shipping.done():
            return
        await ship.settle_merges(self)
        for task in await self.ideas():
            if task.state is not TaskState.SUCCEEDED:
                continue
            row = await self.store.get(task.id)
            if row is None or row.ship.get("done"):
                continue
            self._shipping = asyncio.create_task(ship.ship(self, task, row), name=f"dex-ship-{task.slug}")
            return

    async def ranked(self, tasks: list[Task]) -> list[Task]:
        """Approved ideas in the order to run them: Linear priority, then age."""
        priorities = await self.store.priorities([t.id for t in tasks]) if tasks else {}
        return sorted(tasks, key=lambda t: (rank_key(priorities.get(t.id, 0)), t.created_at))


async def issue_thread(client: Client, issue_id: str) -> dict[str, Any]:
    """An issue's description and its comments, oldest first."""
    data = await client.gql("""query($id: String!) { issue(id: $id) {
      description comments(first: 100) { nodes { id body createdAt user { id name } parent { id } } } } }""", {"id": issue_id})
    issue = data.get("issue") or {}
    comments = sorted((issue.get("comments") or {}).get("nodes") or [], key=lambda c: c.get("createdAt") or "")
    me = await dex_user(client)
    for c in comments:
        c["dex"] = from_dex(c, me)
    return {"description": strip_footer(issue.get("description") or "")[0], "comments": comments}


def from_dex(c: dict[str, Any], me: str | None = None) -> bool:
    """A comment dex posted: by dex's app user (`me`), or, from before dex had
    one or while it signs in with the operator's key, one that begins the way
    dex's comments do."""
    if me and ((c.get("user") or {}).get("id") == me):
        return True
    return (c.get("body") or "").lstrip().startswith(DEX_COMMENTS)


_ME: dict[str, str] = {}


async def dex_user(client: Client) -> str | None:
    """The id of dex's app user, when dex signs in as its app; None with the
    operator's key (dex then is the operator, and only its wording tells)."""
    if not isinstance(client.auth, AppCredentials):
        return None
    key = client.auth.client_id
    if key not in _ME:
        data = await client.gql("{ viewer { id } }")
        _ME[key] = (data.get("viewer") or {}).get("id") or ""
    return _ME[key] or None


def followup_text(task: Task, row: Row, thread: dict[str, Any], spec: str, previous: Path | None,
                  new: set[str], follow_up: bool, request: str = "") -> str:
    """FOLLOWUP.md: the issue's description and comments, for the run of `task`
    about to start, with the comments no run has been shown marked NEW."""
    if follow_up and request:
        lines = [
            f"# Follow-up: attempt {task.attempt}",
            "",
            f"dex started this attempt itself, on Linear issue {row.identifier} ({row.url}). The request:",
            "",
            f"> {request}",
            "",
            "Do that and only that; the comments below are for context, not requests.",
        ]
    elif follow_up:
        lines = [
            f"# Follow-up: attempt {task.attempt}",
            "",
            f"Linear issue {row.identifier} ({row.url}) was moved back to Todo after attempt {task.attempt - 1} "
            "ended. That is the operator approving another run. Find what they want now, from the comments "
            "marked NEW below and from any change to the description against SPEC.md, and do that, building "
            "on what the earlier attempt did rather than starting over."
            + (f" Its report.md is in `{previous}`." if previous else ""),
            "If nothing new is asked, finish what SPEC.md asks. Say in report.md which request "
            "you took this to be.",
        ]
    else:
        lines = [
            f"# Comments on {row.identifier}",
            "",
            f"The operator commented on Linear issue {row.identifier} ({row.url}), which mirrors this idea. "
            "Read the comments marked NEW before you start: they come before SPEC.md where they differ.",
        ]
    lines += [
        "",
        "**A rejection ends it.** If a NEW comment says plainly that this should not be done (it is "
        "rejected, not wanted, to be dropped), with no hesitation and no question about it, write why in "
        f"a sentence or two to `{REJECTED}` in your directory and do nothing else: no investigation, no "
        "change, no commit. dex replies with it on the issue and moves the issue to Canceled. A comment "
        "that only doubts the task (\"should we?\", \"maybe not\") is a question, not a rejection.",
        "",
        "**Questions come first.** If any NEW comment asks a question, answer the questions and do "
        "nothing else: investigate (read the code, run what you need) and write the answers to "
        f"`{ANSWER}` in your directory, plainly and with what you found to back them. Make no change and "
        "commit nothing, even where a comment or SPEC.md asks for one: dex posts the answer as a reply "
        "on the issue and moves it to In Review, and the operator moves it back to Todo once the "
        "questions are settled. Only when no NEW comment asks a question, carry out the request.",
        "",
        "## The issue's description now",
        "",
        thread["description"] or "(empty)",
    ]
    if spec.strip() and not same_text(strip_footer(spec)[0], thread["description"]):
        lines += ["", "## SPEC.md, as dex has it", "", strip_footer(spec)[0]]
    lines += ["", "## Comments, oldest first", ""]
    if not thread["comments"]:
        lines.append("(none)")
    for c in thread["comments"]:
        body = (c.get("body") or "").strip()
        who = "dex" if c.get("dex") else ((c.get("user") or {}).get("name") or "someone")
        tag = " · NEW" if c.get("id") in new else ""
        lines += [f"### {who} · {c.get('createdAt', '')}{tag}", "", body, ""]
    return "\n".join(lines).rstrip() + "\n"


async def linear_context(tasks: Any, task: Task, task_dir: Path, client: Client | None = None) -> Path | None:
    """FOLLOWUP.md for a mirrored idea's run about to start (prompts.power_prompt),
    or None when there is nothing to tell it.

    Every run, the first included, is shown the comments on its issue that no
    run of the idea has seen yet: a question asked before it was approved is
    answered by that run. A follow-up attempt gets the file in any case. The
    newest new comment's thread is where ship.py posts ANSWER.md
    (`reply_to` = "<attempt>:<comment id>").
    """
    if not task.is_power:
        return None
    try:
        store = LinearStore(tasks.db)
        row = await store.get(task.id)
    except Exception:
        return None
    if row is None:
        return None
    follow_up = str((task.options or {}).get("follow_up")) == str(task.attempt)
    path = task_dir / FOLLOWUP
    own = client is None
    try:
        client = client or Client(credentials())
        thread = await issue_thread(client, row.issue_id)
    except Exception as exc:
        log.warning("could not read %s's comments for its run: %s", row.identifier, exc)
        return path if follow_up and path.exists() else None
    finally:
        if own and client is not None:
            await client.close()
    seen = set(row.seen_comments)
    new = [c for c in thread["comments"] if c.get("id") not in seen and not c.get("dex")]
    if not follow_up and not new:
        path.unlink(missing_ok=True)  # an earlier attempt's: nothing in it is news
        return None
    try:
        spec = (task_dir / "SPEC.md").read_text(encoding="utf-8")
    except OSError:
        spec = ""
    previous = task_dir / "previous" / f"attempt-{task.attempt - 1}"
    task_dir.mkdir(parents=True, exist_ok=True)
    request = str((task.options or {}).get("follow_up_request") or "") if follow_up else ""
    path.write_text(followup_text(task, row, thread, spec, previous if previous.exists() else None,
                                  {c["id"] for c in new}, follow_up, request), encoding="utf-8")
    asked = newest_request(new)
    if asked:
        await tasks.set_option(task.id, "reply_to", f"{task.attempt}:{asked}")
    else:
        await tasks.drop_option(task.id, "reply_to")
    await store.update(task.id, seen_comments=sorted(seen | {c["id"] for c in thread["comments"] if c.get("id")}))
    return path


def reply_target(task: Task) -> str | None:
    """The comment this attempt's ANSWER.md replies to, if one was asked of it."""
    attempt, _, comment_id = str((task.options or {}).get("reply_to") or "").partition(":")
    return comment_id if comment_id and attempt == str(task.attempt) else None


async def comment(client: Client, issue_id: str, body: str, reply_to: str | None = None) -> str | None:
    """A comment on the issue; with `reply_to`, a reply in that comment's thread.
    Returns the new comment's id."""
    made: dict[str, Any] = {"issueId": issue_id, "body": body}
    if reply_to:
        made["parentId"] = reply_to
    data = await client.gql("""mutation($input: CommentCreateInput!) {
      commentCreate(input: $input) { success comment { id } } }""", {"input": made})
    return ((data.get("commentCreate") or {}).get("comment") or {}).get("id")


def question_text(question: str, options: list[str], link: str) -> str:
    """A run's question as a comment: numbered options, and where else to answer."""
    lines = [QUESTION_NOTE, "", question.strip()]
    if options:
        lines += [""] + [f"{n}. {o.strip()}" for n, o in enumerate(options, 1)]
    lines += ["", "Reply here with the number of an option, or in your own words; or answer it in "
              f"[dex]({link}). The run is waiting for the answer."]
    return "\n".join(lines)


def reply_answer(reply: str, options: list[str]) -> str:
    """What a reply on the issue answers: the option a bare number (or
    "option 2") names, else the reply as written, for the run to follow."""
    m = re.fullmatch(r"\s*(?:option\s*)?#?(\d+)[.)]?\s*", reply, re.I)
    if m and 1 <= int(m.group(1)) <= len(options):
        return options[int(m.group(1)) - 1]
    return reply.strip()


async def relay_question(tasks: Any, task: Task, question: str, options: list[str],
                         answer: Any, posted: dict[str, Any], client: Client | None = None,
                         poll_s: float | None = None) -> None:
    """Post a run's question to its idea's Linear issue, then read the issue
    every `QUESTION_POLL_S` for the operator's reply, and give the first one
    to `answer` (the parked question's future; dex's own answer may come
    first, and then this is cancelled). `posted` gets the question comment's
    id, so the caller can say on the issue that dex answered it instead."""
    try:
        store = LinearStore(tasks.db)
        row = await store.get(task.id)
    except Exception:
        return
    if row is None:
        return
    own = client is None
    client = client or Client(credentials())
    try:
        posted["issue_id"] = row.issue_id
        posted["id"] = await comment(client, row.issue_id,
                                     question_text(question, options, idea_url(Mapping.load().dex_url, task)))
        asked_at = time.time()
        while True:
            await asyncio.sleep(QUESTION_POLL_S if poll_s is None else poll_s)
            try:
                thread = await issue_thread(client, row.issue_id)
            except Exception as exc:
                log.info("could not read %s for a reply to the question: %s", row.identifier, exc)
                continue
            replies = [c for c in thread["comments"] if not c.get("dex") and (
                (c.get("parent") or {}).get("id") == posted["id"] or _after(c, asked_at))]
            if not replies:
                continue
            reply = replies[0]
            posted["answered_by_linear"] = True
            row = await store.get(task.id) or row
            await store.update(task.id, seen_comments=sorted(set(row.seen_comments) | {reply["id"]}))
            answer(reply_answer(reply.get("body") or "", options))
            return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("could not relay %s's question to Linear: %s", row.identifier, exc)
    finally:
        if own:
            await client.close()


def _after(c: dict[str, Any], since: float) -> bool:
    """A top-level comment made after `since` (a reply in another thread is about something else)."""
    from datetime import datetime  # noqa: PLC0415

    if (c.get("parent") or {}).get("id"):
        return False
    try:
        return datetime.fromisoformat((c.get("createdAt") or "").replace("Z", "+00:00")).timestamp() > since
    except ValueError:
        return False


async def answered_in_dex(posted: dict[str, Any], answer: str) -> None:
    """Say on the issue that the question it was asked was answered in dex."""
    if not posted.get("id") or posted.get("answered_by_linear"):
        return
    client = Client(credentials())
    try:
        await comment(client, posted["issue_id"], f"{ANSWERED_IN_DEX} {answer}", reply_to=posted["id"])
    except Exception as exc:
        log.info("could not note the answer on Linear: %s", exc)
    finally:
        await client.close()


def newest_request(new: list[dict[str, Any]]) -> str | None:
    """The thread (its top comment's id) of the newest of the operator's new
    comments: where a run's answer is posted."""
    if not new:
        return None
    c = new[-1]
    return (c.get("parent") or {}).get("id") or c.get("id")


def answer_text(directory: Path, name: str = ANSWER) -> str:
    """ANSWER.md, a run's reply to a question asked on its issue (or
    REJECTED.md, its reading of the operator rejecting the task)."""
    try:
        return (directory / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


async def changed_issues(client: Client, team_id: str, since: str | None) -> list[dict[str, Any]]:
    """Every issue of the team updated after `since` (all of them, the first time)."""
    out: list[dict[str, Any]] = []
    after = None
    flt: dict[str, Any] = {"team": {"id": {"eq": team_id}}}
    if since:
        flt["updatedAt"] = {"gt": since}
    while True:
        data = await client.gql(f"""query($filter: IssueFilter, $after: String) {{
          issues(filter: $filter, first: 100, after: $after, orderBy: updatedAt) {{
            nodes {{ {ISSUE_FIELDS} }} pageInfo {{ hasNextPage endCursor }} }} }}""",
                                {"filter": flt, "after": after})
        page = data["issues"]
        out.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return out
        after = page["pageInfo"]["endCursor"]


async def ship_brief(db: "Database", task: Task) -> dict[str, Any] | None:
    """What a mirrored idea's run is told about shipping (prompts.power_prompt), if anything."""
    if not task.is_power:
        return None
    try:
        row = await LinearStore(db).get(task.id)
    except Exception:
        return None
    if row is None:
        return None
    repo = Mapping.load().repo(row.project or "")
    if repo is None:
        return None
    return {"identifier": row.identifier, "url": row.url, "repo": str(repo), "branch": branch_name(row.identifier)}


def branch_name(identifier: str) -> str:
    """Linear links a pull request whose branch names the issue."""
    return f"dex/{identifier.lower()}"

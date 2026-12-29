"""HTTP API: submit work, watch it happen, read what came out."""

from __future__ import annotations

import re

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import secrets
import tempfile
import time
from collections.abc import AsyncIterator
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, Field

from .bus import EventBus
from . import widgets
from .deps import POWER_SKILL, Refused

#: An order-of-magnitude tag: `code-lines:2c` or `asset-lines:1a` (changes.py).
SIZE_TAG = re.compile(r"(code|asset)-lines:[0-6][ca]")
from .sql import build_sql_router
from .authn import (
    Access,
    build_access_dependency,
    build_admin_dependency,
    build_capability_dependency,
    build_router,
)
from .identity import (
    CAP_DESIGN,
    CAP_MANAGE_PROJECTS,
    CAP_RUN_TASKS,
    CAP_VIEW,
    IdentityStore,
)
from .config import CONFIG, MAX_WORKERS, PARALLEL_CONCURRENCY, SEQUENTIAL_CONCURRENCY, Config
from .db import Database, import_json_threads
from . import animation, antigravity, codex, kg, opencode
from . import designer, local_sources, skills, surveyor, tables, transcripts, uploads
from .feed import ReviewStore, discover
from .migrate import adopt_existing_project, ensure_design_thread, ensure_main_thread, tie_threads
from .router import Route, route_message
from .projects import ProjectStore
from .models import Event, TaskState
from .planner import Plan, plan_from_message
from .queue import SUBTREE_ACTIVE, TaskManager
from .store import (
    CostStore, PackageTagStore, SettingsStore, TaskMessageStore, TaskStore, ThreadStore,
    read_manifest_tags,
)
from .threads import ThreadMessage
from .runner import AUTH_HINT, credential_source, is_auth_error, manim_available
from .usage import PAUSE_AT, UsageWatcher, closest_limit
from .watcher import AssetWatcher, KINDS

log = logging.getLogger("dex.api")

PING_INTERVAL_S = 20.0

#: Offered in the model picker. The list is short on purpose: these are the
#: models worth running an agent on.
MODEL_CHOICES = [
    {"id": "claude-opus-5-5", "label": "Opus 5.5", "note": "most capable"},
    #: Where to switch when Opus's usage limits run out. Its running cost
    #: estimate is Fable 5's (pricing.py matches the id by prefix).
    {"id": "claude-fable-5-1", "label": "Fable 5.1", "note": "when Opus limits run out"},
    {"id": "claude-opus-5", "label": "Opus 5", "note": "previous Opus"},
    {"id": "claude-sonnet-5", "label": "Sonnet 5", "note": "faster, cheaper"},
    {"id": "claude-haiku-4-5", "label": "Haiku 4.5", "note": "cheapest"},
]
for _choice in MODEL_CHOICES:
    _choice.update(provider="claude", available=True)


async def _model_choices() -> list[dict[str, Any]]:
    """Claude's models, then the Antigravity ones the Google plan offers
    (design/27), then OpenCode Go's (design/28), then Codex's on the ChatGPT
    plan, every model at every effort it offers (design/29).

    Each list is a subprocess, read at most every ten minutes, and never on
    the event loop.
    """
    google, go, openai = await asyncio.gather(asyncio.to_thread(antigravity.choices),
                                              asyncio.to_thread(opencode.choices),
                                              asyncio.to_thread(codex.choices))
    return MODEL_CHOICES + google + go + openai


def _planning_model(model: str) -> str | None:
    """Planning and routing are one-shot calls, and once.py runs them on
    whichever harness the model lives on — the project's default model, Claude
    or OpenCode alike. An Antigravity or Codex model has no one-shot harness:
    those stay on the planner model (None)."""
    return None if antigravity.is_agy(model) or codex.is_codex(model) else model


def _person(user: Any) -> str | None:
    """The name the work of this sign-in is attributed to: the local username,
    else the email a Google account is known by. What `created_by` carries,
    and what a task's writes are signed with (the runner passes it on as
    `DEX_CREATED_BY`)."""
    return (user.username or user.email) if user else None

#: How hard a task thinks before it acts. More effort buys better work on a
#: hard problem and spends both wall-clock and tokens on an easy one — a
#: high-effort run put 122 seconds of thinking in front of its first token.
EFFORT_CHOICES = [
    {"id": "low", "label": "Low", "note": "fastest, least thinking"},
    {"id": "medium", "label": "Medium", "note": "brief deliberation"},
    {"id": "high", "label": "High", "note": "the usual default"},
    {"id": "xhigh", "label": "Extra high", "note": "slower, harder problems"},
    {"id": "max", "label": "Max", "note": "slowest and dearest"},
]
EFFORT_IDS = [choice["id"] for choice in EFFORT_CHOICES]

#: Far above any real thread, but bounded: a runaway thread should not be able
#: to make one request read the whole table.
THREAD_TASK_LIMIT = 10_000

#: What `/api/assets` will return as text. Everything else is binary and goes
#: through `/api/assets/raw`.
#:
#: This was eight suffixes, which meant a project producing a `player.html`
#: could not open its own deliverable: the viewer asked for it as text and got
#: 415. The rule is "would a person read this in an editor", not "did dex
#: think of it".
TEXT_SUFFIXES = {
    ".py", ".md", ".markdown", ".json", ".txt", ".toml", ".yaml", ".yml", ".cfg",
    ".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".csv", ".tsv", ".vtt", ".srt", ".xml", ".sql", ".sh", ".ini", ".rst",
    ".abc", ".ly",  # music projects: ABC notation and LilyPond are both text
    # Keep in step with `artifacts.KINDS`, which decides whether a written file
    # counts as an artifact at all: everything here should be there too, or the
    # watcher and runner ignore deliverables this viewer can render.
    # tests/test_artifacts.py enforces the two agree.
}


#: How long a framed page can keep loading what is beside it.
PAGE_TOKEN_S = 12 * 3600


# --------------------------------------------------------------- request models


class SubmitRequest(BaseModel):
    problem: str = Field(min_length=3)
    title: str | None = None
    slug: str | None = None
    thread_id: str | None = None
    project: str | None = None
    #: An existing package this rewrites; it writes into that directory rather
    #: than creating one beside it.
    updates: str | None = None
    #: The skill that makes it, when a plan named one: it runs in that skill's thread.
    skill: str = ""
    #: A package this task fills alongside its siblings. Unlike `updates` it
    #: need not exist yet. Ignored when `updates` is set: that one names a
    #: directory known to be there.
    package: str | None = None
    #: "package" (the default) or "project" for a uniform edit across every
    #: package the project already has. Anything else is read as "package":
    #: widening what a task may touch should take saying so exactly.
    scope: str = "package"
    #: Upload batches whose files this task may read as sources.
    uploads: list[str] = Field(default_factory=list)
    #: Where in that material this task's work is, as the survey anchored it:
    #: a page range of a PDF, a section of a document, a URL. Round-trips
    #: through the UI untouched — it is the survey's, not the browser's.
    anchor: dict[str, Any] | None = None


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    #: Which project to plan for. Falls back to the default when unset, so the
    #: planner is never left guessing what kind of work is wanted.
    project: str | None = None


class ConfirmRequest(BaseModel):
    """The plan the operator accepted, possibly edited in the UI."""

    tasks: list[SubmitRequest]
    thread_id: str | None = None
    #: Attachments from the message that produced this plan. Applied to every
    #: task in it: the operator attached them to the request, not to one task
    #: the planner happened to split out.
    uploads: list[str] = Field(default_factory=list)


class ThreadCreateRequest(BaseModel):
    title: str | None = None
    project: str | None = None


class WidgetResolveRequest(BaseModel):
    #: Asset paths, each relative to the assets root (project first).
    paths: list[str] = Field(default_factory=list, max_length=2000)


class AssetWriteRequest(BaseModel):
    #: Relative to the assets root (project first), like `GET /api/assets`.
    path: str = Field(min_length=1)
    #: UTF-8 text. Binary never goes through here.
    content: str


class ProjectCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = ""


class GuideRequest(BaseModel):
    text: str


class TodoDecision(BaseModel):
    decision: Literal["approved", "rejected"]


class IdeationRequest(BaseModel):
    force: bool = False


class IdeationSwitch(BaseModel):
    enabled: bool


class ThreadSkillRequest(BaseModel):
    skill: str | None = None


class ThreadMessageRequest(BaseModel):
    text: str = Field(min_length=1)
    #: Upload batches attached to this message.
    uploads: list[str] = Field(default_factory=list)


class SettingsRequest(BaseModel):
    """Every field optional: the UI sends only what changed."""

    auto_approve: bool | None = None
    #: Hold every generation task; chats and planning keep running.
    paused: bool | None = None
    #: Override dex's own hold when a Claude limit is nearly spent.
    limit_paused: bool | None = None
    task_concurrency: int | None = Field(default=None, ge=1, le=MAX_WORKERS)
    animation_speed: float | None = Field(default=None, ge=0.1, le=8.0)
    chat_concurrency: int | None = Field(default=None, ge=1, le=MAX_WORKERS)
    #: Whether tasks may propose promoting a helper into a project's `utils/`.
    utility_proposals: bool | None = None
    #: Whether a typed message may be moved where the router says it belongs.
    auto_route: bool | None = None
    auto_compact: bool | None = None
    #: A follow-up on a succeeded task starts from its summary (compaction).
    compact_follow_ups: bool | None = None
    #: One of EFFORT_IDS, or "" to fall back to the deployment default.
    effort: Literal["low", "medium", "high", "xhigh", "max", ""] | None = None
    model: str | None = None
    #: Per-project override, e.g. {"algorithms": "claude-sonnet-5"}.
    project_models: dict[str, str] | None = None
    #: Per-project switch: poll the dex-remote queue for it, e.g. {"ml": true}.
    project_remote: dict[str, bool] | None = None
    #: Per-skill override for the tasks in its threads, e.g. {"game-reading": "oc:qwen3.8-flash"};
    #: "" goes back to the project's or global model.
    skill_models: dict[str, str] | None = None


class TaskActionRequest(BaseModel):
    """One action, applied to every task named.

    A list rather than a path parameter because the UI collapses tasks by
    status: acting on a group of a hundred and thirty-seven would otherwise be
    a hundred and thirty-seven requests, and a half-applied action is worse
    than none.
    """

    ids: list[str] = Field(min_length=1, max_length=1000)
    action: Literal["pause", "resume", "restart", "archive"]


class SubtreeActionRequest(BaseModel):
    """Pause or resume a task and everything under it (`TaskStore.subtree`)."""

    action: Literal["pause", "resume"]


def subtree_counts(members: list[tuple[str, str]]) -> dict[str, Any]:
    """What a pause or a resume of a subtree would touch: how many in it are active, how
    many paused, and so whether each button applies."""
    active = sum(1 for _, state in members if state in SUBTREE_ACTIVE)
    paused = sum(1 for _, state in members if state == "paused")
    return {"tasks": len(members), "active": active, "paused": paused,
            "canPause": active > 0, "canResume": paused > 0}


class ReviewRequest(BaseModel):
    rating: Literal["again", "good", "easy"] = "good"


class TaskMessageRequest(BaseModel):
    text: str = Field(min_length=1)
    #: Upload batches attached to this note.
    uploads: list[str] = Field(default_factory=list)


class AnswerRequest(BaseModel):
    id: str
    answer: str


class ApprovalRequest(BaseModel):
    id: str
    decision: Literal["allow", "deny"]


# ------------------------------------------------------------------------- app


def _with_earned(tags: list[str], earned: list[str]) -> list[str]:
    """A package's tags and those its tasks earned. Actual sizes replace an estimate."""
    if any(SIZE_TAG.fullmatch(tag) for tag in earned):
        tags = [tag for tag in tags if not SIZE_TAG.fullmatch(tag)]
    return [*tags, *earned]


def _manifest_title(manifest: Path) -> str | None:
    """The name a package gives itself, when it gives one."""
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    # `title` first, then `pose` — yoga packages name themselves with the
    # latter, and either is the subject rather than the job that touched it.
    for key in ("title", "pose"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


async def _limit_status(settings: SettingsStore, model: str | None = None) -> dict[str, Any]:
    """What the UI shows about Claude usage: how close, and who decided.

    About the limits `model` (the default one) draws on: see `counts_for`.
    """
    snapshot = await settings.limit_snapshot()
    window, used = closest_limit(snapshot, model=model)
    override = await settings.get(SettingsStore.LIMIT_OVERRIDE)
    reading = (snapshot.get(window or "") or {}) if window else {}
    return {
        "paused": await settings.limit_paused(),
        # None when no run has reported yet: dex learns this only from the CLI
        # while a task is in flight, so a fresh install knows nothing.
        "utilization": used if window else None,
        # Whether that number came from the CLI or was inferred from a status.
        # Some plans never send `utilization`, and a made-up percentage shown
        # as a measurement would be worse than saying which state it is in.
        "measured": isinstance(reading.get("utilization"), (int, float)),
        "status": reading.get("status"),
        "window": window,
        "resetsAt": reading.get("resetsAt"),
        "pauseAt": PAUSE_AT,
        "model": model,
        "overridden": isinstance(override, dict),
        # What dex has spent finding this out, so polling is never invisible.
        "probe": await settings.get(SettingsStore.LIMIT_PROBE),
    }


def _without_gone_tasks(
    messages: list[dict[str, Any]], live: set[str]
) -> list[dict[str, Any]]:
    """Drop chips for tasks the thread no longer has.

    A "started N tasks" message stores a snapshot of each task as it was when
    the message was written, and the UI renders a chip from that snapshot when
    the store has nothing newer. So a task that was archived — or deleted —
    went on showing the state it had at the moment it was announced, usually
    `queued`, with no way to clear it: archiving appeared to do nothing at all.
    The thread's own task list is the authority on what still exists.
    """
    kept: list[dict[str, Any]] = []
    for message in messages:
        if message.get("kind") != "tasks":
            kept.append(message)
            continue
        data = message.get("data") or {}
        listed = data.get("tasks") or []
        remaining = [t for t in listed if isinstance(t, dict) and t.get("id") in live]
        if listed and not remaining:
            # Every task it announced is gone; the sentence describes nothing.
            continue
        kept.append({**message, "data": {**data, "tasks": remaining}})
    return kept


def create_app(config: Config = CONFIG) -> FastAPI:
    db = Database(config.database_url)
    bus = EventBus(db)
    tasks = TaskManager(config, bus, db)
    threads = ThreadStore(db)
    watcher = AssetWatcher(config, bus, tasks)
    # Holds work before a Claude limit runs out. `rebalance` is what a change
    # has to reach: it parks running work and stops the workers claiming, the
    # same path the operator's own pause takes.
    async def _pending_work() -> tuple[int, int]:
        """(running, waiting) — what decides whether a probe is worth paying for."""
        waiting = await db.pool.fetchval(
            "SELECT count(*) FROM tasks WHERE state IN ('queued', 'paused')"
        )
        return len(tasks.live), int(waiting or 0)

    # The default model's limits decide which windows hold work (see
    # `counts_for`): those named for one model hold only it, and every other
    # window holds every model, Fable included.
    async def _default_model() -> str:
        return await SettingsStore(db).model_for(None, config.model)

    usage = UsageWatcher(
        SettingsStore(db), bus, on_change=tasks.rebalance, pending=_pending_work,
        model=_default_model,
    )
    # A run the CLI just refused asks for the hold to be re-decided now, not
    # at the watcher's next pass.
    tasks.usage_recheck = usage.check
    # Tasks queued from the dex-remote page (remote.py): off unless
    # ~/.config/dex/remote.json exists and a project's switch is on.
    from .remote import RemoteBridge, setting_key as remote_key  # noqa: PLC0415

    bridge = RemoteBridge(config, db, tasks, threads)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await db.connect()
        await import_json_threads(db, config.threads_dir)
        await adopt_existing_project(db, config)
        if config.password_auth:
            # Something has to get the first admin in, and with password
            # sign-in on there is no env-var equivalent of DEX_ADMIN_EMAILS.
            # A no-op once any admin exists.
            seeded = await IdentityStore(db).ensure_seed_admin(
                config.seed_admin_username, config.seed_admin_password
            )
            if seeded is not None:
                log.warning(
                    "created the first admin: username %r, password %r — "
                    "dex will require a new password at first sign-in",
                    config.seed_admin_username, config.seed_admin_password,
                )
        await bus.start()
        await tasks.start()
        await watcher.start()
        await usage.start()
        await bridge.start()
        # Tasks from before `context_tokens` was kept get theirs from their
        # session transcripts, in the background: nothing waits on it.
        backfilling = asyncio.create_task(transcripts.backfill(TaskStore(db)))
        try:
            yield
        finally:
            backfilling.cancel()
            await bridge.stop()
            await usage.stop()
            await watcher.stop()
            await tasks.stop()
            await bus.stop()
            await db.close()

    app = FastAPI(title="dex", version="0.1.0", lifespan=lifespan)
    app.state.config = config
    app.state.bus = bus
    app.state.tasks = tasks
    app.state.threads = threads
    app.state.db = db
    # Exposed so a caller can re-index after writing manifests directly, which
    # is what the tests do and what a manual repair would need.
    app.state.watcher = watcher
    app.state.usage = usage

    # One dependency behind every route. It resolves the caller to an `Access`:
    # the service credential (DEX_TOKEN), a signed-in user with a role, or a
    # rejection. `guard` therefore now means "may use dex at all" everywhere it
    # already appeared, and project scoping is applied per route where the
    # project is actually known.
    access_dep = build_access_dependency(config, db)
    admin_only = [Depends(build_admin_dependency(access_dep))]
    # One dependency per capability. A route needs both halves: the capability
    # says *what* the caller may do, and `access.check(project)` in the body
    # says *where*. Neither implies the other -- an operator granted `music`
    # may queue a task there and may not rewrite its guide.
    view_dep = build_capability_dependency(access_dep, CAP_VIEW)
    run_dep = build_capability_dependency(access_dep, CAP_RUN_TASKS)
    design_dep = build_capability_dependency(access_dep, CAP_DESIGN)
    projects_dep = build_capability_dependency(access_dep, CAP_MANAGE_PROJECTS)

    # Reading is the floor: every role has `view`, so this is what `guard` has
    # always meant -- "signed in, with a role" -- said in terms of capability
    # rather than of nothing in particular.
    guard = [Depends(view_dep)]
    can_run = [Depends(run_dep)]
    can_design = [Depends(design_dep)]
    can_manage_projects = [Depends(projects_dep)]

    app.include_router(build_router(config, db, access_dep))

    # Read-only SQL for project widgets. A widget's frame has an opaque origin
    # and no session, so it cannot use any other route here; this one answers
    # with `Access-Control-Allow-Origin: *`, runs every query as the
    # `dex_readonly` role, and refuses anything that is not a single read.
    # Loopback only unless `allow_remote=True`, which would publish the
    # database to the network. A request dex-web's proxy relays is loopback
    # whatever its real caller was (DEX-428), so it carries `x-dex-web` and
    # must pass the same access check as every other route.
    app.include_router(build_sql_router(config.database_url, authenticate=access_dep))

    async def visible(access: Access) -> list[str]:
        """The project slugs this caller may see, in listing order."""
        return access.visible_projects([p.slug for p in await projects.list()])

    # Path-aware guards. FastAPI injects a path parameter into a dependency the
    # same way it does into a route, so these attach to `dependencies=[...]` and
    # the route bodies need no changes at all -- which is what makes covering
    # thirteen per-id routes a one-line edit each rather than thirteen new
    # signatures to get wrong.
    async def guard_task(task_id: str, access: Access = Depends(access_dep)) -> None:
        project = await db.pool.fetchval("SELECT project FROM tasks WHERE id = $1", task_id)
        if project is None:
            # Missing, or a task from before projects existed. Either way this
            # caller has no business with it unless they see everything.
            if not access.is_admin:
                raise HTTPException(status_code=404, detail="no such task")
            return
        access.check(project)

    async def guard_thread(thread_id: str, access: Access = Depends(access_dep)) -> None:
        project = await db.pool.fetchval("SELECT project FROM threads WHERE id = $1", thread_id)
        if project is None:
            if not access.is_admin:
                raise HTTPException(status_code=404, detail="no such thread")
            return
        access.check(project)

    async def guard_slug(slug: str, access: Access = Depends(access_dep)) -> None:
        """For routes whose path carries the project slug itself."""
        access.check(slug)

    task_guard = [Depends(access_dep), Depends(guard_task)]
    thread_guard = [Depends(access_dep), Depends(guard_thread)]
    slug_guard = [Depends(access_dep), Depends(guard_slug)]
    # The same path guards, but for a caller who must also hold a capability.
    # A task's project scopes *which* tasks; the capability decides whether
    # acting on one at all is this person's job.
    task_run_guard = [Depends(run_dep), Depends(guard_task)]
    thread_run_guard = [Depends(run_dep), Depends(guard_thread)]
    slug_design_guard = [Depends(design_dep), Depends(guard_slug)]
    slug_run_guard = [Depends(run_dep), Depends(guard_slug)]

    # ---------------------------------------------------------------- status

    @app.get("/api/health", dependencies=guard)
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "workspace": str(config.workspace),
            "assetsDir": str(config.assets_dir),
            "model": config.model,
            # The live limit, not a value fixed at startup: it is a setting,
            # and reporting the startup guess told the operator 3 while 6 were
            # running.
            "concurrency": await SettingsStore(db).concurrency(
                SettingsStore.TASK_CONCURRENCY
            ),
            "maxConcurrency": MAX_WORKERS,
            "manim": manim_available(),
            "autoApprove": await SettingsStore(db).auto_approve(),
            "project": config.default_project,
            "authenticated": credential_source() is not None,
            "authSource": credential_source(),
            "running": len(tasks.live),
            # Two ceilings, reported separately: generation work and chat work
            # no longer borrow slots from each other, so one number for both
            # would be a number neither pool obeys.
            "taskCapacity": await tasks.task_capacity(),
            "chatCapacity": await tasks.chat_capacity(),
            "chatsActive": tasks.chat_active,
            "paused": len(await tasks.tasks.paused(limit=50)),
            # Capacity is zero for the first half minute after a restart. Said
            # out loud, because otherwise it looks like a pause nobody set.
            "startingUp": tasks.starting_up,
            "graceSeconds": round(tasks.grace_remaining, 1),
            "database": _safe_dsn(config.database_url),
        }

    # ----------------------------------------------------------------- tasks

    projects = ProjectStore(db, config.assets_dir, config.workspace)
    package_tags = PackageTagStore(db)

    async def resolve_project(slug: str | None) -> str:
        """Fall back to the default project so every path has one."""
        if slug and await projects.get(slug):
            return slug
        return config.default_project

    #: Threads with a chat call in flight. `planning` is otherwise known only to
    #: the tab that started it, so a reload showed a still-thinking thread as
    #: idle until the reply landed.
    planning_threads: set[str] = set()

    @contextlib.contextmanager
    def _planning(thread_id: str) -> Any:
        planning_threads.add(thread_id)
        # `threadId` in the data, which is what the bus stores in the column and
        # what the UI reads — `Event` itself carries only a task id.
        bus.publish(Event(type="thread_busy", data={"threadId": thread_id, "busy": True}))
        try:
            yield
        finally:
            planning_threads.discard(thread_id)
            bus.publish(Event(type="thread_busy", data={"threadId": thread_id, "busy": False}))

    routed_turns: set[asyncio.Task[None]] = set()

    CHAT_ATTEMPTS = 3

    async def _with_retries(what: str, call: Callable[[], Awaitable[Any]]) -> Any:
        """Run a chat call, retrying a couple of times before giving up.

        Model calls fail transiently — a dropped connection, a rate limit, a
        truncated stream — and losing a whole planning turn to one of those is
        needless. An authentication failure is not transient, so it is raised
        on the first attempt rather than tried three times.
        """
        last: Exception | None = None
        for attempt in range(1, CHAT_ATTEMPTS + 1):
            try:
                return await call()
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                if is_auth_error(detail):
                    raise
                last = exc
                if attempt < CHAT_ATTEMPTS:
                    log.warning(
                        "%s failed (attempt %d/%d), retrying: %s",
                        what, attempt, CHAT_ATTEMPTS, detail,
                    )
                    await asyncio.sleep(attempt)  # a beat longer each time
        assert last is not None
        log.exception("%s failed after %d attempts", what, CHAT_ATTEMPTS, exc_info=last)
        raise last

    @app.get("/api/widgets", dependencies=guard)
    async def list_widgets(
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """The widgets on disk, and this project's rules for using them.

        Read fresh from disk on every call. That is what makes a newly built
        widget appear without a restart, and the cost is a handful of small
        file reads.
        """
        chosen = await resolve_project(project)
        access.check(chosen)
        # Scoped to the skills this project has enabled, at the versions it
        # pins: the listing should say what *this project* can open with, not
        # every version of every widget on disk.
        pins = skills.read_enabled(config.project_dir(chosen)).skills
        return {
            "project": chosen,
            "widgets": [w.to_json() for w in widgets.available(config.workspace, pins or None)],
            "rules": [r.to_json() for r in widgets.rules_for(config.assets_dir, chosen)],
        }

    @app.get(
        "/api/widgets/{skill}/{version}/{widget}/index.js", dependencies=guard
    )
    async def widget_bundle(skill: str, version: str, widget: str) -> FileResponse:
        """One widget's built ES module, straight out of its skill.

        The browser imports exactly this inside a sandboxed frame, so it is
        served as JavaScript and cached hard: the URL carries the bundle's
        mtime, so a rebuilt widget is a different URL and an unchanged one is
        never re-fetched.
        """
        found = widgets.bundle_path(config.workspace, skill, version, widget)
        if found is None:
            raise HTTPException(404, "no such widget")
        return FileResponse(
            found,
            media_type="text/javascript",
            headers={"cache-control": "private, max-age=31536000, immutable"},
        )

    @app.get("/api/widgets/resolve", dependencies=guard)
    async def resolve_widget(
        path: str = Query(...), access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Which widget opens `path`, if any.

        The project comes from the path's first segment rather than a parameter,
        because that is how every asset is addressed here -- and it means the
        same access check as the asset routes.
        """
        _check_asset_path(access, path)
        project = path.strip("/").split("/")[0] if path.strip("/") else ""
        widget = widgets.resolve(config.assets_dir, config.workspace, project, path)
        return {"widget": widget.to_json() if widget else None}

    @app.post("/api/widgets/resolve", dependencies=guard)
    async def resolve_widgets(
        body: WidgetResolveRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Which of `paths` a widget opens, and with which: {path: widget}.

        The batch form of the GET, for a package or task view that shows every
        widget-backed file at once. Each path gets the same access check.
        """
        for path in body.paths:
            _check_asset_path(access, path)
        found = widgets.resolve_many(config.assets_dir, config.workspace, body.paths)
        return {"widgets": {path: widget.to_json() for path, widget in found.items()}}

    @app.get("/api/projects", dependencies=guard)
    async def list_projects(access: Access = Depends(access_dep)) -> dict[str, Any]:
        allowed = set(await visible(access))
        listed = [p for p in await projects.list(by_viewed=True) if p.slug in allowed]
        # The default is only a default if the caller can actually open it;
        # otherwise the UI would boot into a project it cannot read.
        fallback = (
            config.default_project
            if config.default_project in allowed
            else (listed[0].slug if listed else None)
        )
        return {
            "projects": [p.to_json() for p in listed],
            "default": fallback,
        }

    @app.post("/api/projects", dependencies=can_manage_projects)
    async def create_project(body: ProjectCreateRequest) -> dict[str, Any]:
        """Creates the row, the directory, a starter guide, and a design thread."""
        project = await projects.create(body.name, body.description)
        await ensure_design_thread(db, projects, project.slug)
        await ensure_main_thread(db, project.slug)
        return {"project": project.to_json()}

    @app.delete("/api/projects/{slug}", dependencies=can_manage_projects)
    async def delete_project(slug: str) -> dict[str, bool]:
        if slug == config.default_project:
            raise HTTPException(409, "the default project cannot be deleted")
        return {"ok": await projects.delete(slug)}

    @app.get("/api/projects/{slug}/guide", dependencies=slug_guard)
    async def read_guide(slug: str) -> dict[str, Any]:
        project = await projects.get(slug)
        if project is None:
            raise HTTPException(404, "no such project")
        return {
            "project": project.to_json(),
            "path": str(projects.guide_path(slug)),
            "text": projects.read_guide(slug),
        }

    @app.put("/api/projects/{slug}/guide", dependencies=slug_design_guard)
    async def write_guide(slug: str, body: GuideRequest) -> dict[str, Any]:
        """Replaces the guide. Every later task reads it, including resumes."""
        if await projects.get(slug) is None:
            raise HTTPException(404, "no such project")
        projects.write_guide(slug, body.text)
        bus.publish(Event(type="guide", data={"project": slug}, project=slug))
        return {"ok": True, "text": projects.read_guide(slug)}

    @app.get("/api/projects/{slug}/skills", dependencies=slug_guard)
    async def project_skills(slug: str) -> dict[str, Any]:
        """The skills this project has on, for the design thread's picker.

        Narrower than `GET /api/skills`, which is the admin's list of
        everything: this is what *this* project reads, which is what somebody
        editing its instructions needs to see.
        """
        if await projects.get(slug) is None:
            raise HTTPException(404, "no such project")
        on = skills.read_enabled(config.project_dir(slug)).skills
        return {
            "skills": [
                {
                    **skill.to_json(),
                    "doc": (skill.path / "SKILL.md").is_file(),
                }
                for skill in skills.all_skills(config.workspace)
                if on.get(skill.name) == skill.version
            ]
        }

    @app.get("/api/skills/{name}/doc", dependencies=guard)
    async def read_skill_doc(
        name: str, version: str = Query(default="")
    ) -> dict[str, Any]:
        skill = skills.find(config.workspace, name, version)
        if skill is None:
            raise HTTPException(404, "no such skill")
        doc = skill.path / "SKILL.md"
        return {
            "name": skill.name,
            "version": skill.version,
            "path": str(doc),
            "text": doc.read_text(encoding="utf-8") if doc.is_file() else "",
        }

    @app.put("/api/skills/{name}/doc", dependencies=[Depends(design_dep)])
    async def write_skill_doc(
        name: str, body: GuideRequest, version: str = Query(default="")
    ) -> dict[str, Any]:
        """Edit a skill's instructions, by publishing a new version of it.

        Never in place. A published version is what some project is running on
        and what another install may have copied, and its version *is* a hash
        of its contents — editing it would leave the name describing something
        that no longer exists. So this forks, writes the fork, and publishes,
        which is the same path the design chat takes.
        """
        source = skills.find(config.workspace, name, version)
        if source is None:
            raise HTTPException(404, "no such skill")

        draft = skills.fork(config.workspace, name, source.version)
        (draft.path / "SKILL.md").write_text(body.text, encoding="utf-8")
        try:
            # Only this skill: a draft another conversation left on disk is
            # not this edit's to publish.
            done = skills.adopt(config.workspace, config.assets_dir, names={name})
        except skills.Collision as exc:
            raise HTTPException(409, str(exc)) from exc
        published = next((d for d in done if d[0] == name), None)
        if published is None:
            # The text was identical, so there was nothing to publish.
            return {"ok": True, "version": source.version, "moved": [], "text": body.text}
        _, new_version, moved = published
        log.info("published %s@%s from a guide edit, moved %s", name, new_version, moved)
        return {"ok": True, "version": new_version, "moved": moved, "text": body.text}

    @app.get("/api/settings", dependencies=guard)
    async def read_settings(access: Access = Depends(access_dep)) -> dict[str, Any]:
        settings = SettingsStore(db)
        if not access.can(CAP_MANAGE_PROJECTS):
            # Readable, but without the figures that describe projects they
            # cannot see. The menu renders; the spend panel is simply absent.
            return {
                "settings": await settings.all(),
                "costs": {},
                "tokens": {},
                "models": await _model_choices(),
                "efforts": EFFORT_CHOICES,
                "project": config.project,
                "defaultModel": config.model,
                "defaultEffort": config.effort,
                "readOnly": True,
            }
        return {
            "settings": await settings.all(),
            "costs": await CostStore(db).totals(),
            "tokens": await CostStore(db).token_totals(),
            "models": await _model_choices(),
            "efforts": EFFORT_CHOICES,
            "defaultEffort": config.effort,
            "project": config.project,
            "defaultModel": config.model,
            "running": len(tasks.live),
            # See `status`: a ceiling each, and neither moves the other.
            "taskCapacity": await tasks.task_capacity(),
            "chatCapacity": await tasks.chat_capacity(),
            "chatsActive": tasks.chat_active,
            "paused": len(await tasks.tasks.paused(limit=50)),
            # Everything the chat ceiling holds: planner calls in flight and the
            # design or survey turns running as tasks.
            "planning": tasks.chat_active,
            "limit": await _limit_status(settings, await settings.model_for(None, config.model)),
            "remote": bridge.status.to_json(),
        }

    @app.put("/api/settings", dependencies=can_manage_projects)
    async def write_settings(body: SettingsRequest) -> dict[str, Any]:
        settings = SettingsStore(db)
        released = moved = 0
        if body.auto_approve is not None:
            released = await tasks.set_auto_approve(body.auto_approve)
        if body.paused is not None:
            moved = await tasks.set_paused(body.paused)
        if body.utility_proposals is not None:
            await settings.set(SettingsStore.UTILITY_PROPOSALS, body.utility_proposals)
            # The loop only works in sequence: a promotion has to land before
            # the next task reads the index. An explicit task_concurrency in the
            # same request still wins — it is applied below, after this.
            await tasks.set_concurrency(
                SettingsStore.TASK_CONCURRENCY,
                SEQUENTIAL_CONCURRENCY if body.utility_proposals else PARALLEL_CONCURRENCY,
            )
            await tasks.rebalance()
        if body.auto_route is not None:
            await settings.set(SettingsStore.AUTO_ROUTE, body.auto_route)
        if body.auto_compact is not None:
            await settings.set(SettingsStore.AUTO_COMPACT, body.auto_compact)
        if body.compact_follow_ups is not None:
            await settings.set(SettingsStore.COMPACT_FOLLOW_UPS, body.compact_follow_ups)
        if body.effort is not None:
            # "" clears the override rather than storing an invalid effort.
            await settings.set(SettingsStore.EFFORT, body.effort or None)
        if body.limit_paused is not None:
            # Recorded as an override, not just a value: the watcher runs every
            # five minutes and would otherwise undo the operator's decision on
            # its next pass. It lasts as long as the limit window it was made
            # in, so one click cannot disable the guard permanently.
            window, _ = closest_limit(
                await settings.limit_snapshot(), model=await settings.model_for(None, config.model)
            )
            snapshot = await settings.limit_snapshot()
            resets_at = (snapshot.get(window or "") or {}).get("resetsAt")
            await settings.set(
                SettingsStore.LIMIT_OVERRIDE,
                {"paused": body.limit_paused, "until": resets_at},
            )
            await settings.set(SettingsStore.LIMIT_PAUSED, body.limit_paused)
            await tasks.rebalance()
        for key, value in (
            (SettingsStore.TASK_CONCURRENCY, body.task_concurrency),
            (SettingsStore.CHAT_CONCURRENCY, body.chat_concurrency),
        ):
            if value is not None:
                await tasks.set_concurrency(key, value)
        if body.model is not None:
            await settings.set(SettingsStore.MODEL, body.model)
            # Another model draws on other limits (Fable has its own): decide
            # the pause again now rather than at the watcher's next pass.
            await usage.check()
        if body.animation_speed is not None:
            await settings.set(SettingsStore.ANIMATION_SPEED, body.animation_speed)
        for project, model in (body.project_models or {}).items():
            await settings.set(SettingsStore.project_model_key(project), model)
        for skill, model in (body.skill_models or {}).items():
            await settings.set(SettingsStore.skill_model_key(skill), model)
        for project, on in (body.project_remote or {}).items():
            await settings.set(remote_key(project), bool(on))
        if body.project_remote:
            bridge.wake()

        current = await settings.all()
        bus.publish(Event(type="settings", data={"settings": current}))
        return {
            "settings": current,
            "limit": await _limit_status(settings, await settings.model_for(None, config.model)),
            "costs": await CostStore(db).totals(),
            # How many parked approvals the change immediately let through.
            "released": released,
            # How many tasks the pause parked, or the resume put back.
            "moved": moved,
        }

    @app.get("/api/dag", dependencies=guard)
    async def task_graph(
        project: str | None = Query(default=None),
        since: float | None = Query(default=None, description="epoch seconds: the tasks created from then"),
        until: float | None = Query(default=None, description="epoch seconds: ... until then (default now)"),
        lineage: bool = Query(default=True, description="include the dotted lineage links"),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """A project's task graph: tasks and what waits on what (deps.py).

        Without `since`, the active part; with it, the tasks created in that window.
        """
        name = await resolve_project(project)
        access.check(name)
        graph = await tasks.graph.store.graph(name, since=since, until=until, lineage=lineage)
        return {"project": name, "since": since, "until": until, **graph}

    @app.get("/api/kg", dependencies=guard)
    async def knowledge_graph(
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """A project's knowledge graph: the ontology skill's entities as nodes
        and its relations as edges, in the task graph's own shapes, so the one
        board draws both. A project whose graph is not there yet (no database,
        no schema) comes back empty, with a `message` saying so."""
        name = await resolve_project(project)
        access.check(name)
        dsn = await kg.dsn_for(SettingsStore(db), config, name)
        graph = await kg.graph(dsn)
        if graph is None:
            return {"project": name, "nodes": [], "edges": [],
                    "message": "This project has no knowledge graph yet — it fills as tasks write to it."}
        return {"project": name, **graph}

    @app.get("/api/feed", dependencies=guard)
    async def feed(
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """Topics for the review feed, ordered by what is closest to due."""
        name = await resolve_project(project)
        access.check(name)
        topics = await ReviewStore(db).order(name, discover(config.project_dir(name), name))
        return {
            "project": name,
            "projects": [p.slug for p in await projects.list()],
            "topics": [t.to_json() for t in topics],
        }

    @app.post("/api/feed/{slug}/reviewed", dependencies=can_run)
    async def reviewed(
        slug: str,
        body: ReviewRequest,
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """Record that a topic was shown, and reschedule it."""
        chosen = await resolve_project(project)
        access.check(chosen)
        return {"review": await ReviewStore(db).record(chosen, slug, body.rating)}

    # ---------------------------------------------------------------- skills

    @app.get("/api/skills", dependencies=admin_only)
    async def list_skills() -> dict[str, Any]:
        """Every skill, its versions, and which version each project is on.

        Grouped by name rather than one entry per version: an install that has
        published a skill ten times has one capability, not ten, and a list
        that showed ten rows would bury the one thing an operator acts on.
        The versions ride along for the dropdown.

        Admin-only, like costs and user administration: enabling a skill
        changes what every task in a project may import.
        """
        slugs = [p.slug for p in await projects.list()]
        on: dict[str, dict[str, str]] = {}
        for slug in slugs:
            for name, version in skills.read_enabled(config.project_dir(slug)).skills.items():
                on.setdefault(name, {})[slug] = version

        grouped: dict[str, list[Any]] = {}
        for skill in skills.all_skills(config.workspace):
            grouped.setdefault(skill.name, []).append(skill)

        listed = []
        for name, versions in sorted(grouped.items()):
            # Newest first, so the dropdown opens on the current version and
            # follows a publish without anybody choosing again.
            versions.sort(key=lambda s: s.updated, reverse=True)
            listed.append({
                "name": name,
                "description": versions[0].description,
                "current": versions[0].version,
                "versions": [s.to_json() for s in versions],
                # Which version each project is on, if any.
                "projects": on.get(name, {}),
            })
        return {"projects": slugs, "skills": listed}

    @app.post("/api/skills/{name}/projects/{slug}", dependencies=admin_only)
    async def enable_skill(
        name: str, slug: str, version: str = Query(default="")
    ) -> dict[str, Any]:
        return await _set_skill(name, slug, version, on=True)

    @app.delete("/api/skills/{name}/projects/{slug}", dependencies=admin_only)
    async def disable_skill(
        name: str, slug: str, version: str = Query(default="")
    ) -> dict[str, Any]:
        return await _set_skill(name, slug, version, on=False)

    async def _set_skill(
        name: str, slug: str, version: str, *, on: bool
    ) -> dict[str, Any]:
        """Turn one version of one skill on or off for a project.

        Enabling a version replaces whatever version of that name was on:
        a project is on one version of a skill, and moving between them is
        what the version in the directory name exists for.
        """
        if await projects.get(slug) is None:
            raise HTTPException(404, "no such project")
        if skills.find(config.workspace, name, version) is None:
            raise HTTPException(404, "no such skill")

        project_dir = config.project_dir(slug)
        current = dict(skills.read_enabled(project_dir).skills)
        if on:
            current[name] = version
        else:
            current.pop(name, None)
        try:
            now = skills.materialise(
                config.workspace, project_dir, list(current), versions=current
            )
        except skills.Collision as exc:
            # Named, not resolved: two skills claiming one module is a rename,
            # and guessing a winner would hide which one is in use.
            raise HTTPException(409, str(exc)) from exc
        log.info("%s skill %s for %s", "enabled" if on else "disabled", name, slug)
        if name == "power":
            await tasks.todos.skill_changed(slug, on)
        return {"project": slug, "skills": now.skills}

    @app.get("/api/skills/{name}/export", dependencies=admin_only)
    async def export_skill(name: str, version: str = Query(default="")) -> Response:
        """One version of one skill, as a `.tar.gz` to carry to another install.

        The selected version, not the current one: the point of downloading a
        skill is often that you want the version a project is actually running
        rather than the newest one on disk.
        """
        skill = skills.find(config.workspace, name, version)
        if skill is None:
            raise HTTPException(404, "no such skill")
        blob = skills.export(skill)
        log.info("exported skill %s v%s (%d bytes)", skill.name, skill.version, len(blob))
        return Response(
            content=blob,
            media_type="application/gzip",
            headers={
                "content-disposition":
                    f'attachment; filename="{skills.archive_name(skill)}"',
            },
        )

    @app.post("/api/skills/import", dependencies=admin_only)
    async def import_skill(file: UploadFile = File(...)) -> dict[str, Any]:
        """Take an exported skill and put it on disk as a version of its own.

        It is enabled for nothing. A version arriving is not a decision to run
        it, and the whole reason versions coexist is that the operator picks
        when — trying it in one project before the rest follow.
        """
        blob = await file.read()
        if len(blob) > uploads.MAX_BYTES:
            raise HTTPException(413, "archive too large")
        try:
            got = skills.import_archive(config.workspace, blob)
        except skills.Collision as exc:
            raise HTTPException(400, str(exc)) from exc
        log.info(
            "imported skill %s v%s (%s)",
            got.skill.name, got.skill.version, "new" if got.fresh else "already here",
        )
        return {
            "name": got.skill.name,
            "version": got.skill.version,
            "description": got.skill.description,
            "fresh": got.fresh,
        }

    @app.get("/api/costs", dependencies=admin_only)
    async def costs(
        period: str = Query(default="week"),
        granularity: str = Query(default="day"),
        group: str = Query(default="model"),
        projects: str | None = Query(default=None),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        store = CostStore(db)
        chosen = [p for p in (projects or "").split(",") if p] or None
        return {
            "totals": await store.totals(chosen),
            "series": await store.series(period, granularity, group, chosen, offset),
            "lines": await store.line_series(period, granularity, group, chosen, offset),
            "coverage": await store.coverage(period, chosen, granularity, offset),
            "projects": await store.projects(),
            "earliest": await store.earliest(chosen),
            "offset": offset,
            "period": period,
            "granularity": granularity,
            "group": group,
        }

    @app.get("/api/costs/tasks", dependencies=admin_only)
    async def cost_tasks(
        period: str = Query(default="week"),
        granularity: str = Query(default="day"),
        group: str = Query(default="model"),
        projects: str | None = Query(default=None),
        offset: int = Query(default=0, ge=0),
        bucket: str | None = Query(default=None),
        series: list[str] | None = Query(default=None),
        source: str = Query(default="usage"),
        sort: str = Query(default="cost"),
        page: int = Query(default=0, ge=0),
        limit: int = Query(default=25, ge=1, le=100),
    ) -> dict[str, Any]:
        """The tasks behind a slice of `/api/costs`: the same period, group and
        projects, narrowed to one bucket (its start, as the chart's `bucket`)
        and to some of the group's series (`series`, repeated). A page at a
        time, largest cost first unless `sort` says otherwise."""
        chosen = [p for p in (projects or "").split(",") if p] or None
        at = None
        if bucket:
            try:
                at = datetime.fromisoformat(bucket)
            except ValueError as exc:
                raise HTTPException(400, f"bucket is not a time: {bucket}") from exc
            if at.tzinfo is None:
                raise HTTPException(400, "bucket needs its offset, as /api/costs sends it")
        return await CostStore(db).slice_tasks(
            period, granularity, group, chosen, offset,
            at=at, series=[s for s in series or [] if s] or None,
            source=source, sort=sort, page=page, limit=limit,
        )

    @app.get("/api/tasks", dependencies=guard)
    async def list_tasks(access: Access = Depends(access_dep)) -> dict[str, Any]:
        allowed = None if access.is_admin else set(await visible(access))
        return {
            "tasks": [
                tasks.merge_live(t).to_json(config.assets_dir)
                for t in await tasks.tasks.list()
                if allowed is None or t.project in allowed
            ]
        }

    @app.post("/api/uploads", dependencies=can_run)
    async def upload_sources(
        files: list[UploadFile] = File(...),
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """Store files for a task to read as sources.

        One batch per call, so several files chosen together stay together and
        a brief can name them as one set. Nothing is parsed here: what a PDF or
        a recording means is the agent's problem, and guessing at it now would
        only be a guess that has to be right.
        """
        chosen = await resolve_project(project)
        access.check(chosen)
        target = config.project_datasets(chosen)
        stored: list[uploads.Upload] = []
        for item in files:
            data = await item.read()
            if not data:
                continue
            if len(data) > uploads.MAX_BYTES:
                raise HTTPException(
                    413,
                    f"{item.filename or 'file'} is "
                    f"{len(data) / 1_048_576:.0f} MB; the limit is "
                    f"{uploads.MAX_BYTES // 1_048_576} MB",
                )
            stored.append(uploads.store(target, item.filename or "attachment", data))
        if not stored:
            raise HTTPException(400, "no files were uploaded")
        log.info("stored %d source file(s) in %s", len(stored), target)
        return {
            "project": chosen,
            "directory": str(target),
            "files": [u.to_json() for u in stored],
        }

    @app.get("/api/datasets", dependencies=guard)
    async def list_sources(
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """What is in a project's data directory, for the preview pane."""
        chosen = await resolve_project(project)
        access.check(chosen)
        root = config.project_datasets(chosen)
        files = [
            {"name": f.name, "bytes": f.stat().st_size, "mtime": f.stat().st_mtime}
            for f in sorted(root.glob("*"))
            if f.is_file() and not f.name.startswith(".")
        ]
        # Linked directories are listed apart from the files. They are not
        # uploads and there is nothing to preview — what matters about one is
        # where it points and whether it can still be read.
        return {
            "project": chosen,
            "files": files,
            "linked": [link.to_json() for link in local_sources.links(root)],
        }

    @app.delete("/api/datasets/links/{name}", dependencies=admin_only)
    async def remove_link(name: str, project: str | None = Query(default=None)) -> dict[str, Any]:
        """Drop a linked directory from a project.

        Admin-only, like enabling a skill: it changes what every task in the
        project can read. Only the link goes — the directory it pointed at is
        the operator's own and is not dex's to delete.
        """
        chosen = await resolve_project(project)
        if not local_sources.unlink(config.project_datasets(chosen), name):
            raise HTTPException(404, "no such linked source")
        return {"project": chosen, "removed": name}

    async def _table(target: Path, sheet: str | None, offset: int, limit: int, full: bool) -> dict[str, Any]:
        """A page of a data file. In a thread: the first read of a large one scans it."""
        if not target.is_file() or not tables.readable(target):
            raise HTTPException(415, "not a table")
        try:
            return await asyncio.to_thread(tables.read_page, target, sheet=sheet, offset=offset, limit=limit, full=full)
        except tables.Unreadable as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/datasets/table", dependencies=guard)
    async def source_table(
        name: str = Query(...),
        project: str | None = Query(default=None),
        sheet: str | None = Query(default=None),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=tables.MAX_LIMIT),
        full: bool = Query(default=False, description="cells whole, for the cell someone opened"),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """One page of an uploaded data file."""
        chosen = await resolve_project(project)
        access.check(chosen)
        found = uploads.resolve(config.project_datasets(chosen), [name])
        if not found:
            raise HTTPException(404, "not a file in this project's data")
        return await _table(found[0].path, sheet, offset, limit, full)

    @app.get("/api/datasets/raw", dependencies=guard)
    async def raw_source(
        name: str = Query(...),
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> FileResponse:
        """One uploaded source file, for the viewer to render.

        Served inline rather than as an attachment: the point is that the
        browser shows the PDF in a frame, and a `content-disposition:
        attachment` header makes it download instead. The name is re-resolved
        against the project's own directory, so a `../` in it reaches nothing.
        """
        chosen = await resolve_project(project)
        access.check(chosen)
        root = config.project_datasets(chosen)
        found = uploads.resolve(root, [name])
        if not found:
            raise HTTPException(404, "not a file in this project's data")
        target = found[0].path
        media_type, _ = mimetypes.guess_type(target.name)
        return FileResponse(
            target,
            media_type=media_type or "application/octet-stream",
            # Both halves matter. Without `filename` starlette writes no
            # content-disposition at all, so a download has no name to save
            # under; with it but without `inline` the default is `attachment`,
            # and the frame downloads the PDF instead of rendering it. The
            # filename itself may be non-ASCII, which starlette encodes.
            filename=target.name,
            content_disposition_type="inline",
        )

    @app.post("/api/tasks", dependencies=can_run)
    async def submit(
        body: SubmitRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        chosen_project = await resolve_project(body.project)
        access.check(chosen_project)
        sources = config.project_datasets(chosen_project)
        task = await tasks.submit(
            uploads.with_sources(
                body.problem, uploads.resolve(sources, body.uploads), sources
            ),
            body.title, body.slug, body.thread_id,
            project=chosen_project,
            output_slug=body.updates or body.package or None,
            scope=body.scope,
            anchor=body.anchor,
            created_by=_person(access.user),
        )
        if body.thread_id:
            await threads.touch(body.thread_id)
        return {"task": task.to_json(config.assets_dir)}

    @app.get("/api/tasks/{task_id}", dependencies=task_guard)
    async def get_task(task_id: str) -> dict[str, Any]:
        task = await tasks.tasks.get(task_id)
        if not task:
            raise HTTPException(404, "no such task")
        return {"task": tasks.merge_live(task).to_json(config.assets_dir)}

    @app.get("/api/tasks/{task_id}/lineage", dependencies=task_guard)
    async def task_lineage(task_id: str) -> dict[str, Any]:
        """The idea's lineage, both ways: what explored it before (incoming —
        the attribution of the task that contributed the idea travels with it)
        and what continues it after (outgoing). The links the task graph draws
        dotted, gathered here for reading."""
        if not await tasks.tasks.get(task_id):
            raise HTTPException(404, "no such task")
        rows = await tasks.graph.store.db.pool.fetch(
            """SELECT l.src_task, l.dst_task, l.kind, l.note, l.origin_kind, l.declared_by,
                      l.created_at,
                      s.title AS src_title, s.state AS src_state,
                      d.title AS dst_title, d.state AS dst_state
               FROM lineage l
               JOIN tasks s ON s.id = l.src_task
               JOIN tasks d ON d.id = l.dst_task
               WHERE l.src_task = $1 OR l.dst_task = $1
               ORDER BY l.created_at DESC""",
            task_id)
        incoming: list[dict[str, Any]] = []
        outgoing: list[dict[str, Any]] = []
        for r in rows:
            entry = {
                "kind": r["kind"], "note": r["note"], "origin": r["origin_kind"],
                "declaredBy": r["declared_by"],
                "createdAt": r["created_at"].isoformat() if r["created_at"] else None,
            }
            if r["dst_task"] == task_id:
                incoming.append({**entry, "taskId": r["src_task"],
                                 "title": r["src_title"], "state": r["src_state"]})
            else:
                outgoing.append({**entry, "taskId": r["dst_task"],
                                 "title": r["dst_title"], "state": r["dst_state"]})
        return {"taskId": task_id, "incoming": incoming, "outgoing": outgoing}

    @app.get("/api/lineage", dependencies=guard)
    async def lineage_graph(project: str | None = None,
                            limit: int = Query(300, ge=1, le=2000)) -> dict[str, Any]:
        """The project's lineage graph: the tasks a lineage link touches, and
        the links between them — what the Task Graph draws dotted, gathered in
        one view, whatever their age. Nodes carry the fields the graph boards
        render, so the Lineage view draws them like any other group."""
        pool = tasks.graph.store.db.pool
        rows = await pool.fetch(
            """SELECT l.src_task, l.dst_task, l.kind, l.note, l.origin_kind
               FROM lineage l
               JOIN tasks s ON s.id = l.src_task
               JOIN tasks d ON d.id = l.dst_task
               WHERE ($1::text IS NULL OR s.project = $1 OR d.project = $1)
               ORDER BY l.created_at DESC LIMIT $2""",
            project, limit)
        ids = sorted({r["src_task"] for r in rows} | {r["dst_task"] for r in rows})
        if not ids:
            return {"nodes": [], "edges": []}
        nodes = await pool.fetch(
            """SELECT t.id, t.slug, t.title, t.state, t.activity, t.attempt,
                      t.thread_id, t.cost_usd,
                      extract(epoch from t.created_at)::float8 AS created_at,
                      extract(epoch from t.finished_at)::float8 AS finished_at,
                      t.output_slug, t.created_by, t.context_tokens,
                      (SELECT th.title FROM threads th WHERE th.id = t.thread_id) AS thread_title
               FROM tasks t WHERE t.id = ANY($1::text[])""",
            ids)
        return {
            "nodes": [{
                "kind": "task",
                "id": r["id"], "chain": r["id"], "slug": r["slug"],
                "package": r["output_slug"] or r["slug"],
                "title": r["title"], "state": r["state"], "activity": r["activity"],
                "attempt": r["attempt"], "threadId": r["thread_id"],
                "threadTitle": r["thread_title"], "costUsd": r["cost_usd"],
                "createdAt": r["created_at"], "finishedAt": r["finished_at"],
                "createdBy": r["created_by"], "contextTokens": r["context_tokens"],
            } for r in nodes],
            "edges": [{"from": r["src_task"], "to": r["dst_task"], "kind": "lineage",
                       "note": r["note"], "origin": r["origin_kind"]} for r in rows],
        }

    @app.get("/api/tasks/{task_id}/lineage-graph", dependencies=task_guard)
    async def task_lineage_graph(task_id: str) -> dict[str, Any]:
        """The task's lineage neighbourhood as a graph: the task itself and its
        lineage partners, one link away in either direction. The task panel's
        Lineage tab draws it — arrows dotted, because lineage is not a wait."""
        if not await tasks.tasks.get(task_id):
            raise HTTPException(404, "no such task")
        pool = tasks.graph.store.db.pool
        rows = await pool.fetch(
            "SELECT src_task, dst_task, kind, note, origin_kind FROM lineage "
            "WHERE src_task = $1 OR dst_task = $1", task_id)
        ids = sorted({task_id} | {r["src_task"] for r in rows} | {r["dst_task"] for r in rows})
        nodes = await pool.fetch(
            """SELECT t.id, t.slug, t.title, t.state, t.activity, t.attempt,
                      t.thread_id, t.cost_usd,
                      extract(epoch from t.created_at)::float8 AS created_at,
                      extract(epoch from t.finished_at)::float8 AS finished_at,
                      t.output_slug, t.created_by, t.context_tokens,
                      (SELECT th.title FROM threads th WHERE th.id = t.thread_id) AS thread_title
               FROM tasks t WHERE t.id = ANY($1::text[])""",
            ids)
        return {
            "project": "",
            "nodes": [{
                "kind": "task",
                "id": r["id"], "chain": r["id"], "slug": r["slug"],
                "package": r["output_slug"] or r["slug"],
                "title": r["title"], "state": r["state"], "activity": r["activity"],
                "attempt": r["attempt"], "threadId": r["thread_id"],
                "threadTitle": r["thread_title"], "costUsd": r["cost_usd"],
                "createdAt": r["created_at"], "finishedAt": r["finished_at"],
                "createdBy": r["created_by"], "contextTokens": r["context_tokens"],
            } for r in nodes],
            "edges": [{"from": r["src_task"], "to": r["dst_task"], "kind": "lineage",
                       "note": r["note"], "origin": r["origin_kind"]} for r in rows],
        }

    @app.get("/api/tasks/{task_id}/family", dependencies=task_guard)
    async def task_family(task_id: str) -> dict[str, Any]:
        """The graph of every task joined to this one: what started it, what it started, every attempt."""
        if not await tasks.tasks.get(task_id):
            raise HTTPException(404, "no such task")
        return {"taskId": task_id, **await tasks.graph.store.family(task_id),
                "subtree": subtree_counts(await tasks.graph.store.subtree(task_id))}

    @app.post("/api/tasks/{task_id}/subtree", dependencies=task_run_guard)
    async def act_on_subtree(
        task_id: str, body: SubtreeActionRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Pause or resume a task and everything under it, at any depth.

        `TaskManager.act_on_subtree` does it; a member in a project the caller
        may not act in is left alone. Answers what changed and the counts after.
        """
        if not await tasks.tasks.get(task_id):
            raise HTTPException(404, "no such task")
        members = await tasks.graph.store.subtree(task_id)
        if not access.is_admin and members:
            rows = await db.pool.fetch(
                "SELECT id, project FROM tasks WHERE id = ANY($1::text[])", [m for m, _ in members])
            allowed = {row["id"] for row in rows if access.may_see(row["project"])}
            members = [(m, s) for m, s in members if m in allowed]
        changed = await tasks.act_on_subtree(members, body.action)
        return {"action": body.action, "changed": changed,
                "subtree": subtree_counts(await tasks.graph.store.subtree(task_id))}

    @app.post("/api/tasks/{task_id}/resume", dependencies=task_run_guard)
    async def resume_task(
        task_id: str,
        in_place: bool = Query(
            default=False,
            description="Requeue this same task instead of forking a continuation.",
        ),
    ) -> dict[str, Any]:
        """Continue a paused, failed, or cancelled task.

        By default this forks a continuation, which keeps the failed attempt
        intact beside the new one. `in_place` sends the same task back to the
        queue instead — the right shape when the run did not really fail, so
        the thread keeps one chip and one running total for one piece of work.
        """
        if in_place:
            resumed = await tasks.resume_in_place(task_id)
            if resumed is None:
                raise HTTPException(409, "that task cannot be resumed")
            # No announcement: the thread already has this task's chip, and it
            # follows the state change on its own.
            return {"task": resumed.to_json(config.assets_dir)}
        resumed = await tasks.resume(task_id)
        if resumed is None:
            raise HTTPException(409, "that task cannot be resumed")
        await _announce(resumed, "Resuming")
        return {"task": resumed.to_json(config.assets_dir)}

    @app.post("/api/tasks/actions", dependencies=can_run)
    async def act_on_tasks(
        body: TaskActionRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Pause, restart, or archive one task or a whole collapsed group."""
        if not access.is_admin:
            # The request carries a list of ids, not one -- the UI collapses
            # tasks by status and acts on a whole group. Every project involved
            # has to be one this caller may act in, or a group action becomes a
            # way to reach past a grant.
            owners = await db.pool.fetch(
                "SELECT DISTINCT project FROM tasks WHERE id = ANY($1::text[])", body.ids
            )
            for row in owners:
                access.check(row["project"])
        run = {
            "pause": tasks.pause_task,
            "resume": tasks.resume_in_place,
            "restart": tasks.restart,
            "archive": tasks.archive,
        }[body.action]

        changed: list[dict[str, Any]] = []
        skipped: list[str] = []
        for task_id in body.ids:
            # One at a time, and a task that cannot take the action is skipped
            # rather than failing the batch: in a group of a hundred, some are
            # always in a state the action does not apply to.
            result = await run(task_id)
            if result is None:
                skipped.append(task_id)
            else:
                changed.append(result.to_json(config.assets_dir))

        if body.action in {"pause", "archive", "resume"}:
            # Both free capacity, so whatever is waiting can take it.
            await tasks.rebalance()
        return {"action": body.action, "tasks": changed, "skipped": skipped}

    @app.post("/api/tasks/{task_id}/rerun", dependencies=task_run_guard)
    async def rerun_task(task_id: str) -> dict[str, Any]:
        """Run the same problem again, keeping the earlier output."""
        again = await tasks.rerun(task_id)
        if again is None:
            raise HTTPException(409, "that task is still running")
        await _announce(again, "Re-running")
        return {"task": again.to_json(config.assets_dir)}

    @app.post("/api/tasks/{task_id}/answer", dependencies=task_run_guard)
    async def answer(task_id: str, body: AnswerRequest) -> dict[str, bool]:
        return {"ok": tasks.answer(task_id, body.id, body.answer)}

    @app.post("/api/tasks/{task_id}/approve", dependencies=task_run_guard)
    async def approve(task_id: str, body: ApprovalRequest) -> dict[str, bool]:
        return {"ok": tasks.answer(task_id, body.id, body.decision)}

    @app.get("/api/tasks/{task_id}/messages", dependencies=task_guard)
    async def read_task_messages(task_id: str) -> dict[str, Any]:
        return {"messages": await TaskMessageStore(db).pending(task_id)}

    @app.post("/api/tasks/{task_id}/messages", dependencies=task_run_guard)
    async def post_task_message(
        task_id: str, body: TaskMessageRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Send a message to a task, unless it is other work (design/26).

        A running task gets it at once; a finished one starts a follow-up attempt.
        """
        # Named in the note itself: the note becomes the follow-up's brief, so
        # this is what puts the paths in front of the agent that reads it.
        owner = await tasks.tasks.get(task_id)
        sources = config.project_datasets(owner.project if owner else None)
        note = uploads.with_sources(
            body.text, uploads.resolve(sources, body.uploads), sources
        )
        origin = await threads.get(owner.thread_id) if owner and owner.thread_id else None
        # A chat's or survey's activity is that conversation: only real work is routed from.
        if origin is not None and owner.scope in ("package", "project", "power", "design"):
            route = await _route(origin, body.text, access, on_task=owner)
            if route is not None and route.task_id and route.task_id != task_id:
                return await _follow_up(origin, route, body.text, note)
            if route is not None and route.new_task:
                attached = uploads.resolve(sources, body.uploads)
                if route.thread_id or route.skill:
                    origin, moved = await _move_to(origin, route, body.text, attached)
                else:
                    await publish_message(origin.id, ThreadMessage(role="user", kind="text", text=body.text))
                    origin = await threads.get(origin.id)
                    moved = {"intent": route.intent, "threadId": origin.id, "threadTitle": origin.title,
                             "reason": route.reason}
                _after_reply(_turn(origin, body.text, note, attached))
                return {"message": None, "routed": moved}
        message = await tasks.send(task_id, note)
        if message is None:
            raise HTTPException(404, "no such task")
        return {"message": message}

    @app.post("/api/tasks/{task_id}/prioritize", dependencies=task_run_guard)
    async def prioritize(task_id: str) -> dict[str, Any]:
        """Move a task, and every task under it in the graph, to the front of the queue (deps.py)."""
        try:
            raised = await tasks.graph.prioritize(task_id)
        except Refused as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"tasks": [t.to_json(config.assets_dir) for t in raised]}

    @app.post("/api/tasks/{task_id}/approval", dependencies=task_run_guard)
    async def decide_todo(task_id: str, body: TodoDecision) -> dict[str, Any]:
        """Approve or reject a todo an ideation task proposed (todos.py)."""
        try:
            task = await tasks.todos.decide(task_id, body.decision)
        except Refused as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"tasks": [task.to_json(config.assets_dir)]}

    @app.post("/api/projects/{slug}/ideation", dependencies=slug_run_guard)
    async def start_ideation(slug: str, body: IdeationRequest) -> dict[str, Any]:
        """Start the project's one ideation task, or replace it with `force`."""
        try:
            task = await tasks.todos.discovery(slug, force=body.force)
        except Refused as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"task": task.to_json(config.assets_dir)}

    @app.get("/api/projects/{slug}/ideation/status", dependencies=guard)
    async def ideation_status(slug: str, access: Access = Depends(access_dep)) -> dict[str, Any]:
        access.check(slug)
        return await tasks.todos.status(slug)

    @app.put("/api/projects/{slug}/ideation", dependencies=slug_run_guard)
    async def switch_ideation(slug: str, body: IdeationSwitch) -> dict[str, Any]:
        """The project's ideation cycle on or off (todos.py)."""
        try:
            return await tasks.todos.switch(slug, body.enabled)
        except Refused as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/tasks/{task_id}/cancel", dependencies=task_run_guard)
    async def cancel(task_id: str) -> dict[str, bool]:
        return {"ok": await tasks.cancel(task_id)}

    async def _announce(task: Any, verb: str) -> None:
        """Put a resumed or re-run task into its thread, so the chat shows it."""
        if not task.thread_id:
            return
        await publish_message(
            task.thread_id,
            ThreadMessage(
                role="dex", kind="tasks",
                text=f"{verb} {task.title} (attempt {task.attempt}).",
                data={"tasks": [task.to_json(config.assets_dir)]},
            ),
        )

    # ------------------------------------------------------------------ chat

    @app.post("/api/chat/plan", dependencies=can_run)
    async def chat_plan(
        body: ChatRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Propose a split into parallel tasks. Nothing is enqueued yet."""
        project_slug = await resolve_project(body.project)
        access.check(project_slug)
        # Directories only. A task slug is not a package: listing them here
        # let the planner read `bit-insertion-narrate` — the name of the task
        # that narrated `bit-insertion` — as a package of its own, and write
        # thirty briefs to edit packages that had never existed.
        existing = sorted(_existing_slugs(config, project_slug))
        try:
            model = _planning_model(await SettingsStore(db).model_for(project_slug, config.model))

            async def attempt() -> Plan:
                async with tasks.chat_limiter:
                    return await plan_from_message(
                        body.message, config, existing, model,
                        project=project_slug, guide=projects.read_guide(project_slug),
                        project_files=_project_files(config, project_slug),
                            skills=_planner_skills(project_slug),
                    )

            plan: Plan = await _with_retries("planning", attempt)
        except Exception as exc:
            log.exception("planning failed")
            detail = f"{type(exc).__name__}: {exc}"
            if is_auth_error(detail):
                raise HTTPException(503, AUTH_HINT) from exc
            raise HTTPException(502, f"planning failed: {detail}") from exc
        return {"plan": plan.to_json()}

    @app.post("/api/chat/confirm", dependencies=can_run)
    async def chat_confirm(
        body: ConfirmRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Enqueue an accepted plan. Tasks run in parallel up to the worker cap."""
        thread = await threads.get(body.thread_id) if body.thread_id else None
        project = thread.project if thread else config.default_project
        # The project comes from the thread, which the caller may not own: this
        # is the route that actually spends money, so it is checked even though
        # the plan that produced it already was.
        access.check(project)
        # Attached to the request, so they belong to every task the planner
        # split it into rather than to whichever one happens to be first.
        sources = config.project_datasets(project)
        attached = uploads.resolve(
            sources, body.uploads + [u for t in body.tasks for u in t.uploads]
        )
        return {"tasks": await _start_planned(body.thread_id, project, body.tasks, attached,
                                              created_by=_person(access.user))}

    # --------------------------------------------------------------- threads

    def _declared(project: str) -> dict[str, str]:
        """Each enabled skill's thread title, for those that keep one."""
        found = skills.thread_skills(config.workspace, config.project_dir(project))
        return {name: skill.thread for name, skill in found.items()}

    def _planner_skills(project: str) -> list[str]:
        return [f"{name}: its thread is {title}" for name, title in sorted(_declared(project).items())]

    async def _thread_of(row: Any, origin: Any, project: str) -> str | None:
        """Where a plan's row runs: its skill's thread, or where it was planned."""
        skill = getattr(row, "skill", "")
        if not skill or (origin is not None and origin.skill == skill):
            return origin.id if origin else None
        try:
            return (await tasks.graph.skill_thread(project, skill))["id"]
        except Refused:
            return origin.id if origin else None

    async def _start_planned(thread_id: str | None, project: str, planned: list[Any], attached: list[Any],
                             created_by: str | None = None) -> list[dict[str, Any]]:
        """Queue a plan's rows, each in its skill's thread, and say so in each thread."""
        sources = config.project_datasets(project)
        origin = await threads.get(thread_id) if thread_id else None
        targets = [await _thread_of(t, origin, project) for t in planned]
        by_id = {t: await threads.get(t) for t in set(targets) if t}
        created = [
            await tasks.submit(
                uploads.with_sources(t.problem, attached, sources),
                t.title, t.slug, target, project=project,
                # Rewriting a package means writing into its directory, not
                # beside it — and so does joining siblings in a shared one. The
                # task still gets a slug of its own for identity.
                output_slug=t.updates or t.package or None,
                scope="power" if target and by_id[target].skill == POWER_SKILL else t.scope,
                # What the operator's own material contributed to this task.
                # It came from the survey, through the plan, and is kept on the
                # task so the Files tab can show the input beside the output.
                anchor=t.anchor,
                created_by=created_by,
            )
            for t, target in zip(planned, targets, strict=True)
        ]
        # The slug a task ends up with is not the slug the plan asked for: a
        # collision makes `slugify` append a suffix, so a plan row for
        # `x-narrate-2` can produce `x-narrate-2-2`. Recording what was asked
        # for is what lets the plan card find its own tasks again, instead of
        # showing them as never started and offering to run them a second time.
        payload = [
            {**task.to_json(config.assets_dir), "plannedSlug": row.slug or task.slug}
            for row, task in zip(planned, created, strict=True)
        ]
        started = lambda rows, said="": ThreadMessage(  # noqa: E731
            role="dex", kind="tasks", data={"tasks": rows},
            text=f"{said}Started {len(rows)} task{'s' if len(rows) != 1 else ''}.",
        )
        if origin is not None:
            await publish_message(origin.id, started(payload))
        for target, thread in by_id.items():
            if origin is None or target != origin.id:
                rows = [row for row, at in zip(payload, targets, strict=True) if at == target]
                await publish_message(target, started(rows, f"From {origin.title}. " if origin else ""))
        return payload

    async def publish_message(thread_id: str, message: ThreadMessage) -> None:
        await threads.append(thread_id, message)
        bus.publish(
            Event(type="thread_message", data={"threadId": thread_id, "message": message.to_json()})
        )

    @app.get("/api/threads", dependencies=guard)
    async def list_threads(
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        chosen = await resolve_project(project)
        access.check(chosen)
        await ensure_design_thread(db, projects, chosen)
        await ensure_main_thread(db, chosen)
        await tie_threads(db, config, chosen)
        costs = await threads.costs_by_thread()
        return {
            "project": chosen,
            "threads": [
                {**t.summary(), "costUsd": costs.get(t.id, 0.0)}
                for t in await threads.list(chosen, by_viewed=True)
            ],
        }

    # Opening a project or a thread in the UI records it (`last_viewed_at`),
    # and both lists lead with the last opened. A thread's view is its
    # project's too.
    @app.post("/api/projects/{slug}/viewed", dependencies=slug_guard)
    async def project_viewed(slug: str) -> dict[str, bool]:
        await projects.viewed(slug)
        return {"ok": True}

    @app.post("/api/threads/{thread_id}/viewed", dependencies=thread_guard)
    async def thread_viewed(thread_id: str) -> dict[str, bool]:
        if await threads.viewed(thread_id) is None:
            raise HTTPException(404, "no such thread")
        return {"ok": True}

    @app.post("/api/threads", dependencies=can_run)
    async def create_thread(
        body: ThreadCreateRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        chosen = await resolve_project(body.project)
        access.check(chosen)
        thread = await threads.create(body.title, project=chosen)
        return {"thread": thread.to_json()}

    @app.get("/api/threads/{thread_id}", dependencies=thread_guard)
    async def get_thread(thread_id: str) -> dict[str, Any]:
        thread = await threads.get(thread_id)
        if thread is None:
            raise HTTPException(404, "no such thread")
        # Every task of the thread, whatever ran it and however long ago. The
        # default limit is 200, and this comment claimed "every" while a thread
        # of 546 delivered its oldest 200: plan cards then judged their own rows
        # against tasks the browser had never been sent, showed them as never
        # started, and offered to run work that was already queued.
        stored = await tasks.tasks.list(thread_id=thread_id, limit=THREAD_TASK_LIMIT)
        payload = thread.to_json()
        payload["messages"] = _without_gone_tasks(
            payload.get("messages") or [], {t.id for t in stored}
        )
        return {
            "thread": {
                **payload,
                "costUsd": await CostStore(db).by_thread(thread_id),
                "planning": thread_id in planning_threads,
            },
            "tasks": [tasks.merge_live(t).to_json(config.assets_dir) for t in stored],
        }

    @app.delete("/api/threads/{thread_id}", dependencies=thread_run_guard)
    async def hide_thread(thread_id: str) -> dict[str, bool]:
        """Hides rather than deletes. The route keeps its shape; the effect is
        now reversible, because deleting took the messages with it."""
        return {"ok": await threads.hide(thread_id)}

    @app.post("/api/threads/{thread_id}/unhide", dependencies=thread_run_guard)
    async def unhide_thread(thread_id: str) -> dict[str, bool]:
        return {"ok": await threads.unhide(thread_id)}

    @app.put("/api/threads/{thread_id}/skill", dependencies=thread_guard)
    async def tie_thread(thread_id: str, body: ThreadSkillRequest, access: Access = Depends(access_dep)) -> dict[str, Any]:
        """Tie a thread to a skill the project has on, or untie it with none."""
        access.require(CAP_DESIGN)
        thread = await threads.get(thread_id)
        if thread is None or thread.kind != "chat":
            raise HTTPException(409, "only a chat thread can be tied to a skill")
        if body.skill and body.skill not in skills.read_enabled(config.project_dir(thread.project)).skills:
            raise HTTPException(409, f"{body.skill} is not enabled in this project")
        await threads.tie(thread_id, body.skill or None)
        fresh = await threads.get(thread_id)
        return {"thread": fresh.summary()}

    @app.post("/api/threads/{thread_id}/messages", dependencies=thread_guard)
    async def post_message(
        thread_id: str, body: ThreadMessageRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Say something in a thread.

        What happens next depends on the thread: a chat thread answers with a
        plan of tasks to confirm, a design thread answers by redrafting the
        project's guide.

        Which is why the capability is checked here rather than in
        `dependencies`: the two branches are different jobs. Speaking in a
        design thread rewrites the guide and authors widgets, which is the
        author's work; speaking in a chat thread produces tasks to run, which
        is the operator's. One route, and the thread decides which it is.
        """
        thread = await threads.get(thread_id)
        if thread is None:
            raise HTTPException(404, "no such thread")

        access.require(CAP_DESIGN if thread.kind == "project_design" else CAP_RUN_TASKS)

        # A game's Chats thread: typed in dex, it is the same conversation as in
        # the game, so it starts a chat task, which starts and waits on whatever
        # it needs (design/18), and is not routed or planned.
        from .game_chat import ChatMessage, chats_entry, start_chat  # noqa: PLC0415

        if (entry := chats_entry(config, thread)) is not None:
            sources = config.project_datasets(thread.project)
            text = uploads.with_sources(body.text, uploads.resolve(sources, body.uploads), sources)
            task = await start_chat(config, tasks, threads, publish_message, entry, thread_id,
                                    ChatMessage(text=text), created_by=_person(access.user))
            return {"chat": task.to_json(config.assets_dir)}

        # The transcript keeps what was typed; the model is given the paths as
        # well. Putting the paths in the transcript would make every reread of
        # the conversation carry a wall of absolute paths.
        sources = config.project_datasets(thread.project)
        attached = uploads.resolve(sources, body.uploads)
        await publish_message(
            thread_id,
            ThreadMessage(
                role="user", kind="text", text=body.text,
                data={"attachments": [u.name for u in attached]} if attached else {},
            ),
        )
        prompt = uploads.with_sources(body.text, attached, sources)
        try:
            with _planning(thread.id):
                route = await _route(thread, body.text, access)
            if route is not None and route.task_id:
                return await _follow_up(thread, route, body.text, prompt)
            # New work the router found no other home for stays here.
            if route is not None and (route.thread_id or route.skill):
                thread, moved = await _move_to(thread, route, body.text, attached)
                _after_reply(_turn(thread, body.text, prompt, attached))
                return {"routed": moved}
            return await _turn(thread, body.text, prompt, attached)
        except HTTPException:
            raise
        except Exception as exc:
            # The page leaves a 5xx to the thread, so the thread has to say it.
            log.exception("a message to %s failed", thread_id)
            detail = f"{type(exc).__name__}: {exc}"
            await publish_message(
                thread_id, ThreadMessage(role="dex", kind="error", text=f"That message failed: {detail}", data={"detail": detail}),
            )
            raise HTTPException(500, detail) from exc

    def _after_reply(turn: Awaitable[Any]) -> None:
        """Planning takes minutes, and whoever posted is being taken to the thread now.
        It reports in the thread as it always does: busy, then the plan or the error."""
        async def run() -> None:
            try:
                await turn
            except Exception:
                log.exception("a routed turn failed")
        task = asyncio.create_task(run())
        routed_turns.add(task)
        task.add_done_callback(routed_turns.discard)

    async def _route(thread: Any, text: str, access: Access, on_task: Any = None) -> Route | None:
        """Where a message belongs, or None for where it is. A failure leaves it there,
        and so does routing being off (the default): the operator chooses."""
        if not await SettingsStore(db).auto_route():
            return None
        project = thread.project or config.default_project
        listed = await threads.list(project)
        recent = await tasks.tasks.recent_for_routing(project)
        route = await route_message(
            text, config, here=thread, threads=listed, tasks=recent,
            skills=sorted(skills.read_enabled(config.assets_dir / project).skills),
            declared=_declared(project),
            guide=projects.read_guide(project),
            model=_planning_model(await SettingsStore(db).model_for(project, config.model)), on_task=on_task,
        )
        if route is None or route.intent == "design" and not access.can(CAP_DESIGN):
            return None
        if route.intent != "design" and not access.can(CAP_RUN_TASKS):
            return None
        return route

    async def _route_note(origin: Any, target_id: str, title: str, route: Route, task: Any = None) -> dict[str, Any]:
        data = {"intent": route.intent, "threadId": target_id, "threadTitle": title,
                "reason": route.reason, **({"taskId": task.id, "taskTitle": task.title} if task else {})}
        said = f"Added to “{task.title}” in {title}." if task else f"Moved to {title}."
        await publish_message(origin.id, ThreadMessage(role="dex", kind="routed", text=said, data=data))
        return data

    async def _follow_up(origin: Any, route: Route, text: str, prompt: str) -> dict[str, Any]:
        """The message is about a task that exists: it goes to that task."""
        task = await tasks.tasks.get(route.task_id)
        owner = await threads.get(task.thread_id) if task.thread_id else None
        delivered = await tasks.send(task.id, prompt)
        if owner is not None and owner.id != origin.id:
            await publish_message(owner.id, ThreadMessage(role="user", kind="text", text=text))
        moved = await _route_note(origin, owner.id if owner else origin.id, owner.title if owner else origin.title, route, task)
        return {"message": delivered, "routed": moved}

    async def _move_to(origin: Any, route: Route, text: str, attached: list[Any]) -> tuple[Any, dict[str, Any]]:
        """The message belongs in another thread: it is posted there, and said so here."""
        thread_id = route.thread_id or (await tasks.graph.skill_thread(origin.project, route.skill))["id"]
        target = await threads.get(thread_id)
        await publish_message(target.id, ThreadMessage(
            role="user", kind="text", text=text,
            data={"attachments": [u.name for u in attached]} if attached else {},
        ))
        # Read again: the message may just have named it.
        target = await threads.get(target.id)
        return target, await _route_note(origin, target.id, target.title, route)

    async def _turn(thread: Any, text: str, prompt: str, attached: list[Any]) -> dict[str, Any]:
        """What a message does in the thread it ended up in."""
        if thread.kind == "project_design":
            return await _design_turn(thread, prompt)
        # Hardcoded, and the same in every project: a message that arrives with
        # material attached is surveyed before it is planned. No guide gets a
        # say in it — the plan an operator reads has to mean the same thing
        # whichever project they happen to be in, and planning from a filename
        # when the file is right there is guessing.
        if surveyor.needs_survey(text, [u.name for u in attached]):
            return await _survey_turn(
                thread, text, [u.name for u in attached],
                surveyor.urls_in(text),
            )
        return await _plan_turn(thread, prompt, attached=attached)


    async def _survey_turn(
        thread: Any,
        text: str,
        attachments: list[str],
        urls: list[str],
        ask: str = "",
        options: list[str] | None = None,
    ) -> dict[str, Any]:
        """Start the pre-planning pass, as a task.

        A task rather than an inline call because it is a real agent run with
        tools: as a task it gets the activity surface, the cost accounting and
        the retry path for free, and the operator can watch it decide. It
        posts no message of its own — the plan it leads to is the answer, and a
        placeholder saying "surveying…" would be a second thing in the thread
        saying what the task chip already says.
        """
        project_slug = thread.project or config.default_project
        # A question the planner wanted asked rides in the message. The survey
        # is the only step that may ask, so a planner that needs something is
        # escalated to here rather than putting a sentence in the chat that the
        # next planning call would not remember.
        message = (
            f"{text}\n\nBefore this can be planned, ask the operator: {ask}"
            + (f"\nLikely answers: {', '.join(options)}." if options else "")
            if ask
            else text
        )
        payload = json.dumps({
            "message": message,
            "attachments": attachments,
            "urls": urls,
            "guide": projects.read_guide(project_slug),
        })
        task = await tasks.submit(
            payload,
            title=(
                f"Ask: {ask[:60]}" if ask
                else f"Survey: {text.strip().splitlines()[0][:60] or 'attached sources'}"
            ),
            thread_id=thread.id,
            project=project_slug,
            scope="survey",
        )
        return {"task": task.to_json(config.assets_dir), "survey": {"queued": True}}

    async def _plan_from_survey(task: Any, result: str) -> None:
        """Plan from a survey that has just finished.

        Called by the runner through the queue. The survey's own account goes
        into the thread first: it is what the plan is built on, so an operator
        looking at a task list that surprises them can see the reasoning that
        produced it without opening the run.
        """
        if not task.thread_id:
            return
        thread = await threads.get(task.thread_id)
        if thread is None:
            return
        survey = surveyor.parse_survey(result)
        payload = task.survey_payload()

        # Deliberately not posted to the thread. The survey is working, not an
        # answer: its whole account is in the task's own activity, where the
        # operator can read it if they want to. What belongs in the chat is the
        # plan it led to, and a wall of segments above that plan only buries it.
        #
        # The planner is tool-less and never sees the sources, so the survey's
        # rendering is the only account of them it gets.
        await _plan_turn(
            thread,
            uploads.with_sources(
                payload["message"],
                uploads.resolve(
                    config.project_datasets(task.project), payload["attachments"]
                ),
                config.project_datasets(task.project),
            ),
            survey=survey.render(),
            attached=uploads.resolve(config.project_datasets(task.project), payload["attachments"]),
            # This plan *is* the escalation's result. Escalating again would
            # start a second pre-planning task over the same request, and a
            # third over that one.
            may_escalate=False,
        )

    async def _design_turn(thread: Any, text: str) -> dict[str, Any]:
        with _planning(thread.id):
            return await _design_turn_inner(thread, text)

    async def _design_turn_inner(thread: Any, text: str) -> dict[str, Any]:
        """Run one design turn as a task.

        It used to be a single tool-less call that returned the whole guide,
        which meant it could not author anything and had nothing to show while
        it worked. As a task it gets the tools it needs *and* the entire
        activity surface — streamed text, collapsed thinking, tool calls,
        diffs, questions — because that surface belongs to tasks and this is
        now one.
        """
        project_slug = thread.project or config.default_project
        project = await projects.get(project_slug)
        if project is None:
            raise HTTPException(404, "no such project")

        history = designer.history_text(
            [{"role": m.role, "text": m.text} for m in thread.messages]
        )
        payload = json.dumps({
            "message": text,
            "guide": projects.read_guide(project_slug),
            "history": history,
        })

        task = await tasks.submit(
            payload,
            title=text.strip().splitlines()[0][:80] or "Design turn",
            thread_id=thread.id,
            project=project_slug,
            scope="design",
        )
        # No summary message here: the task's own reply is the answer, and it
        # arrives streamed. Posting a placeholder would leave two messages
        # saying different things about the same turn.
        return {"task": task.to_json(config.assets_dir), "design": {"queued": True}}

    #: A request can imply far more work than fits one reply, so planning runs in
    #: batches: each is a plan of its own in the thread, and the planner says in
    #: `remaining` what it has not reached yet.
    PLAN_BATCHES = 10

    async def _plan_turn(
        thread: Any, text: str, survey: str = "", may_escalate: bool = True,
        attached: list[Any] | None = None,
    ) -> dict[str, Any]:
        with _planning(thread.id):
            reply = await _plan_turn_inner(thread, text, survey, may_escalate)
        # A plan only gets here from a person's message.
        plan = reply.get("planned")
        if plan is not None and reply["message"]["data"]["autoStarted"]:
            await _start_planned(thread.id, thread.project or config.default_project, plan.tasks, attached or [])
        return {k: v for k, v in reply.items() if k != "planned"}

    async def _plan_turn_inner(
        thread: Any, text: str, survey: str = "", may_escalate: bool = True
    ) -> dict[str, Any]:
        project_slug = thread.project or config.default_project
        # Directories only — see the note in `chat_plan`.
        taken = _existing_slugs(config, project_slug)
        model = _planning_model(await SettingsStore(db).model_for(project_slug, config.model))
        guide = projects.read_guide(project_slug)

        first: Plan | None = None
        first_reply: ThreadMessage | None = None
        request = text

        for batch in range(1, PLAN_BATCHES + 1):
            try:
                async def attempt(request: str = request) -> Plan:
                    async with tasks.chat_limiter:
                        return await plan_from_message(
                            request, config, sorted(taken), model,
                            project=project_slug, guide=guide, survey=survey,
                            project_files=_project_files(config, project_slug),
                            skills=_planner_skills(project_slug),
                        )

                plan = await _with_retries("planning", attempt)
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                message = AUTH_HINT if is_auth_error(detail) else f"Planning failed: {detail}"
                await publish_message(
                    thread.id,
                    ThreadMessage(role="dex", kind="error", text=message, data={"detail": detail}),
                )
                # A later batch failing still leaves the earlier ones standing.
                if first is not None:
                    break
                raise HTTPException(
                    503 if is_auth_error(detail) else 502, message
                ) from exc

            # A question is not the chat's to ask. The planner is one stateless
            # call: it cannot follow up, and an answer typed underneath it
            # reaches a *different* call that remembers none of it — which is
            # how a link surveyed into twenty parts came back as one task.
            # Pre-planning can ask, because it parks a task with an activity
            # pane and carries the answer forward itself, so the question is
            # handed there. Never from a run that came *out* of pre-planning:
            # that one has already had its chance to ask.
            if (
                may_escalate
                and plan.needs_clarification
                and not plan.tasks
                and first is None
            ):
                return await _survey_turn(
                    thread, text, [], surveyor.urls_in(text),
                    ask=plan.needs_clarification, options=plan.options,
                )
            # Not escalating leaves the old behaviour: the question is posted
            # as text and the operator replies to it. That is the path for a
            # run that already came out of pre-planning, which has had its
            # chance to ask and must not start another round.

            reply = ThreadMessage(
                role="dex",
                kind="plan" if plan.tasks else "text",
                text=plan.needs_clarification or plan.notes,
                # The operator asked for exactly this one thing: nothing to choose.
                data={**plan.to_json(), "batch": batch,
                      "autoStarted": batch == 1 and len(plan.tasks) == 1 and not plan.remaining.strip()},
            )
            await publish_message(thread.id, reply)
            if first is None:
                first, first_reply = plan, reply

            taken |= {t.slug for t in plan.tasks}
            if not plan.tasks or not plan.remaining.strip():
                break
            if batch == PLAN_BATCHES:
                await publish_message(
                    thread.id,
                    ThreadMessage(
                        role="dex",
                        kind="text",
                        text=(
                            f"Stopped after {PLAN_BATCHES} plans. Still outstanding: "
                            f"{plan.remaining.strip()}"
                        ),
                    ),
                )
                break
            # The next batch is told what is left and what it must not repeat.
            request = (
                f"{text}\n\nAlready planned, do not repeat: "
                f"{', '.join(sorted(taken)) or 'nothing yet'}.\n"
                f"Continue with what is left: {plan.remaining.strip()}"
            )

        assert first is not None and first_reply is not None
        return {"plan": first.to_json(), "message": first_reply.to_json(), "planned": first}

    # ---------------------------------------------------------------- events

    @app.get("/api/tasks/{task_id}/events", dependencies=task_guard)
    async def task_events(
        task_id: str,
        limit: int = Query(default=5000, ge=1, le=20_000),
        before: int | None = Query(default=None, description="page back: events before this seq"),
    ) -> dict[str, Any]:
        """Everything one task did, however long ago, a page at a time.

        The live stream replays only the most recent events across every task —
        a few thousand — which after a busy day reaches back minutes, not days.
        A task opened from last week had a blank Activity tab, not because its
        events were gone but because nothing ever asked for them. Then a long
        task showed only its last 2,000: `more` says there is a page before
        this one, asked for with `before` set to this page's first seq.
        """
        events, more = await bus.task_history(task_id, before_seq=before, limit=limit)
        return {"taskId": task_id, "events": [e.to_json() for e in events], "more": more}

    @app.get("/api/events", dependencies=guard)
    async def events(
        request: Request,
        task: str | None = Query(default=None, description="filter to one task id"),
        after: int = Query(default=0, description="resume after this event seq"),
        access: Access = Depends(access_dep),
    ) -> StreamingResponse:
        # Resolved once, before the stream opens: a long-lived SSE connection
        # cannot re-ask per event, and re-reading grants for every one of the
        # ~3,000 events a second this carries would be a query storm. The cost
        # is that a grant changed mid-stream applies on reconnect -- which is
        # why removing a role also ends that user's sessions.
        allowed = None if access.is_admin else await visible(access)

        async def stream() -> AsyncIterator[bytes]:
            yield b": connected\n\n"
            subscription = bus.subscribe(task_id=task, after_seq=after, projects=allowed)
            pending = asyncio.ensure_future(subscription.__anext__())
            last_ping = time.monotonic()
            try:
                while True:
                    # Poll for a hung-up client every second instead of only
                    # when an event or the keepalive arrives — otherwise a
                    # closed tab keeps this generator (and its bus
                    # subscription) alive until the next ping.
                    await asyncio.wait({pending}, timeout=1.0)
                    if await request.is_disconnected():
                        return
                    if pending.done():
                        try:
                            event = pending.result()
                        except StopAsyncIteration:
                            return
                        pending = asyncio.ensure_future(subscription.__anext__())
                        yield f"id: {event.seq}\ndata: {json.dumps(event.to_json())}\n\n".encode()
                        last_ping = time.monotonic()
                    elif time.monotonic() - last_ping >= PING_INTERVAL_S:
                        # Keeps proxies and sleeping phones from dropping the stream.
                        yield b": ping\n\n"
                        last_ping = time.monotonic()
            finally:
                pending.cancel()
                with contextlib.suppress(Exception):
                    await subscription.aclose()

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    # ---------------------------------------------------------------- assets

    @app.get("/api/assets", dependencies=guard)
    async def read_asset(
        path: str = Query(default=""),
        match: str | None = Query(
            default=None,
            description="glob, relative to path, to gather files from below it",
        ),
        access: Access = Depends(access_dep),
    ) -> Any:
        """Directory listing or text file content, confined to the assets root."""
        _check_asset_path(access, path)
        target = _resolve(config, path)
        if target.is_dir() and match:
            # A project's shared assets do not all live in one directory: each
            # task writes into its own output directory, so a pose generated by
            # a task sits under it rather than under the project. Gathering them
            # here keeps that one request instead of the browser walking the
            # tree a directory at a time.
            if ".." in match or match.startswith("/"):
                raise HTTPException(400, "match must stay inside the directory")
            # A glob can follow a link out, so each hit stays under what was
            # asked for's own root: the assets, or `ideas/`.
            root = (config.ideas_dir if path.strip("/").split("/")[0] == "ideas" else config.assets_dir).resolve()
            found = sorted(
                child
                for child in target.glob(match)
                if child.is_file()
                and not child.name.startswith(".")
                and root in child.resolve().parents
            )
            return {
                "kind": "dir",
                "path": _rel(config, target),
                # `name` is the path from the assets root, so each hit can be
                # read back through this same endpoint.
                "entries": [
                    {
                        "name": _rel(config, child),
                        "dir": False,
                        "kind": KINDS.get(child.suffix, "file"),
                        "bytes": child.stat().st_size,
                    }
                    for child in found
                ],
            }
        if target.is_dir():
            return {
                "kind": "dir",
                "path": _rel(config, target),
                "entries": sorted(
                    (
                        {
                            "name": child.name,
                            "dir": child.is_dir(),
                            "kind": KINDS.get(child.suffix, "file"),
                            "bytes": child.stat().st_size if child.is_file() else 0,
                        }
                        for child in target.iterdir()
                        if not child.name.startswith(".")
                    ),
                    key=lambda e: (not e["dir"], e["name"]),
                ),
            }
        if target.suffix not in TEXT_SUFFIXES:
            raise HTTPException(415, f"{target.suffix} is binary — use /api/assets/raw")
        if target.stat().st_size > 2_000_000:
            raise HTTPException(413, "file too large")
        return {
            "kind": "file",
            "path": _rel(config, target),
            "ext": target.suffix.lstrip("."),
            # Decoded from the bytes, not `read_text`: that would turn every
            # CRLF into LF on the way out, so a widget that saved a file back
            # would silently rewrite its line endings, and the host could not
            # tell a re-read of its own save from someone else's change.
            "content": target.read_bytes().decode("utf-8", errors="replace"),
        }

    @app.put("/api/assets", dependencies=guard)
    async def write_asset(
        body: AssetWriteRequest, access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Write one text file inside the assets root.

        The one way a widget gets something onto disk: the host resolves the
        path beside the file the widget opened, and this end confines it again
        to the caller's projects and the assets root, the same way the reads do.
        The parent directory has to exist already — a widget edits a package, it
        does not lay out new ones — but the file itself may be new.
        """
        _check_asset_path(access, body.path)
        if body.path.endswith("/"):
            raise HTTPException(400, "not a file")
        wanted = PurePosixPath(body.path.strip("/"))
        name = wanted.name
        if name in ("", ".", ".."):
            raise HTTPException(400, "not a file")
        # `_resolve` 404s on anything that does not exist yet, so the parent is
        # what gets resolved: it must exist, and the new name is appended after.
        parent = _resolve(config, str(wanted.parent) if wanted.parent != PurePosixPath(".") else "")
        if not parent.is_dir():
            raise HTTPException(404, "parent directory not found")
        if parent == config.assets_dir.resolve():
            # Projects are directories here; a file at the root is nobody's.
            raise HTTPException(403, "path is outside any project")
        target = parent / name
        if target.suffix not in TEXT_SUFFIXES:
            raise HTTPException(415, f"{target.suffix or 'that'} is not a text file")
        if target.is_dir():
            raise HTTPException(409, "a directory with that name exists")
        data = body.content.encode("utf-8")
        if len(data) > 2_000_000:
            raise HTTPException(413, "file too large")

        def write() -> None:
            # A temp file beside the target, then one rename: a reader (the
            # viewer, a running task) sees the old file or the new one, never
            # half of either. The dot prefix keeps the listing and the watcher's
            # artifact filter from showing it while it exists.
            fd, tmp = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, target)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise

        await asyncio.to_thread(write)
        # The asset watcher sees the rename like any other write and reports it
        # on the event stream, so nothing is announced from here.
        return {"ok": True, "bytes": len(data)}

    @app.get("/api/packages", dependencies=guard)
    async def list_packages(
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """Every package in a project, with the tags its manifest carries.

        Built here rather than in the browser because the tags live one file
        deep in each package: the Library would otherwise fetch a hundred and
        thirty manifests to draw its filter pills.
        """
        chosen = await resolve_project(project)
        access.check(chosen)
        root = (config.assets_dir / chosen).resolve()
        if not root.is_dir():
            return {"packages": [], "tags": []}

        # The newest task behind each package: its title names a package whose
        # manifest does not, and its id is what the Library's Activity tab
        # opens and continues. A package with no surviving task still lists
        # under its slug, with no activity to show.
        made_by = await tasks.tasks.latest_by_package(chosen)

        # Tags come from the index the watcher maintains, not from opening a
        # hundred and thirty manifests on every load.
        indexed = await package_tags.for_project(chosen)
        # A package the index has never seen is read once and recorded, so a
        # manifest that arrived while the watcher was not listening still shows
        # its tags. Bounded by packages never indexed, which is zero once the
        # project has been opened.
        unseen = [p for p in root.iterdir() if p.is_dir() and p.name not in indexed]
        for directory in unseen:
            tags = read_manifest_tags(directory / "manifest.json")
            await package_tags.set(chosen, directory.name, tags)
            indexed[directory.name] = tags

        packages: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for directory in sorted(p for p in root.iterdir() if p.is_dir()):
            files = [f for f in directory.rglob("*") if f.is_file() and not f.name.startswith(".")]
            earned = made_by[directory.name][3] if directory.name in made_by else []
            tags = _with_earned(indexed.get(directory.name, []), earned)
            for tag in tags:
                counts[tag] = counts.get(tag, 0) + 1
            packages.append({
                "slug": directory.name,
                # The manifest's own name first. A task is named after the job
                # it did — "Add problem-intro voiceover section — Two Sum" — and
                # the Library wants the subject, which is what the package
                # calls itself.
                "displayName": _manifest_title(directory / "manifest.json")
                or (made_by[directory.name][1] if directory.name in made_by else None)
                or directory.name.replace("-", " ").replace("_", " ").title(),
                "files": len(files),
                "path": f"{chosen}/{directory.name}",
                "tags": tags,
                "earnedTags": earned,
                "taskId": made_by[directory.name][0] if directory.name in made_by else None,
                "lastActivity": made_by[directory.name][2].timestamp() if directory.name in made_by else None,
            })

        # What was worked on last comes first; a package with no task goes last.
        packages.sort(key=lambda p: p["displayName"].lower())
        packages.sort(key=lambda p: p["lastActivity"] or 0, reverse=True)
        return {
            "packages": packages,
            # Ordered by how many packages carry each, so the pills that
            # actually divide the library come first. The UI groups them; what
            # the groups are is decided by the tags themselves, not here.
            "tags": [
                {"name": name, "count": count}
                for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
        }

    @app.get("/api/ideas", dependencies=guard)
    async def list_ideas(
        project: str | None = Query(default=None),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """A project's ideation log and proposals, the Library's other side.

        Latest activity first, like its packages. The operator reads these
        here; of the tasks, only power and ideation may (design/24).
        """
        chosen = await resolve_project(project)
        access.check(chosen)
        root = config.ideas_dir / chosen
        if not root.is_dir():
            return {"log": None, "ideas": []}
        made_by = await tasks.tasks.latest_by_package(chosen)
        ideas = []
        for directory in (p for p in root.iterdir() if p.is_dir()):
            made = made_by.get(directory.name)
            ideas.append({
                "slug": directory.name,
                "displayName": _manifest_title(directory / "manifest.json") or (made[1] if made else directory.name),
                "files": sum(1 for f in directory.rglob("*") if f.is_file()),
                "path": f"ideas/{chosen}/{directory.name}",
                "tags": _with_earned(read_manifest_tags(directory / "manifest.json"), made[3] if made else ["origin:ideation"]),
                "taskId": made[0] if made else None,
                "lastActivity": made[2].timestamp() if made else None,
            })
        # Each idea's Linear issue, where it has one: the Ideas view links to it.
        from .linear import LinearStore  # noqa: PLC0415

        issues = await LinearStore(db).issues_for([i["taskId"] for i in ideas if i["taskId"]])
        for idea in ideas:
            idea["linear"] = issues.get(idea["taskId"] or "")
        ideas.sort(key=lambda p: p["lastActivity"] or 0, reverse=True)
        log_file = root / "IDEAS.md"
        return {"log": f"ideas/{chosen}/IDEAS.md" if log_file.is_file() else None, "ideas": ideas}

    @app.get("/api/assets/animation", dependencies=guard)
    async def animation_info(
        path: str = Query(...), access: Access = Depends(access_dep)
    ) -> dict[str, Any]:
        """Duration, and the checkpoints this animation can be stepped through."""
        _check_asset_path(access, path)
        target = _resolve(config, path)
        if not target.is_file():
            raise HTTPException(404, "not a file")
        return {
            **animation.describe(target),
            "defaultSpeed": await SettingsStore(db).animation_speed(),
        }

    @app.get("/api/assets/animation/play", dependencies=guard)
    async def animation_play(
        path: str = Query(...),
        speed: float | None = Query(default=None, ge=0.1, le=8.0),
        segment: int | None = Query(default=None, ge=0),
        access: Access = Depends(access_dep),
    ) -> FileResponse:
        """The animation at a chosen speed, optionally just one checkpoint."""
        _check_asset_path(access, path)
        target = _resolve(config, path)
        if not target.is_file():
            raise HTTPException(404, "not a file")
        chosen = speed if speed is not None else await SettingsStore(db).animation_speed()
        served = await asyncio.to_thread(
            animation.variant, target, config.animation_cache, speed=chosen, segment=segment
        )
        # The type the file actually is. This said `image/gif` for everything,
        # from when animations only were GIFs; browsers sniffed an mp4 and
        # played it anyway, but a video announced as an image is a poor bet to
        # keep making — it is the kind of thing that decides whether a range
        # request or a cache entry behaves.
        media_type = mimetypes.guess_type(served.name)[0] or "application/octet-stream"
        return FileResponse(
            served,
            media_type=media_type,
            # Prefetching a video is pointless if activating the reel throws the
            # bytes away. These are content-addressed by mtime and etag, so a
            # short window is safe and a changed file still revalidates.
            headers={"cache-control": "private, max-age=300"},
        )

    @app.get("/api/assets/table", dependencies=guard)
    async def asset_table(
        path: str = Query(...),
        sheet: str | None = Query(default=None),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=tables.MAX_LIMIT),
        full: bool = Query(default=False, description="cells whole, for the cell someone opened"),
        access: Access = Depends(access_dep),
    ) -> dict[str, Any]:
        """One page of a data file, for the viewer."""
        _check_asset_path(access, path)
        return await _table(_resolve(config, path), sheet, offset, limit, full)

    page_key = secrets.token_bytes(32)

    def _page_signature(scope: str, expires: int) -> str:
        return hmac.new(page_key, f"{expires}:{scope}".encode(), hashlib.sha256).hexdigest()

    @app.get("/api/assets/page", dependencies=guard)
    async def asset_page(path: str = Query(...), access: Access = Depends(access_dep)) -> dict[str, str]:
        """Where the viewer can frame a package's HTML (design/13).

        A sandboxed page has no origin, so what it loads arrives without the
        session cookie: the URL itself carries the right to read that package.
        """
        _check_asset_path(access, path)
        if not _resolve(config, path).is_file():
            raise HTTPException(404, "not a file")
        expires = int(time.time()) + PAGE_TOKEN_S
        return {"url": f"/api/assets/page/{expires}-{_page_signature(_page_scope(path), expires)}/{path.strip('/')}"}

    @app.get("/api/assets/page/{token}/{path:path}")
    async def served_page(token: str, path: str) -> FileResponse:
        """A file of the package the token was signed for, and nothing else."""
        expires, _, signature = token.partition("-")
        scope = _page_scope(path)
        if (
            not expires.isdigit() or int(expires) < time.time()
            or not hmac.compare_digest(signature, _page_signature(scope, int(expires)))
        ):
            raise HTTPException(403, "this page has expired: open the file again")
        target = _resolve(config, path)
        if not target.is_file() or not target.is_relative_to(_resolve(config, scope)):
            raise HTTPException(404, "not a file")
        media_type, _ = mimetypes.guess_type(target.name)
        headers = {"access-control-allow-origin": "*"}
        if target.suffix.lower() in (".html", ".htm"):
            headers["content-security-policy"] = "sandbox allow-scripts allow-popups"
        return FileResponse(target, media_type=media_type or "application/octet-stream", headers=headers)

    @app.get("/api/assets/raw", dependencies=guard)
    async def raw_asset(
        path: str = Query(...), access: Access = Depends(access_dep)
    ) -> FileResponse:
        """Serves generated GIFs and other binaries to the viewer."""
        _check_asset_path(access, path)
        target = _resolve(config, path)
        if not target.is_file():
            raise HTTPException(404, "not a file")
        media_type, _ = mimetypes.guess_type(target.name)
        return FileResponse(target, media_type=media_type or "application/octet-stream")

    # A follow-up started by a worker (from a queued note) is announced the
    # same way one started from a button is.
    tasks.announce = _announce
    # Tasks a task starts in another thread say so there (deps.py).
    tasks.post = publish_message
    # The queue hands a finished survey back here, because planning from one
    # needs the thread store and the planner and the queue has neither.
    tasks.surveyed = _plan_from_survey

    # ------------------------------------------------------------------- ui

    # In production the API and the built UI share an origin, so a phone only
    # needs the one URL the server prints. Mounted last so /api wins.
    # Built widget bundles. `check_dir=False` so an install with no widgets
    # still starts; the directory can appear later without a restart because
    # StaticFiles resolves each request against the filesystem as it arrives.
    # Widgets are served out of the skills that provide them — see
    # `/api/widgets/{skill}/{version}/{widget}/index.js` above. There used to
    # be a `StaticFiles` mount over a top-level `widgets/` directory holding a
    # materialised copy of each, which meant a bundle could be built in one
    # place and served from the other. One silently was.

    # Game chat (before the UI's catch-all mount): games talk to their project's Chats thread (game_chat.py),
    # with a per-project token and CORS of their own.
    from .game_chat import GameChatCors, build_game_chat_router  # noqa: PLC0415

    app.include_router(build_game_chat_router(config, db, tasks, threads, publish_message))
    app.add_middleware(GameChatCors)

    web_dist = config.workspace / "web" / "dist"
    if (web_dist / "index.html").exists():
        app.mount("/", _SpaFiles(directory=web_dist, html=True), name="web")
        log.info("serving the UI from %s", web_dist)
    else:
        log.info("no built UI at %s — run `npm run build` in web/", web_dist)

    return app


# ------------------------------------------------------------------- helpers


class _SpaFiles(StaticFiles):
    """Static files, with unknown routes falling back to the app shell.

    The UI keeps its place in the URL, so a reload can ask for a path that only
    the client knows how to render. Plain `StaticFiles` answers 404 and the
    reload fails, which defeats the point of putting state in the URL.

    Only extensionless paths fall back: a missing `.js` or `.css` must stay a
    404 rather than quietly returning HTML, which turns a broken build into a
    confusing parse error instead of an obvious missing file.
    """

    async def get_response(self, path: str, scope: Any) -> Any:
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # StaticFiles raises rather than returning a 404 response, so the
            # fallback has to catch rather than inspect.
            # An unknown API route must stay a 404: answering it with the app
            # shell turns a client bug into a confusing HTML parse error.
            if (
                exc.status_code != 404
                or PurePosixPath(path).suffix
                or path.startswith("api/")
            ):
                raise
            response = await super().get_response("index.html", scope)
        # The shell names the build's hashed scripts, so a browser must check
        # it on every visit: without a Cache-Control it may reuse a stale copy
        # (heuristic freshness) and run the previous build. Revalidating is
        # cheap, an etag match answers 304.
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["cache-control"] = "no-cache"
        return response


def _check_asset_path(access: Access, path: str) -> None:
    """Refuse an asset path outside the caller's projects.

    Assets are addressed by path rather than by slug, and the first segment is
    the project — `yoga/bird-of-paradise-pose/poses/x.json`. This is the one
    surface where guessing a string is enough to reach another project's work,
    so every asset route has to run it, not just the listing one.

    An empty path is the assets root, which lists the projects themselves; only
    a caller who can see everything gets that.
    """
    if access.unrestricted or access.is_admin:
        return
    parts = path.strip("/").split("/") if path.strip("/") else []
    # Ideas are addressed `ideas/<project>/...`, beside the assets.
    first = parts[1] if parts[:1] == ["ideas"] and len(parts) > 1 else parts[0] if parts else ""
    if not first or first == "ideas":
        raise HTTPException(status_code=404, detail="not found")
    access.check(first)


def _page_scope(path: str) -> str:
    """The package a path is in: the project and directory, after `ideas/` if there."""
    parts = [part for part in path.strip("/").split("/") if part]
    return "/".join(parts[:3 if parts[:1] == ["ideas"] else 2])


def _resolve(config: Config, path: str) -> Path:
    """Resolve a client-supplied path inside the assets root, or 403/404."""
    root = config.assets_dir.resolve()
    if path.strip("/").split("/")[0] == "ideas":
        root, path = config.ideas_dir.resolve(), path.strip("/")[len("ideas"):].lstrip("/")
    candidate = (root / path).resolve()
    if candidate != root and root not in candidate.parents:
        raise HTTPException(403, "path is outside the assets directory")
    if not candidate.exists():
        raise HTTPException(404, "not found")
    return candidate


def _rel(config: Config, path: Path) -> str:
    ideas = config.ideas_dir.resolve()
    if path == ideas or ideas in path.parents:
        return f"ideas/{path.relative_to(ideas)}"
    return str(path.relative_to(config.assets_dir.resolve()))


def _safe_dsn(dsn: str) -> str:
    from .db import _safe

    return _safe(dsn)


def _projects(config: Config) -> list[str]:
    """Sibling directories of the assets root, each its own project."""
    root = config.assets_dir.parent
    if not root.exists():
        return [config.project]
    return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))


def _existing_slugs(config: Config, project: str | None = None) -> set[str]:
    directory = config.project_dir(project)
    if not directory.exists():
        return set()
    return {p.name for p in directory.iterdir() if p.is_dir()}


def _project_files(config: Config, project_slug: str) -> list[tuple[str, int]]:
    """The operator's source files, for the planner: name and size each.

    The planner is tool-less, so this is its only sight of what was ever
    uploaded to the project. Without it a batch of briefs was written around
    "a single operator-uploaded PDF print" no upload had ever produced —
    thirty tasks, each stopping to ask for a file that was not there, while
    the file that WAS there sat unnoticed beside them.
    """
    try:
        root = config.project_datasets(project_slug)
        return [
            (f.name, f.stat().st_size)
            for f in sorted(root.iterdir())
            if f.is_file() and not f.name.startswith(".")
        ]
    except OSError:
        return []

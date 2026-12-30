"""Task and event model shared by the queue, the runner, and the HTTP API."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal


class TaskState(str, Enum):
    #: Waiting for dex to be idle (todos.py). Behind everything else: it moves
    #: to queued when nothing else runs, and comes back here when something does.
    TODO = "todo"
    QUEUED = "queued"
    RUNNING = "running"
    #: Blocked on a clarifying question or a tool approval from the operator.
    AWAITING_INPUT = "awaiting_input"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    #: Stopped mid-run and waiting to go again — because dex made room for
    #: higher-priority work, or because the server died under it. One state,
    #: because there is one thing to do about it: start it again. Not terminal;
    #: nobody needs to intervene.
    PAUSED = "paused"
    #: Waiting on tasks it started or continued (`waiting_on`). Holds no worker
    #: slot and no timeout runs; dex queues it again, ahead of other work, once
    #: they are all done, and tells it how they went (`wake_note`).
    BLOCKED = "blocked"
    #: Taken out of the thread and out of every listing, without touching what
    #: it produced. Not a failure and not a deletion: the package it built is
    #: still on disk and still in the Library, but the task itself is done
    #: being looked at.
    ARCHIVED = "archived"

    @property
    def terminal(self) -> bool:
        return self in (
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.ARCHIVED,
        )

    @property
    def waiting(self) -> bool:
        """Will run again without anyone asking."""
        return self in (TaskState.TODO, TaskState.QUEUED, TaskState.PAUSED, TaskState.BLOCKED)

    @property
    def resumable(self) -> bool:
        """Ended without finishing, so continuing it may still be worthwhile."""
        return self in (TaskState.FAILED, TaskState.CANCELLED)

    @property
    def continuable(self) -> bool:
        """Stopped short, and can be put straight back in the queue.

        Wider than `resumable`, which governs forking a continuation: a paused
        task has not failed at all, it is simply waiting, and the way to
        continue it is to queue the same row again.
        """
        return self in (TaskState.PAUSED, TaskState.FAILED, TaskState.CANCELLED)

    @property
    def pausable(self) -> bool:
        """Running or about to; pausing it means it goes again later."""
        return self in (
            TaskState.TODO,
            TaskState.QUEUED,
            TaskState.RUNNING,
            TaskState.AWAITING_INPUT,
        )


EventType = Literal[
    "settings",
    "cost",
    "task_message",
    "task_message_delivered",
    "thread_message",
    "thread_busy",
    "task_created",
    "task_state",
    #: A task started or continued another and now depends on it (deps.py).
    "task_dependency",
    "text",
    "text_delta",
    "thinking",
    "thinking_delta",
    "block_end",
    "tool",
    "tool_result",
    "question",
    "question_answered",
    "approval",
    "approval_resolved",
    "diff",
    "asset",
    #: A package's tags changed, because its manifest did.
    "tags",
    #: A package's order of magnitude changed, because a task wrote to it (changes.py).
    "package_sizes",
    #: The local model proxy's reading of the Mac and its server while a task's
    #: model runs: power, DRAM, GPU, tokens per second (runner._machine).
    "machine",
    #: What the local model proxy (the model router) counted for this task's own
    #: requests: its token totals, phase times and latest prompt size, which the
    #: task panel reads its token stats from (runner._proxy_stats_loop).
    "proxy_stats",
    "result",
    "error",
]


#: Scopes whose run is a turn of a conversation rather than generation work: a
#: design turn and a survey are both agent runs someone is sitting in a thread
#: waiting for. They are tasks so they get the activity surface, but they are
#: budgeted as chats — see `Task.interactive`.
INTERACTIVE_SCOPES = ("design", "survey", "chat", "todos")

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


async def model_choices() -> list[dict[str, Any]]:
    """Claude's models, then the Antigravity ones the Google plan offers
    (design/27), then OpenCode Go's (design/28), then Codex's on the ChatGPT
    plan, every model at every effort it offers (design/29).

    Each list is a subprocess, read at most every ten minutes, and never on
    the event loop. The harnesses are imported here, not above: this module is
    imported everywhere, and they are only ever asked for their lists.
    """
    from . import antigravity, codex, opencode  # noqa: PLC0415

    google, go, openai = await asyncio.gather(asyncio.to_thread(antigravity.choices),
                                              asyncio.to_thread(opencode.choices),
                                              asyncio.to_thread(codex.choices))
    return MODEL_CHOICES + google + go + openai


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


@dataclass(slots=True)
class Event:
    type: EventType
    data: dict[str, Any]
    task_id: str | None = None
    seq: int = 0
    ts: float = field(default_factory=time.time)
    #: Which project this event belongs to. Carried on the event because the
    #: live fan-out is in-process with no database round trip, so filtering a
    #: subscriber's stream to the projects they may see cannot join to `tasks`.
    project: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "type": self.type,
            "taskId": self.task_id,
            **self.data,
        }


@dataclass
class Task:
    """One algorithm-generation request and everything the server knows about it."""

    problem: str
    title: str
    slug: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    state: TaskState = TaskState.QUEUED
    created_at: float = field(default_factory=time.time)
    #: Who set the task in motion: a logged-in user's name, or `dex:<kind>`
    #: when dex's own machinery (the ideation cycle, a todo) did.
    created_by: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    cost_usd: float | None = None
    turns: int | None = None
    session_id: str | None = None
    #: The chat thread this task was started from, if any.
    thread_id: str | None = None
    #: The project whose directory and guide this task works under.
    project: str | None = None
    #: Which attempt this is, and the task it descends from.
    attempt: int = 1
    parent_id: str | None = None
    #: The agent session this run picked up, when it is a resume.
    resumed_from: str | None = None
    #: Directory to write into, when it differs from `slug` (a resumed attempt
    #: continues its parent's package rather than opening a new one).
    output_slug: str | None = None
    #: The model this attempt runs on, resolved when it was submitted.
    model: str | None = None
    #: True while `cost_usd` is a running estimate rather than the agent's own
    #: reported total.
    cost_is_estimate: bool = False
    #: Token counts from the agent's result. `thinking_tokens` is the part of
    #: `output_tokens` spent thinking, not an extra alongside it.
    tokens: dict[str, int] = field(default_factory=dict)
    #: The context window after the main agent's latest model call
    #: (`pricing.context_tokens`): what it holds now, not a total over the task.
    context_tokens: int | None = None
    #: Files the watcher has seen appear under this task's output directory.
    artifacts: list[str] = field(default_factory=list)
    #: Set when the task is executing, so it can be cancelled.
    runtime: asyncio.Task[None] | None = field(default=None, repr=False)
    #: question_id / approval_id -> future the agent is parked on.
    pending: dict[str, asyncio.Future[Any]] = field(default_factory=dict, repr=False)
    #: Which of `pending` are tool approvals rather than questions. Only these
    #: may be released by the auto-approve toggle; a question needs a person.
    pending_approvals: set[str] = field(default_factory=set, repr=False)
    #: Set just before dex cancels a run to make room, so the runner records it
    #: as paused rather than cancelled.
    preempted: bool = field(default=False, repr=False)
    #: Set just before an *archive* cancels a run. Without it the runner writes
    #: the ending it would have written anyway -- a pause -- and although the
    #: database refuses to move a task out of `archived`, the event it emits
    #: has already told the UI otherwise. The row said archived and the screen
    #: said paused, which is what made archiving look like it did nothing.
    archived: bool = field(default=False, repr=False)
    #: Messages typed into a running chat task (a game's in-game chat). The
    #: runner reads them while the agent works and hands each one straight to
    #: the live session: it interrupts the current turn and sends the message
    #: as the next one, so the player can steer without waiting. None for a
    #: task that is not running, or not a chat.
    inbox: asyncio.Queue[str] | None = field(default=None, repr=False)
    #: Set when a follow-up note is queued for this task while it runs (a
    #: parent task's `follow_up`, design/18). The run takes the note at its
    #: next step: the next tool call is refused with the note in its place,
    #: or, if the turn ends first, the note is sent as the next turn. Before,
    #: it waited for the whole run to end and started another attempt.
    notes_waiting: bool = field(default=False, repr=False)
    #: Human-readable note about what the agent is doing right now.
    activity: str | None = None
    #: Claim order among queued work: higher first (deps.py). 1 is a task
    #: woken because what it waited on is done; 2 one the operator prioritized
    #: (with everything it waits on). Claiming resets it to 0.
    priority: int = 0
    #: What `priority` was when `claim()` took the row, before the reset to 0.
    #: A claim handed straight back to the queue (queue.py's spent-model
    #: branch, and the capacity re-check) restores it, so a woken or
    #: prioritized task keeps its ordering advantage instead of re-entering
    #: the queue at zero. 0 on a task that was not freshly claimed.
    preclaim_priority: int = 0
    #: What this task is allowed to touch. `package` is one package directory,
    #: which is nearly everything. `project` widens it to the project as a
    #: whole, for a small uniform edit across packages that already exist —
    #: adding a field to every manifest, say. Never wider than one project.
    scope: str = "package"
    #: Paused by the operator rather than by dex making room. A task dex paused
    #: goes again by itself when there is capacity; one the operator paused
    #: waits to be told, or the button means nothing.
    held: bool = False
    #: Where in the operator's own material this task's work came from — a
    #: range of a PDF, a section of a document, a URL they gave. Set from the
    #: survey segment the planner built this task out of, and kept so the Files
    #: tab can show what went *in* beside what came out.
    anchor: dict[str, Any] | None = None
    #: While blocked: the task ids it waits for. Cleared when it is woken.
    waiting_on: list[str] | None = None
    #: What dex tells a woken task about the tasks it waited for.
    wake_note: str | None = None
    #: How it runs, inherited by the tasks it starts or continues ({"e2e": False}).
    options: dict[str, Any] = field(default_factory=dict)

    @property
    def e2e(self) -> bool:
        """Whether end-to-end tests run in this task (on unless someone turned them off)."""
        return (self.options or {}).get("e2e") is not False

    @property
    def attribution(self) -> str | None:
        """Who the work of this task is attributed to.

        `dex` for the runs dex's own machinery set in motion — the ideation
        cycle, a todo, and everything they start (`dex:` is the prefix only
        dex's machinery writes, the same one the task boxes read). Otherwise
        the person `created_by` recorded: a signed-in user's username, or a
        remote sender's email. `None` when nobody is recorded, and the
        attribution is left to whatever fallback the writing tool has.
        """
        if self.is_ideation or (self.created_by or "").startswith("dex:"):
            return "dex"
        return self.created_by

    @property
    def project_wide(self) -> bool:
        return self.scope == "project"

    @property
    def is_chat(self) -> bool:
        """A conversation started from inside a game (dex's game-chat API).

        Like a design turn it is a chat that runs as a task, so it gets the
        whole activity surface; unlike one it works on a game: it may build
        packages in its own directory and write into the game it came from.
        A turn that only answers is a success, not an empty package.
        """
        return self.scope == "chat"

    @property
    def is_todos(self) -> bool:
        """The run that scouts a request and splits it into todos (todos.py). Someone is waiting on it."""
        return self.scope == "todos"

    @property
    def is_ideation(self) -> bool:
        """A project's one ideation task: it runs when nothing else does (todos.py)."""
        return self.scope == "ideation"

    @property
    def approval(self) -> str | None:
        """A todo's: pending, approved or rejected. Only an approved one runs."""
        return (self.options or {}).get("approval")

    @property
    def proposed(self) -> bool:
        """A todo an ideation task proposed, which the operator decides on."""
        return bool((self.options or {}).get("proposed"))

    @property
    def todo(self) -> Any:
        """Set on a todo and all it spawns: they give way to regular work."""
        return (self.options or {}).get("todo")

    @property
    def is_power(self) -> bool:
        """A code change anywhere: dex itself, or any directory outside it.

        The one scope not confined to its package, and the one that may never
        make content (permissions.py). Other tasks start it as a dependency
        (`start_power_task`) when what they need is a change to code.
        """
        return self.scope == "power"

    def design_payload(self) -> dict[str, str]:
        """The conversation a design turn carries, unpacked.

        A task has one `problem` string and a design turn needs three things:
        what was just said, the guide as it stands, and the history. They are
        packed as JSON into `problem` rather than given columns of their own,
        because only this one scope has them and a nullable column per field
        would be three columns empty on every other row.
        """
        import json

        try:
            packed = json.loads(self.problem)
            if isinstance(packed, dict) and "message" in packed:
                return {
                    "message": str(packed.get("message", "")),
                    "guide": str(packed.get("guide", "")),
                    "history": str(packed.get("history", "(nothing yet)")),
                }
        except (ValueError, TypeError):
            pass
        # A design task created before this format, or by hand: the whole
        # problem is the message, which is still a usable turn.
        return {"message": self.problem, "guide": "", "history": "(nothing yet)"}

    @property
    def is_survey(self) -> bool:
        """A pre-planning pass over the attached sources, run as a task.

        Same reasoning as `is_design`: it is a real agent run with tools, so
        making it a task gives it the activity surface, the cost accounting and
        the retry behaviour rather than reimplementing all three beside the
        chat. It produces no package — its output is a JSON survey that the
        planner then reads.
        """
        return self.scope == "survey"

    def survey_payload(self) -> dict[str, Any]:
        """What a survey turn carries, unpacked.

        Packed into `problem` for the same reason a design turn's is: one
        string field, several things to say, and no appetite for four nullable
        columns that only one scope ever fills.
        """
        import json

        try:
            packed = json.loads(self.problem)
        except (ValueError, TypeError):
            packed = None
        if not isinstance(packed, dict):
            return {"message": self.problem, "attachments": [], "urls": [], "guide": ""}
        return {
            "message": str(packed.get("message", "")),
            "attachments": [str(a) for a in packed.get("attachments") or []],
            "urls": [str(u) for u in packed.get("urls") or []],
            "guide": str(packed.get("guide", "")),
        }

    @property
    def interactive(self) -> bool:
        """Whether someone is waiting on this run in a chat thread.

        A design turn and a survey are chat turns that happen to run as tasks.
        They used to be budgeted as tasks too, which meant a reply the operator
        was waiting for queued behind however much generation work was in front
        of it — and could be paused to make room for a planner call. The two
        ceilings are separate now: this is what tells the queue which one a row
        belongs under.
        """
        return self.scope in INTERACTIVE_SCOPES

    @property
    def is_design(self) -> bool:
        """A turn of the project design chat, run as a task.

        It is a task so that it gets the whole activity surface for free —
        streamed text, collapsed thoughts, tool calls, diffs, and `ask_user` —
        rather than a second, thinner viewer reimplementing them.
        """
        return self.scope == "design"

    def project_dir(self, assets_dir: Path, project: str | None = None) -> Path:
        """The project's own directory, which is where its guide lives."""
        chosen = self.project or project
        return assets_dir / chosen if chosen else assets_dir

    @property
    def builds_package(self) -> bool:
        """Whether this task has a package directory of its own to fill.

        The three scopes that do not — a project-wide sweep, a design turn, a
        survey — work in the project root or write nothing at all, so neither
        their output directory nor the check on what landed in it can be about
        a package.
        """
        return not (self.project_wide or self.is_design or self.is_survey)

    @property
    def files_path(self) -> str | None:
        """Where the Files tab finds this task, when it is not its package."""
        if self.is_ideation:
            return f"ideas/{self.project}"
        return f"ideas/{self.project}/{self.output_slug or self.slug}" if self.proposed else None

    @property
    def spec_path(self) -> str | None:
        """A todo's SPEC.md: what it was asked to do, before it ever runs."""
        if not (self.is_power and self.todo):
            return None
        base = self.files_path or f"{self.project}/{self.output_slug or self.slug}"
        return f"{base}/SPEC.md"

    def output_dir(self, assets_dir: Path, project: str | None = None) -> Path:
        """Where this task writes: its package, or the whole project.

        A project-wide task has no package of its own — it edits packages that
        are already there — so its directory is the project root.
        """
        root = self.project_dir(assets_dir, project)
        if self.is_ideation or self.proposed:
            # Ideas are not assets: `ideas/<project>/`, with the log, and a
            # directory in it for each proposal (design/24).
            ideas = assets_dir.parent / "ideas" / root.name
            return ideas if self.is_ideation else ideas / (self.output_slug or self.slug)
        if not self.builds_package:
            return root
        return root / (self.output_slug or self.slug)

    def to_json(self, assets_dir: Path) -> dict[str, Any]:
        return {
            "id": self.id,
            "threadId": self.thread_id,
            "project": self.project,
            "title": self.title,
            "slug": self.slug,
            "problem": self.problem,
            "state": self.state.value,
            "activity": self.activity,
            "createdAt": self.created_at,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "error": self.error,
            "costUsd": self.cost_usd,
            "turns": self.turns,
            "outputDir": str(self.output_dir(assets_dir)),
            "artifacts": sorted(self.artifacts),
            "pending": sorted(self.pending),
            "attempt": self.attempt,
            "parentId": self.parent_id,
            "sessionId": self.session_id,
            "resumedFrom": self.resumed_from,
            # What the UI may offer for this task right now.
            "outputSlug": self.output_slug or self.slug,
            "filesPath": self.files_path,
            "specPath": self.spec_path,
            # The task that spawned this todo, when it was one (`options["todo"]`).
            "spawnedBy": self.todo if self.is_power and isinstance(self.todo, str) else None,
            "model": self.model,
            "scope": self.scope,
            "held": self.held,
            "anchor": self.anchor,
            "waitingOn": self.waiting_on or [],
            "options": self.options or {},
            "costIsEstimate": self.cost_is_estimate,
            "tokens": self.tokens or None,
            "contextTokens": self.context_tokens,
            "canResume": self.state.resumable,
            "canRerun": self.state.terminal,
            # Restart resurrects this task in place; rerun makes a new one.
            # Archiving is a decision to stop, so only the second is offered --
            # `restart()` refuses an archived task, and a button that quietly
            # does nothing is worse than no button.
            "canRestart": self.state is not TaskState.ARCHIVED,
            "canPause": self.state.pausable,
            "priority": self.priority,
            # Queued, paused or waiting work can be moved to the front.
            "canPrioritize": self.state in (TaskState.TODO, TaskState.QUEUED, TaskState.PAUSED, TaskState.BLOCKED)
            and self.priority < 2 and self.approval not in ("pending", "rejected"),
            "approval": self.approval,
            # A proposed todo stays open to a change of mind until it starts.
            "canApprove": self.proposed and self.state is TaskState.TODO and self.approval != "approved",
            "canReject": self.proposed and self.state is TaskState.TODO and self.approval != "rejected",
            "canContinue": self.state.continuable,
            # Anything can be archived except what is already archived; a
            # running task is stopped first.
            "canArchive": self.state is not TaskState.ARCHIVED,
        }


def slugify(text: str, taken: set[str] | None = None) -> str:
    """Directory-safe name for a problem, e.g. 'Two Sum' -> 'two-sum'."""
    cleaned = "".join(c.lower() if c.isalnum() else "-" for c in text.strip())
    slug = "-".join(part for part in cleaned.split("-") if part)[:48].strip("-") or "task"
    if taken and slug in taken:
        suffix = 2
        while f"{slug}-{suffix}" in taken:
            suffix += 1
        slug = f"{slug}-{suffix}"
    return slug


def continued_problem(task: "Task", note: str) -> str:
    """The brief for a follow-up or resumed attempt at `task`.

    An ordinary task's problem is prose, so the note is appended to it. A
    design turn's is JSON — the message, the guide as it stood, and the
    history — and appending prose to that leaves a string that no longer
    parses. `design_payload` then falls back to treating the whole blob as the
    message, so the continued turn ran with an empty guide and no history: it
    would rewrite the project's guide from nothing. The note goes inside the
    message instead, and the rest of the conversation is carried through
    untouched.
    """
    import json

    if not task.is_design:
        return f"{task.problem}\n\n{note}"

    payload = task.design_payload()
    return json.dumps({
        "message": f"{payload['message']}\n\n{note}",
        "guide": payload["guide"],
        "history": payload["history"],
    })

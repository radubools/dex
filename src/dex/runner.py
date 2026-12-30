"""Runs a single generation task through the Claude Agent SDK."""

from __future__ import annotations

import asyncio
import re
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import contextlib
import logging

from claude_agent_sdk import (
    AssistantMessage,
    StreamEvent,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TERMINAL_TASK_STATUSES,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    tool,
)

from . import antigravity, codex, opencode, pricing, throughput
from .artifacts import is_artifact
from .bus import EventBus
from .config import Config
from .store import SettingsStore, TaskMessageStore, TaskStore, ThreadStore
from .diffs import FileChange, preview_change
from .models import Event, Task, TaskState
from . import local_sources, skills, surveyor, widgets
from .changes import describe, file_lines, files_section, is_code, is_work
from .sql import ReadOnlyPool, check, readonly_dsn
from .steps import step_title
from .summary_links import summary_links
from .threads import ThreadMessage
from .permissions import PermissionPolicy
from .prompts import (
    DESIGN_SYSTEM, GENERATION_SYSTEM, IDEATION_SYSTEM, SURVEY_SYSTEM, TODOS_SYSTEM, ideation_prompt,
    power_prompt, power_system, todos_prompt,
    design_prompt, finish_review_prompt, generation_prompt, survey_prompt,
)
from .usage import is_usage_limit_error, limit_pause_note, provider_window, resets_in

#: Largest single message the agent SDK will read from the CLI (default 1 MB).
AGENT_MAX_BUFFER_BYTES = 32 * 1024 * 1024


log = logging.getLogger("dex.runner")

#: The parts of the local model proxy's machine snapshot a `machine` event keeps
#: (scripts/local_model_proxy.py): power draw, DRAM bandwidth, the GPU's busy
#: share and clock, and the server's tokens per second with their TFLOPS.
MACHINE_KEYS = ("power", "watts", "dram", "gpu", "tokens")
#: Fewest seconds between two `machine` events of one run.
MACHINE_EVERY_S = 5.0
#: Seconds between two readings of what the model router counted for this task's own
#: requests (its /api/tasks, summed by the X-Task-Id every local request carries): a
#: local model's token stats are the router's counts, which are the server's own,
#: while the agent's reports of them add up wrong (runner._proxy_stats_loop).
PROXY_STATS_EVERY_S = 10.0


def manim_available() -> bool:
    """Whether animations can be rendered.

    Checked by import, not by looking for a `manim` on PATH: dex runs from a
    virtualenv that is not activated, so PATH may hold a different manim (a
    pyenv shim, say) or none at all, while the one that matters is the one this
    interpreter can import.
    """
    return importlib.util.find_spec("manim") is not None


AUTH_HINT = (
    "The Claude Agent SDK has no credentials. Either export an API key:\n"
    "  export ANTHROPIC_API_KEY=sk-ant-...\n"
    "or use a Claude subscription — for a long-running server, mint a one-year\n"
    "token so it does not expire mid-task:\n"
    "  claude setup-token   →   export CLAUDE_CODE_OAUTH_TOKEN=...\n"
    "(see https://code.claude.com/docs/en/authentication)"
)

#: Checked in the CLI's own precedence order, so what dex reports is what the
#: agent will actually authenticate with when more than one is set.
AUTH_ENV_VARS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")

_auth_cache: tuple[float, str | None] = (0.0, None)
_AUTH_CACHE_TTL = 15.0


def bundled_cli() -> Path | None:
    """The Claude Code binary the SDK will spawn, if it ships one."""
    import claude_agent_sdk

    candidate = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if candidate.exists():
        return candidate
    found = shutil.which("claude")
    return Path(found) if found else None


def credential_source() -> str | None:
    """How the agent will authenticate, or None if it cannot.

    An env var is not the only way in: the SDK spawns the Claude Code CLI, so a
    subscription sign-in stored by `claude auth login` works too and shows up
    nowhere in the environment. Asking the CLI is the only reliable check.
    """
    global _auth_cache
    for var in AUTH_ENV_VARS:
        if os.environ.get(var):
            return var

    cached_at, cached = _auth_cache
    if time.time() - cached_at < _AUTH_CACHE_TTL:
        return cached

    source = None
    cli = bundled_cli()
    if cli is not None:
        try:
            # Spawning the CLI costs ~1s, hence the cache.
            result = subprocess.run(
                [str(cli), "auth", "status"], capture_output=True, text=True, timeout=20
            )
            status = json.loads(result.stdout or "{}")
            if status.get("loggedIn"):
                source = f"claude auth login ({status.get('authMethod', 'unknown')})"
        except (OSError, subprocess.SubprocessError, ValueError):
            source = None
    _auth_cache = (time.time(), source)
    return source


def has_credentials() -> bool:
    return credential_source() is not None


def is_auth_error(message: str) -> bool:
    lowered = message.lower()
    return "not logged in" in lowered or "authentication_failed" in lowered or "please run /login" in lowered


def chat_interjection(text: str, chat: bool = True) -> str:
    """A message someone typed while a task was working, as its next turn."""
    sender = "The player just sent this message from the game" if chat else "The operator just sent this message"
    return (
        f"{sender} while you were working "
        "(your previous step was interrupted to hand it to you). Take it into "
        "account, then carry on with whatever still makes sense:\n\n" + text.strip()
    )



def note_between_steps(bodies: list[str], *, call: bool) -> str:
    """Follow-up notes that arrived while the task was working, at its next step.

    On Claude they follow the call that just ran (a PostToolUse hook); on the
    other agents they take the next call's place (it is refused); at the end
    of a turn they are the next one.
    """
    notes = "\n\n".join(f"- {b.strip()}" for b in bodies)
    head = ("Not run: a follow-up note for this task arrived while you were working, and it comes "
            "first. Take it into account, then carry on with whatever still makes sense (make this "
            "call again if you still need it):" if call else
            "A follow-up note for this task arrived while you were working. Take it into account "
            "before you finish, then carry on:")
    return f"{head}\n\n{notes}"


#: Sent to a resumed session that answered with an empty turn.
#: Appended to the brief of a task whose end-to-end tests are off.
E2E_OFF = (
    "\n\n## End-to-end tests are off for this task\n\n"
    "Whoever asked for this task turned end-to-end tests off (quicker, untested), and the "
    "tasks you start or continue inherit that. Do not run end-to-end tests in the game "
    "(game-story's `story.e2e`, the engine's story-e2e tool) or write their reports, and "
    "ignore what `story.done` says about them. Every other check still applies: validate "
    "the package, read the outline, look at the previews. The game installs it untested "
    "(`--allow-untested`).\n"
)

#: A turn that failed on the connection to the model, not on anything the
#: model did: a dropped or refused connection, a timeout, or a gateway that
#: lost the reply ("Upstream response was not valid JSON"). Retried on the same
#: session, for every provider, CONNECTION_RETRIES times, waiting
#: RETRY_BASE_S and doubling each time. Limits, overloads and the rest fail.
CONNECTION_ERROR = re.compile(
    r"connection (error|reset|refused|closed|aborted|lost)|ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE"
    r"|socket hang up|network (error|is unreachable)|fetch failed|timed? ?out"
    r"|upstream (request failed|response was not valid|connect)",
    re.I,
)
CONNECTION_RETRIES = 5
RETRY_BASE_S = 5.0

#: How long a run stays open after its last turn for background work the agent
#: started (a command run with run_in_background, a background subagent; in
#: OpenCode a command that outgrew its two minutes, or a subagent). The harness
#: starts a turn of its own when each one finishes, so the agent reads the
#: result; closing the session earlier kills the job and loses that turn.
BACKGROUND_WAIT_S = float(os.environ.get("DEX_BACKGROUND_WAIT_S", 2 * 60 * 60))
#: The same when only background commands are left: a dev server or a `tail -f`
#: never ends, so a run waiting on one alone gives up sooner.
BACKGROUND_SHELL_WAIT_S = float(os.environ.get("DEX_BACKGROUND_SHELL_WAIT_S", 30 * 60))
#: Claude task types that are delegated agent work (the SDK's own list).
AGENT_TASK_TYPES = frozenset({"local_agent", "local_workflow", "remote_agent", "subagent"})

#: What a retried turn is told: the session holds the turn up to the failure.
CARRY_ON = (
    "The connection to the model failed in the middle of your last step, and has been "
    "restored. Carry on from where you stopped; do not repeat work already done."
)

RESUME_NUDGE = (
    "You were interrupted (the dex server restarted or paused this task) and the "
    "session has just been resumed. Carry on from where you stopped: look at what "
    "is already in your task directory, then continue the work your brief asks for."
)
#: Sent first to a follow-up's resumed session when auto-compact is on: the
#: agent's own slash command, which replaces the history with its summary.
COMPACT = "/compact"

#: Put in front of the brief when a resumed session could not run at all.
FRESH_AFTER_LOST_SESSION = (
    "Note: this task ran before and was interrupted; its earlier agent session "
    "could not be resumed. Work it already did is in your task directory: read "
    "it first and continue from there rather than starting over.\n\n"
)

#: dex's answer to a utility question that offers nothing to choose from.
NOTHING_TO_PROPOSE = ("Nothing to propose: skip the shared-utilities step (it is optional; to skip it, "
                      "just do not call ask_user) and finish the task.")


class TaskRunner:
    """Owns one task's agent session and translates it into bus events."""

    def __init__(
        self,
        task: Task,
        config: Config,
        bus: EventBus,
        store: TaskStore,
        settings: SettingsStore,
    ) -> None:
        self.task = task
        self.config = config
        self.bus = bus
        self.store = store
        self.settings = settings
        #: Set by the queue after construction: re-decide the usage hold now,
        #: so the rest of the fleet stops being dispatched the moment the CLI
        #: rejects work. None on a runner built directly (a test, say).
        self.on_limit_reading: Any = None
        self.task_dir = task.output_dir(config.assets_dir, config.default_project)
        #: Set by wait_for_tasks: the ids this run ends blocked on (deps.py).
        self._park_on: list[str] | None = None
        #: Whether dex ended a parked run's turn itself: the agent was parked by
        #: wait_for_tasks and carried on calling tools instead of ending its turn.
        self._park_cut = False
        #: Whether this run's agent is Claude's CLI, which runs `hooks`: notes
        #: and parking then go through hooks (`_hooks`). The other agents reach
        #: dex only through the permission gate, so for them both are refusals
        #: of the next call (`_with_diffs`).
        self._native_hooks = False
        #: The task graph (deps.Dependencies), set by the queue.
        self.graph = None
        #: The enabled skills as they were before this task ran, so a
        #: promotion can publish a new version without losing the old one.
        self._skill_snapshot: dict[str, Path] = {}
        self._skill_snapshot_dir: Path | None = None
        #: Set by the queue for a survey run, so its result reaches the planner.
        #: Declared here so a runner built directly — in a test, say — has the
        #: attribute rather than failing on the one line that reads it.
        self.surveyed: Any = None
        #: Streaming block index -> the id the UI accumulates deltas under.
        self._blocks: dict[int, str] = {}
        self._block_kinds: dict[int, str] = {}
        #: Whether this transport streams thinking at all. Set by the first
        #: thinking delta and never cleared: one delta proves the deltas are
        #: coming, so no completed block ever needs emitting whole.
        self._thinking_streams = False
        #: Running list-price estimate, so a task shows spend while it works
        #: instead of nothing until it finishes.
        self._estimated_cost = 0.0
        #: Each message's usage so far. The SDK hands a message over once per
        #: content block, each repeating its usage, so counting them as they
        #: come would bill most messages about three times.
        self._message_usage: dict[str, dict[str, float]] = {}
        #: Each message's raw usage so far, merged over its parts.
        self._message_raw: dict[str, dict[str, Any]] = {}
        #: Times each model call, for input and output tokens per second.
        self._meter = throughput.Meter()
        #: When this run last emitted the local model proxy's machine snapshot.
        self._machine_sent = 0.0
        #: The poll reading the model router's per-task stats for this run (a local
        #: model's token stats), and the last reading it emitted.
        self._proxy_stats: asyncio.Task[Any] | None = None
        self._proxy_last: dict[str, Any] | None = None
        #: What the task's `task_usage` rows already hold: the router's readings
        #: are filed as the difference from it, so a resumed task's earlier spend
        #: is not counted twice. Read once when the poll starts.
        self._proxy_persisted: dict[str, float] | None = None
        #: When each streamed block's first delta came, by index.
        self._block_started: dict[tuple[Any, int], float] = {}
        #: The API message each lane is streaming, to file its final usage under.
        self._streaming_message: dict[Any, str | None] = {}
        #: This run's cost per rollup row, to correct to the agent's own total.
        self._run_costs: dict[tuple[datetime, str], float] = {}
        #: The skill spend goes to now. '' until the task touches one.
        self._skill = "power" if task.is_power or task.is_ideation else ""
        self._skill_named = task.is_power or task.is_ideation
        self._attribution: skills.Attribution | None = None
        #: Rollup writes keep their order: naming a skill must follow what it moves.
        self._usage_lock = asyncio.Lock()
        self._added_todos = 0
        #: The follow-ups this run took while it worked (notes and live chat
        #: messages), in order: the pre-finish review checks them against the
        #: request (`_finish_review`).
        self._run_notes: list[str] = []
        #: Whether the pre-finish review has been given this run already: once
        #: per run, so a task that ends after it is not held open by it again.
        self._finish_checked = False
        #: Set while the pre-finish review's turn is the one running: its
        #: ResultMessage closes no result the panel or a thread shows (the run
        #: closes on the turn before it, or on the resumed run's when the
        #: review started work). Cleared when an interjection cuts the turn.
        self._review_result = False
        #: A write's lines, until its tool says it happened (changes.py).
        self._pending_changes: dict[str, FileChange] = {}
        self._changed_paths: set[str] = set()
        #: What each write that went through did to its file, for the closing summary.
        self._changed_files: dict[str, str] = {}
        #: Per file: its lines, whether this run created it, and what it touched by name.
        self._file_tallies: dict[str, dict[str, Any]] = {}
        self._size_tags: list[str] = []
        self._artifacts_before: dict[Path, int] = {}
        #: State writes still in flight (`set_state` persists in the background).
        self._writes: set[asyncio.Task[None]] = set()
        #: The newest state write: each one waits for the one before it.
        self._last_state_write: asyncio.Task[None] | None = None

    async def settled(self) -> None:
        """Wait until every state change so far is in the database.

        The queue delivers notes typed during a run once it ends, and reads the
        task's state from the database to see that it has; without this wait
        it read the row before the final write landed, saw it still running,
        and left the notes undelivered for good.
        """
        while self._writes:
            await asyncio.gather(*list(self._writes), return_exceptions=True)

    # ---------------------------------------------------------------- events

    def emit(self, type_: str, **data: Any) -> None:
        self.bus.publish(
            # Tagged with the project so a scoped subscriber's stream can be
            # filtered without a database round trip per event.
            Event(type=type_, data=data, task_id=self.task.id, project=self.task.project)  # type: ignore[arg-type]
        )

    def set_state(self, state: TaskState, **extra: Any) -> None:
        self.task.state = state
        if state is TaskState.RUNNING and self.task.model:
            # Settled when a worker claims it (store.claim), so it can differ
            # from the model the task was created with: open pages update it.
            extra.setdefault("model", self.task.model)
        self.emit("task_state", state=state.value, activity=self.task.activity, **extra)
        # Persisted in the background: a state change must not block the agent
        # loop, but it must survive the process. The writes are chained, each
        # waiting for the one before it: run side by side they could land out of
        # order, leaving the row "running" while the events said
        # awaiting_input. The activity is taken now, with the state it goes with.
        write = asyncio.create_task(
            self._persist_state(state, extra, self.task.activity, self._last_state_write)
        )
        self._last_state_write = write
        self._writes.add(write)
        write.add_done_callback(self._writes.discard)

    async def _correct_state(self) -> None:
        """Tell the UI what the database actually holds.

        `set_state` emits before it writes, because a state change must not
        block the agent loop. When the write is then refused -- archiving is the
        case that exists -- the screen is left showing something that was never
        stored, and only a reload fixes it. So the row is read back and the real
        state re-emitted.
        """
        try:
            actual = await self.store.get(self.task.id)
            if actual is None or actual.state is self.task.state:
                return
            self.task.state = actual.state
            self.task.activity = None
            self.emit("task_state", state=actual.state.value, activity=None)
        except Exception:
            log.exception("could not re-read the state of %s", self.task.id)

    async def _persist_state(
        self,
        state: TaskState,
        extra: dict[str, Any],
        activity: str | None = None,
        after: asyncio.Task[None] | None = None,
    ) -> None:
        if after is not None:
            # Only its finishing matters; it logs its own failures.
            await asyncio.wait([after])
        fields: dict[str, Any] = {"activity": activity}
        if state is TaskState.RUNNING and self.task.started_at:
            fields["started_at"] = self.task.started_at
        if state.terminal:
            fields["finished_at"] = self.task.finished_at or time.time()
            fields["error"] = self.task.error
            fields["cost_usd"] = self.task.cost_usd
            fields["turns"] = self.task.turns
        try:
            applied = await self.store.set_state(self.task.id, state, **fields)
            if not applied:
                # The row would not take this state -- it has been archived out
                # from under the run. The UI was already told otherwise, so put
                # it right rather than leaving a stale screen until a reload.
                await self._correct_state()
        except Exception:  # a reporting failure must not kill the run
            log.exception("could not persist state %s for %s", state.value, self.task.id)

    # ------------------------------------------------------- operator prompts

    async def _park(self, key: str, state_note: str, *, approval: bool = False) -> Any:
        """Suspend the agent until the operator answers `key`."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self.task.pending[key] = future
        if approval:
            self.task.pending_approvals.add(key)
        previous_activity = self.task.activity
        self.task.activity = state_note
        self.set_state(TaskState.AWAITING_INPUT)
        try:
            return await future
        finally:
            self.task.pending.pop(key, None)
            self.task.pending_approvals.discard(key)
            self.task.activity = previous_activity
            if self.task.state is TaskState.AWAITING_INPUT:
                self.set_state(TaskState.RUNNING)

    def _answer_pending(self, key: str, value: Any) -> bool:
        """Answer a parked question from elsewhere than the API (Linear)."""
        future = self.task.pending.get(key)
        if future is None or future.done():
            return False
        future.set_result(value)
        return True

    async def _auto_answer(self, kind: str, options: list[str]) -> str | None:
        """The answer dex gives on the operator's behalf, or None to ask them.

        Only the shared-utility question. The first option is the affirmative
        one — the project guides fix that order — and is given while the setting
        is on. A utility question with no options offers nothing to promote: a
        model asked to skip the step sometimes calls the tool anyway, with
        "skip" or "noop" (2026-11-27, local Qwen on the Romans stories, parked
        twice for nobody), so that is answered here, whatever the setting.
        """
        if kind.strip().lower() != "utility":
            return None
        if not options:
            return NOTHING_TO_PROPOSE
        # Read now rather than at task start, so turning sharing off stops the
        # next question in a run already going.
        if not await self.settings.utility_proposals():
            return None
        return options[0]

    async def _reused_answer(self, question: str, options: list[str]) -> str | None:
        """The answer this same question already got, if one applies now.

        Per project and within the last half day; the store holds the details.
        """
        try:
            return await self.settings.prior_answer(
                question, options, project=self.task.project
            )
        except Exception:
            # A reading from the reuse cache must never cost the run: the
            # question stays askable on any failure.
            log.exception("could not read the recorded answers")
            return None

    async def _remember_answer(
        self, question: str, options: list[str], answer: str
    ) -> None:
        """Keep an operator's answer for the next task that asks the same."""
        try:
            await self.settings.remember_answer(
                question, options, answer, project=self.task.project
            )
        except Exception:
            log.exception("could not record the answer for reuse")

    def _ask_user_server(self) -> Any:
        import uuid

        @tool(
            "ask_user",
            "Ask the operator one clarifying question about the problem statement. "
            "Use it only when the answer changes the algorithm, and offer concrete options. "
            "Pass kind='utility' for the end-of-task question about promoting a helper "
            "into the project's utils/, which dex may answer for the operator.",
            {"question": str, "options": list, "kind": str},
        )
        async def ask_user(args: dict[str, Any]) -> dict[str, Any]:
            question_id = uuid.uuid4().hex[:12]
            question = str(args.get("question", ""))
            options = [str(o) for o in (args.get("options") or [])]
            self.emit(
                "question",
                id=question_id,
                question=question,
                options=options,
            )
            # A utility question has one answer while sharing is on, and the
            # operator said so by leaving the setting on. Still asked, so the
            # decision is recorded where they can see it, but answered here
            # rather than parking the task on a doorbell nobody needs to hear.
            auto = await self._auto_answer(str(args.get("kind", "")), options)
            # The same question, answered in this project in the last half
            # day: answered from what was said then, so a batch whose briefs
            # all hit the same snag does not park thirty-one times for one
            # decision the operator has already made.
            if auto is None:
                reused = await self._reused_answer(question, options)
                if reused is not None:
                    self.emit(
                        "question_answered",
                        id=question_id, answer=reused, auto=True, reuse=True,
                    )
                    return {"content": [{"type": "text", "text": reused}]}
            if auto is not None:
                self.emit("question_answered", id=question_id, answer=auto, auto=True)
                return {"content": [{"type": "text", "text": auto}]}
            # An idea mirrored to Linear asks there too: the operator can reply
            # on the issue, read every QUESTION_POLL_S (linear.relay_question).
            posted: dict[str, Any] = {}
            relay = None
            if self.task.is_power:
                from .linear import relay_question  # noqa: PLC0415

                relay = asyncio.create_task(relay_question(
                    self.store, self.task, question, options,
                    lambda value: self._answer_pending(question_id, value), posted),
                    name=f"dex-linear-question-{self.task.slug}")
            try:
                answer = await self._park(question_id, "waiting on a clarifying question")
            finally:
                if relay is not None:
                    relay.cancel()
            if relay is not None and not posted.get("answered_by_linear"):
                from .linear import answered_in_dex  # noqa: PLC0415

                asyncio.create_task(answered_in_dex(posted, str(answer)))
            self.emit("question_answered", id=question_id, answer=answer)
            asyncio.create_task(
                self._remember_answer(question, options, str(answer))
            )
            return {"content": [{"type": "text", "text": str(answer)}]}

        @tool(
            "utility_proposals_enabled",
            "Check whether this dex has shared-utility proposals turned on. Call it at "
            "the end of a task, before asking the operator about promoting a helper "
            "into the project's utils/. Returns 'enabled' or 'disabled'.",
            {},
        )
        async def utility_proposals_enabled(_args: dict[str, Any]) -> dict[str, Any]:
            # Read now, not at task start: turning the loop off silences runs
            # already in flight, which is the whole point of a global switch.
            on = await self.settings.utility_proposals()
            return {"content": [{"type": "text", "text": "enabled" if on else "disabled"}]}

        @tool(
            "link_local_source",
            "Give this project read access to a directory elsewhere on this "
            "machine, by linking it into the project's data directory. Use it "
            "only when the operator has named a path and asked for access to "
            "it. Pass the absolute path. Returns the link's name and what it "
            "found there, or why the path was refused. The link is read-only "
            "and every task in this project can read it from then on.",
            {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path to the directory, as the operator gave it.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Optional name for the link. Defaults to the directory's own.",
                    },
                },
                "required": ["path"],
            },
        )
        async def link_local_source(args: dict[str, Any]) -> dict[str, Any]:
            datasets = self.config.project_datasets(self.task.project)
            try:
                made = local_sources.link(
                    datasets, str(args.get("path", "")), self.config.workspace,
                    str(args.get("name", "")),
                )
            except local_sources.Blocked as exc:
                # Returned rather than raised: the design turn has to tell the
                # operator why their path was refused, and an exception would
                # end the turn with nothing said.
                return {"content": [{"type": "text", "text": f"Refused. {exc}"}]}
            self.emit("text", text=f"Linked a local source — {made.describe()}")
            return {"content": [{"type": "text", "text": (
                f"Linked. {made.describe()}\n"
                f"Tasks in this project read it at `{made.path}`. "
                "It is read-only."
            )}]}

        return create_sdk_mcp_server(
            name="dex", version="0.1.0",
            tools=[ask_user, utility_proposals_enabled]
            # Work in other threads: look it up, start or continue it, wait for
            # it (design/18_task_dependencies.md). Not for surveys.
            + (self._task_tools() if not self.task.is_survey and self.graph is not None else [])
            # Only a design turn may widen what a project can read. A
            # generation task uses what is already linked; granting access is
            # the operator's decision, and the designer is where they make it.
            + ([link_local_source] if self.task.is_design else []),
        )

    async def _unfinished_dependencies(self) -> list[str]:
        """The tasks this one depends on that are not done, plus any it asked to wait on."""
        if self.graph is None:
            return list(self._park_on or [])
        try:
            ids = list(dict.fromkeys([*(self._park_on or []), *await self.graph.store.of(self.task.id)]))
            return [s["id"] for s, i in zip(await self.graph.statuses(ids), ids) if not s.get("done", True)
                    and s.get("id")] if ids else []
        except Exception:
            log.exception("could not read the dependencies of %s", self.task.id)
            return list(self._park_on or [])

    def _task_tools(self) -> list[Any]:
        """Tools for work that belongs to other tasks and threads of this project."""
        import json as _json

        from .deps import Refused

        graph = self.graph
        project = self.task.project or self.config.default_project
        # A conversation (a game chat, a design turn) blocks too, but its last
        # message is what the person reads: it says what it is waiting for.
        conversation = self.task.is_chat or self.task.is_design

        def reply(payload: Any) -> dict[str, Any]:
            text = payload if isinstance(payload, str) else _json.dumps(payload, indent=2, default=str)
            return {"content": [{"type": "text", "text": text}]}

        def ids_of(raw: Any) -> list[str]:
            items = raw if isinstance(raw, list) else [raw] if raw else []
            return [str(i).strip() for i in items if str(i).strip()]

        async def resolve_all(refs: list[str]) -> list[str]:
            return [(await graph.resolve_task(project, r)).id for r in refs]

        @tool(
            "project_threads",
            "List this project's threads (id, title, how many tasks). Asset work has dedicated "
            "threads (one per kind of asset): start a task in the one it belongs to.",
            {},
        )
        async def project_threads(_args: dict[str, Any]) -> dict[str, Any]:
            return reply(await graph.project_threads(project))

        @tool(
            "find_tasks",
            "Look up existing tasks in this project before starting one: by words in their title, "
            "slug, package name or brief, optionally in one thread. Returns one entry per package "
            "(its latest attempt): state, whether it is done, its package directory and summary. "
            "If the work exists and only needs changes, use continue_task rather than start_task.",
            {"type": "object", "properties": {
                "query": {"type": "string", "description": "Words to match, e.g. 'loss bowl' or 'player builder'."},
                "thread": {"type": "string", "description": "Optional thread title or id to search in."},
                "limit": {"type": "integer", "description": "At most this many (default 10)."},
            }},
        )
        async def find_tasks(args: dict[str, Any]) -> dict[str, Any]:
            try:
                return reply(await graph.find(project, str(args.get("query") or ""),
                                              args.get("thread") or None, int(args.get("limit") or 10)))
            except Refused as exc:
                return reply(f"Refused. {exc}")

        @tool(
            "start_task",
            "Start a new task for work this task needs but should not do itself (an asset, say). It "
            "runs in the thread of the skill that makes it, so that thread stays the one place for "
            "that kind of work. Use it sparingly: only when what exists "
            "cannot do, after find_tasks found nothing to continue. The brief must stand on its own: "
            "what to make, which skill, the package name, the project's conventions (tags), and what "
            "done means. Every task started spends the operator's usage. This task then depends on it: "
            "when this turn ends it is blocked until that task is done, then resumed to review the "
            "result and finish (wait_for_tasks parks it sooner).",
            {"type": "object", "properties": {
                "skill": {"type": "string", "description": "The skill that makes this. dex puts the task in "
                          "that skill's thread, and makes the thread if there is none. Use this, not `thread`."},
                "thread": {"type": "string", "description": "An existing thread's title or id (see "
                           "project_threads), to pick among those of a skill, or for work no skill owns."},
                "title": {"type": "string", "description": "A short title for the task."},
                "brief": {"type": "string", "description": "The full brief, as the task will read it."},
                "slug": {"type": "string", "description": "The package directory name, prefixed by its type "
                         "(dataviz-, background-, story-, …): dex checks the thread is the one that type is made in."},
            }, "required": ["title", "brief", "slug"]},
        )
        async def start_task(args: dict[str, Any]) -> dict[str, Any]:
            if not str(args.get("slug") or "").strip():
                return reply("Refused. Give the package a slug with its type prefix (e.g. `dataviz-ravine-bowl`).")
            try:
                child = await graph.spawn(
                    self.task, thread=str(args.get("thread") or ""), skill=str(args.get("skill") or ""),
                    title=str(args.get("title") or ""), brief=str(args.get("brief") or ""),
                    slug=args.get("slug") or None,
                )
            except Refused as exc:
                return reply(f"Refused. {exc}")
            self.emit("text", text=f"Started the task “{child.title}” ({child.slug}); this task now depends on it.")
            return reply({"started": graph.describe(await graph.store.status(child.id))})

        @tool(
            "add_todos",
            "Add todos, in the order they should run. Each one is a power task run later, alone, "
            "by an agent that sees only its SPEC.md.",
            {"type": "object", "properties": {"todos": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "A short title, as a to-do."},
                    "spec": {"type": "string", "description": "SPEC.md: the proposed change at a high "
                             "level, in Markdown. It may hold tables and Mermaid diagrams."},
                    "tldr": {"type": "string", "description": "Ideation: TL;DR, two or three plain "
                             "sentences: what is wrong or missing, and what the change does. It opens SPEC.md."},
                    "code_lines": {"type": "integer", "description": "Ideation: upper bound on lines of "
                                   "code changed, 0 if none."},
                    "asset_lines": {"type": "integer", "description": "Ideation: upper bound on lines of "
                                    "assets changed (stories, catalogs, briefs and other documents, "
                                    "not code), 0 if none."},
                    "severity": {"type": "string", "enum": ["incremental", "low", "medium", "high"],
                                 "description": "Ideation: how far it reaches, measured by sampling; "
                                 "incremental for a feature improvement."},
                    "sampled": {"type": "string", "description": "Ideation: what was sampled and how "
                                "many it hit, such as `4 of 12 random stories`. Not needed for incremental."},
                    "replaces": {"type": "array", "items": {"type": "string"},
                                 "description": "Ideation: ids of pending todos this one takes the "
                                 "place of. They are rejected, which the operator can undo."},
                },
                "required": ["title", "spec"],
            }}}, "required": ["todos"]},
        )
        async def add_todos(args: dict[str, Any]) -> dict[str, Any]:
            try:
                made = await graph.m.todos.add(self.task, list(args.get("todos") or []))
            except Refused as exc:
                return reply(f"Refused. {exc}")
            self._added_todos += len(made)
            return reply({"added": [t.title for t in made]})

        @tool(
            "log_idea",
            "Add one line to the top of this project's IDEAS.md. dex timestamps it. Start with what "
            "it is, such as `tested:`, `looked at:` or `dropped:`. Proposals are logged for you.",
            {"type": "object", "properties": {
                "text": {"type": "string", "description": "One line, under 200 characters."},
            }, "required": ["text"]},
        )
        async def log_idea(args: dict[str, Any]) -> dict[str, Any]:
            return reply({"logged": graph.m.todos.log(
                self.task.project or self.config.default_project, str(args.get("text") or ""))})

        @tool(
            "add_lineage",
            "Record that the idea this task carries was already explored by an earlier task, or "
            "that this task's idea extends one. The link shows in the task graph and in the "
            "subtasks view as a dotted line — it is not a dependency and nobody waits on it. Add "
            "it whenever you find the high-level improvement you work on was explored before, "
            "with one line naming the shared idea. The earlier task is the attribution: its kind "
            "(ideation, todo, or a regular task) says who contributed the idea.",
            {"type": "object", "properties": {
                "task": {"type": "string", "description": "The earlier task: its id, or its slug."},
                "note": {"type": "string", "description": "One line: the idea the two tasks share."},
            }, "required": ["task", "note"]},
        )
        async def add_lineage(args: dict[str, Any]) -> dict[str, Any]:
            target = str(args.get("task") or "").strip()
            note = " ".join(str(args.get("note") or "").split())[:200]
            if not target or not note:
                return reply("Refused. Name the earlier task (id or slug) and one line for the shared idea.")
            if target == self.task.id:
                return reply("Refused. A task does not link to itself.")
            project = self.task.project or self.config.default_project
            rows = await graph.store.db.pool.fetch(
                """SELECT id, scope FROM tasks
                    WHERE id = $1 OR (slug = $2 AND project = $3) LIMIT 2""",
                target, target, project)
            if not rows:
                return reply(f"Refused. No task named {target!r} here — its id, or a slug of this project.")
            if len(rows) > 1:
                return reply(f"Refused. {target!r} names more than one task; give the id.")
            src = rows[0]
            origin = {"ideation": "ideation", "todos": "todo"}.get(str(src["scope"] or ""), "task")
            await graph.store.db.pool.execute(
                """INSERT INTO lineage (project, src_task, dst_task, kind, note, origin_kind, declared_by)
                   VALUES ($1, $2, $3, 'explored', $4, $5, $6)
                   ON CONFLICT (src_task, dst_task, kind) DO UPDATE SET note = EXCLUDED.note""",
                project, src["id"], self.task.id, note, origin, self.task.id)
            self.emit("text", text=f"Lineage noted: {src['id']} ({origin}) explored this before — {note}")
            return reply({"linked": src["id"], "origin": origin, "note": note})

        @tool(
            "query_database",
            "Run one read-only SQL query on dex's Postgres database, to find outliers and interesting "
            "groups in this project's `tasks` (`slug`, `title`, `state`, `scope`, `project`, `cost_usd`, "
            "`turns`, `error`, `created_at`, `finished_at`), `events` (`task_id`, `type`, `data`, `ts`) "
            "and `task_usage`. Filter by project.",
            {"type": "object", "properties": {
                "sql": {"type": "string", "description": "A single SELECT."},
            }, "required": ["sql"]},
        )
        async def query_database(args: dict[str, Any]) -> dict[str, Any]:
            pool = ReadOnlyPool(readonly_dsn(self.config.database_url))
            try:
                return reply(await pool.run(check(str(args.get("sql") or "")), [], 200))
            except Exception as exc:  # noqa: BLE001
                # A Postgres error has a `detail` too, usually None: the message
                # is what tells the agent which column it got wrong.
                return reply(f"Refused. {getattr(exc, 'detail', None) or exc}")
            finally:
                await pool.close()

        @tool(
            "start_discovery",
            "Start this project's ideation task when the person asks for a discovery or ideation "
            "task: it runs in the project's Power thread whenever dex is idle, looks for "
            "improvements and proposes todos for them to approve. A project has one, and dex "
            "refuses a second while one exists, even paused. Set force only if they ask to run "
            "the next step now: that stops the existing one and starts a new one at once.",
            {"type": "object", "properties": {
                "force": {"type": "boolean", "description": "Replace the existing one and run now (default false)."},
            }},
        )
        async def start_discovery(args: dict[str, Any]) -> dict[str, Any]:
            try:
                made = await graph.m.todos.discovery(
                    self.task.project or self.config.default_project, force=bool(args.get("force")),
                )
            except Refused as exc:
                return reply(f"Refused. {exc}")
            return reply({"started": made.slug, "state": made.state.value})

        @tool(
            "start_power_task",
            "Start a power task: a code change this task cannot make itself, to dex (its server, UI "
            "or skills) or to any directory outside this project (a game's or engine's code, tools, "
            "tests). It runs in the project's Power thread and may change code anywhere, and it makes "
            "no content: no packages, stories, models or sounds. Use it only when the work needs "
            "such a change, and say exactly what must change, where if you know, why, and how to "
            "tell it works. Every task spends the operator's usage. This task then depends on it, "
            "as with start_task. An ideation run gets a power todo instead: it waits for the "
            "operator's approval — carry on, and never wait for it.",
            {"type": "object", "properties": {
                "title": {"type": "string", "description": "A short title for the change."},
                "brief": {"type": "string", "description": "The full brief, as the task will read it."},
            }, "required": ["title", "brief"]},
        )
        async def start_power_task(args: dict[str, Any]) -> dict[str, Any]:
            try:
                child = await graph.spawn_power(self.task, title=str(args.get("title") or ""),
                                                brief=str(args.get("brief") or ""))
            except Refused as exc:
                return reply(f"Refused. {exc}")
            if child.state == TaskState.TODO:
                self.emit("text", text=f"Proposed the power task “{child.title}” ({child.slug}); it waits "
                                       "for the operator's approval. Carry on — do not wait for it.")
                return reply({"proposed": child.title,
                              "note": "A power todo: it waits for approval. Carry on; do not wait for it."})
            self.emit("text", text=f"Started the power task “{child.title}” ({child.slug}); this task now depends on it.")
            return reply({"started": graph.describe(await graph.store.status(child.id))})

        @tool(
            "continue_task",
            "Ask an existing task of this project for a change: a follow-up message to its latest "
            "attempt, which reruns it in the same package with the message added (once it finishes, "
            "if it is running). Name it by id, slug or package. This task then depends on it.",
            {"type": "object", "properties": {
                "task": {"type": "string", "description": "The task's id, slug or package name."},
                "message": {"type": "string", "description": "What to change, and why."},
            }, "required": ["task", "message"]},
        )
        async def continue_task(args: dict[str, Any]) -> dict[str, Any]:
            try:
                out = await graph.follow_up(self.task, str(args.get("task") or ""), str(args.get("message") or ""))
            except Refused as exc:
                return reply(f"Refused. {exc}")
            t = out["task"]
            self.emit("text", text=f"Asked “{t.title}” ({t.slug}) for a change; this task now depends on it.")
            return reply({"continued": graph.describe(await graph.store.status(t.id)),
                          "note": "queued until its current run ends" if out["running"] else "a new attempt is starting"})

        @tool(
            "task_status",
            "Where tasks stand now (by id, slug or package; default: every task this one depends on). "
            "Returns state, done, package directory, summary or error. Does not wait.",
            {"type": "object", "properties": {"tasks": {"type": "array", "items": {"type": "string"}}}},
        )
        async def task_status(args: dict[str, Any]) -> dict[str, Any]:
            try:
                ids = await resolve_all(ids_of(args.get("tasks"))) or await graph.store.of(self.task.id)
            except Refused as exc:
                return reply(f"Refused. {exc}")
            return reply(await graph.statuses(ids))

        @tool(
            "wait_for_tasks",
            "Block this task until tasks are done (by id, slug or package; default: every task this one "
            "depends on). If they are all done already you get their statuses back. Otherwise this task is "
            "parked as blocked: END YOUR TURN right after this call, with no further work. It never waits "
            "in the turn: a waiting run would hold the slot the tasks it waits on need to run. A blocked "
            "task holds no slot and no time limit; dex runs what it waits on ahead of other queued work, "
            "then resumes this same session, ahead of other queued work too, and tells you how each went. "
            "A task that started or continued work is blocked at the end of its turn anyway, until that "
            "work is done: it then resumes to review the results and finish.",
            {"type": "object", "properties": {
                "tasks": {"type": "array", "items": {"type": "string"}},
            }},
        )
        async def wait_for_tasks(args: dict[str, Any]) -> dict[str, Any]:
            try:
                ids = await resolve_all(ids_of(args.get("tasks"))) or await graph.store.of(self.task.id)
            except Refused as exc:
                return reply(f"Refused. {exc}")
            if not ids:
                return reply("This task depends on no tasks: nothing to wait for.")
            # Waiting on a task is depending on it: never on one that waits for this one.
            above = await graph.store.packages([self.task.id, *await graph.store.waiters(self.task.id)])
            for st in await graph.statuses(ids):
                if st.get("package") in above:
                    return reply(f"Refused. {st.get('title')} waits for this task (directly or through "
                                 "others): waiting for it would never end.")
            for i in ids:
                await graph.store.add(self.task.id, i, "waited")
            # Never waits in the turn: the run would keep its slot while what it
            # waits on sits in the queue for one (a story once held its slot five
            # minutes waiting on a queued captions task, with every slot taken).
            statuses = await graph.statuses(ids)
            if all(s.get("done", True) for s in statuses):
                return reply({"done": True, "tasks": statuses})
            self._park_on = ids
            self.emit("text", text=f"Waiting on {len(ids)} task(s); this task will be blocked until they are done.")
            return reply({"done": False, "tasks": statuses, "parked": True, "note": (
                ("Parked. Tell the person in one or two sentences what you are waiting for, then end "
                 "your turn. " if conversation else "Parked. End your turn now, without further work. ")
                + "dex resumes this session when they are done, with their results.")})

        if self.task.is_todos:
            return [add_todos]
        if self.task.is_ideation:
            return [add_todos, log_idea, query_database, add_lineage,
                    start_task, wait_for_tasks, start_power_task]
        if self.task.is_power and not self.task.todo:
            # It looks things up; it starts nothing, or it could have content made.
            return [project_threads, find_tasks, task_status]
        return [project_threads, find_tasks, start_task, start_power_task, continue_task, task_status, wait_for_tasks,
                add_lineage, *([start_discovery] if conversation else [])]

    async def _escalate(
        self, approval_id: str, tool_name: str, input_data: dict[str, Any], title: str | None
    ) -> str:
        # Someone is waiting on a split, and it only looks around.
        if self.task.is_todos:
            return "deny"
        # Read the toggle now rather than at task start, so turning it on takes
        # effect on runs already in flight. Ideation always runs with nobody
        # there to ask; what it must never do is refused before this.
        if self.task.is_ideation or await self.settings.auto_approve():
            self.emit(
                "approval",
                id=approval_id,
                tool=tool_name,
                title=title or tool_name,
                input=_trim_input(input_data),
                auto=True,
            )
            self.emit("approval_resolved", id=approval_id, decision="allow", auto=True)
            return "allow"

        self.emit(
            "approval",
            id=approval_id,
            tool=tool_name,
            title=title or tool_name,
            input=_trim_input(input_data),
        )
        decision = await self._park(
            approval_id, f"waiting on approval for {tool_name}", approval=True
        )
        self.emit("approval_resolved", id=approval_id, decision=decision)
        return decision

    def _hooks(self) -> dict[str, list[HookMatcher]]:
        """Claude's hooks for a task: notes after a call, and the end of a parked turn.

        - **A follow-up note** (a parent's, or one typed in the activity) is
          added to what the model reads after the call that just ran, as
          `additionalContext`: the call is not lost and nothing reads as a
          failure, as it did when the note replaced the next call.
        - **A parked task** (wait_for_tasks) that goes on calling tools has the
          call denied and its turn ended (`continue_: False`), so it gives up its
          slot; `_converse` then ends the run as blocked.

        The permission policy stays in `can_use_tool`: an approval waits for the
        operator for as long as they take, and a hook times out.
        """

        async def end_parked_turn(_input: Any, _tool_use_id: Any, _context: Any) -> dict[str, Any]:
            if not self._park_on:
                return {}
            if not self._park_cut:
                self._park_cut = True
                self.emit("text", text="Parked, but the agent went on working: ending its turn so what "
                                       "it waits on can run.")
            reason = ("This task is parked: it waits on other tasks (wait_for_tasks). dex resumes this "
                      "session when they are done, with their results.")
            return {"continue_": False, "stopReason": reason, "hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}

        async def deliver_notes(_input: Any, _tool_use_id: Any, _context: Any) -> dict[str, Any]:
            if self._park_on:
                return {}  # held for when it is resumed
            held = await self.take_notes()
            if not held:
                return {}
            return {"hookSpecificOutput": {
                "hookEventName": "PostToolUse", "additionalContext": note_between_steps(held, call=False)}}

        return {"PreToolUse": [HookMatcher(hooks=[end_parked_turn])],
                "PostToolUse": [HookMatcher(hooks=[deliver_notes])]}

    def _on_claude(self, model: str | None) -> bool:
        """Whether `_client` runs this task on Claude's CLI."""
        other = antigravity.is_agy(model) or opencode.is_oc(model) or codex.is_codex(model)
        return not other or self.task.is_survey

    def _with_diffs(self, decide: Any) -> Any:
        """Emit a `diff` event for any tool that is about to change a file.

        The permission callback runs before the tool does, which is the only
        moment both the old contents and the intended new contents are
        available — afterwards the original is gone.
        """

        async def wrapped(tool_name: str, input_data: dict[str, Any], context: Any) -> Any:
            if self._park_on and not self._native_hooks:
                # Parked by wait_for_tasks: the turn is over. Some models carry
                # on (polling, or doing the waited-on work themselves); refused,
                # and the turn is ended for them (`_converse`).
                from claude_agent_sdk import PermissionResultDeny  # noqa: PLC0415

                return PermissionResultDeny(message=(
                    "This task is parked: it waits on other tasks (wait_for_tasks). End your turn now, "
                    "with no further work; dex resumes this session when they are done, with their results."))
            if not self._native_hooks and (held := await self.take_notes()):
                # A note queued while it works (a parent's follow-up): handed
                # over at this step, in place of the call, not after the run.
                # (On Claude a PostToolUse hook adds it after the call instead.)
                from claude_agent_sdk import PermissionResultDeny  # noqa: PLC0415

                return PermissionResultDeny(message=note_between_steps(held, call=True))
            try:
                change = preview_change(tool_name, input_data, self.config.workspace)
            except Exception:
                # A diff is a courtesy; failing to build one must not block the
                # edit it was describing.
                log.exception("could not build a diff for %s", tool_name)
                change = None
            if change is not None:
                self._pending_changes[context.tool_use_id or change.path] = change
                self.emit(
                    "diff",
                    id=context.tool_use_id or change.path,
                    tool=tool_name,
                    **change.to_json(),
                )
            return await decide(tool_name, input_data, context)

        return wrapped

    # ------------------------------------------------------------------- run

    async def _verdict(self) -> None:
        """How a run that ended without an exception closes: the outcome its
        work earned. A timeout that catches the pre-finish review's turn closes
        the run with this too — that turn is the optional one, given after the
        work was done and its result recorded, so the run closes on the work
        before it rather than failing for the safety net's sake."""
        # Failed or paused mid-run (a limit the CLI refused to spend
        # against): the run said so already and its state is what shows.
        # Neither ends the task, so neither gets a finished time.
        if self.task.state not in (TaskState.FAILED, TaskState.PAUSED):
            self.task.finished_at = time.time()
            self.task.activity = None
        if self.task.state in (TaskState.FAILED, TaskState.PAUSED):
            pass
        # Work it started or continued is not done yet (or it asked to wait):
        # blocked, holding nothing, until dex wakes it to review and finish
        # (deps.py). Not judged yet -- its own work is not done either. The
        # same for a chat: it is not done before what it asked for is.
        elif waiting := await self._unfinished_dependencies():
            self.task.state = TaskState.BLOCKED
            self.task.activity = f"waiting on {len(waiting)} task{'s' if len(waiting) != 1 else ''}"
            # The state writes still in flight (`set_state` writes in the
            # background) land first, or one of them can put the row back
            # to running after the park wrote blocked.
            await self.settled()
            await self.graph.park(self.task, waiting)
            # Whether this half of the work wrote anything, recorded on
            # the event so the record shows what each half did.
            self.emit("task_state", state=TaskState.BLOCKED.value, activity=self.task.activity,
                      waitingOn=list(waiting),
                      wrote=bool(self.task.builds_package
                                 and self._wrote_anything(self._artifacts_before)))
        # A clean exit is not always a result: a split that added no todos
        # never happened, however calmly the run said so.
        elif self.task.is_todos and not self._added_todos:
            self._fail("The request was not split: no todos were added.")
        else:
            # Writing nothing is not failing: a task may be asked only a
            # question, and answering it is a result in itself.
            self.set_state(TaskState.SUCCEEDED)
        # After the verdict, so a run that failed its own checks does not
        # publish a helper it wrote on the way. Only a task that finished
        # clean gets its promotion materialised for everybody.
        if self.task.state is TaskState.SUCCEEDED:
            if self.task.is_design:
                self._adopt_drafts()
            else:
                self._resync_skills()

    async def run(self) -> None:
        self.task.started_at = time.time()
        self.task_dir.mkdir(parents=True, exist_ok=True)
        self.task.activity = "starting"
        self.set_state(TaskState.RUNNING)

        # Before the policy and the prompt, which both name the copies.
        self._prepare_skill_work()
        # What drafts are already on disk, before this turn writes anything:
        # a design turn publishes only the drafts it drafted itself (see
        # `_adopt_drafts`), and a half-written draft from another conversation
        # must not ride along on a clean turn.
        self._drafts_before = (
            skills.draft_fingerprints(self.config.workspace) if self.task.is_design else {}
        )
        policy = PermissionPolicy(
            workspace=self.config.workspace,
            task_dir=self.task_dir,
            # Its neighbours are readable and not writable. A project-wide task
            # has the project as its own directory, so this names the same path
            # twice and nothing beside it counts as somebody else's.
            project_dir=self.task.project_dir(
                self.config.assets_dir, self.config.default_project
            ),
            # A design turn also authors widgets, which are shared across
            # projects and therefore live at the top level rather than inside
            # the project it is editing.
            extra_writable=(
                # A project's source data. Every task may read and write here:
                # a corpus to index, a PDF to translate, a scratch database
                # built beside it — none of that belongs in the package the
                # task produces, and a task that had to ask before touching it
                # would stop on its first real step.
                (self.config.project_datasets(self.task.project),)
                # The `utils/` of every skill this project has enabled. A
                # promoted helper belongs in the skill: the project's own
                # `utils/` is materialised from these, so a module written
                # there is gone at the next enable and the skill it should
                # have joined never learns it exists.
                # A design turn authors skills: it forks one to a draft,
                # edits the draft, and dex publishes it. That means creating
                # directories under `skills/`, so the root is writable for
                # this scope only — a generation task may write into the
                # `utils/` of a skill it was given, and nothing more.
                + ((skills.skills_dir(self.config.workspace),)
                   if self.task.is_design else ())
                # A generation task promotes into its own working copy of each
                # skill (see `_prepare_skill_work`), never the shared version.
                + (skills.enabled_utils_dirs(
                    self.config.workspace,
                    self.task.project_dir(
                        self.config.assets_dir, self.config.default_project
                    ),
                ) if self.task.is_design or self._skill_work is None
                   else tuple(work / "utils" for _, work in self._skill_work.values()))
                # A design turn also authors widgets, which are shared across
                # projects and therefore live at the top level rather than
                # inside the project it is editing.
                + ((widgets.widgets_dir(self.config.workspace),) if self.task.is_design else ())
                # A chat from inside a game works on that game: its assets
                # folder and its code (dex's game-chat settings name the root).
                + self._chat_game_roots()
            ),
            # Linked directories are readable — that is why they were linked
            # — and never writable. The link lives inside the data directory,
            # which *is* writable, so the policy needs the targets to tell the
            # two apart.
            read_only=local_sources.targets(
                self.config.project_datasets(self.task.project)
            ),
            escalate=self._escalate,
            # A chat asks the asset's own task for every asset change, and the
            # game's pull installs it (design/18): it builds no packages itself.
            delegate_assets=self.task.is_chat,
            asset_dirs=tuple(root / "public" / "assets" for root in self._chat_game_roots()),
            power=self.task.is_power,
            scout=self.task.is_todos or self.task.is_ideation,
            unattended=self.task.is_ideation,
            ideas_dir=None if self.task.is_power or self.task.is_ideation else self.config.ideas_dir,
            assets_dir=self.config.assets_dir,
        )
        decide = self._with_diffs(policy.build())
        effort = await self.settings.effort() or self.config.effort
        resume_session = self.task.resumed_from
        if resume_session:
            self.emit("text", text=f"Resuming the previous agent session ({resume_session[:8]}…).")

        # What the run's writes are attributed to. The skills' utilities read
        # it from the environment (the ontology skill's `kg.py` signs every
        # graph row with it), so a row names who added it: `dex` for the runs
        # dex's own machinery set in motion, the person's username or email
        # otherwise. Unset when nobody is recorded — the tool keeps its own
        # fallback then.
        env: dict[str, str] = {}
        if not self.task.e2e:
            # Read by the skills' test helpers (game-story's `story.e2e`).
            env["DEX_SKIP_E2E"] = "1"
        if (who := self.task.attribution):
            env["DEX_CREATED_BY"] = who

        options = ClaudeAgentOptions(
            # The task's own directory, so a relative path lands in the package
            # rather than in the repository. The agent used to start at the repo
            # root — the render helper was thought to need it, but it is invoked
            # as `-m dex.tools.render_manim` and resolves from the venv wherever
            # it runs. Meanwhile anything the agent ran directly wrote where it
            # stood: a stray `manim` left a 15 MB `media/` beside dex's own
            # source. Created just above, so it exists to start in.
            cwd=str(self.task_dir),
            model=self.task.model or self.config.model,
            # A split looks around and calls add_todos; ideation also keeps its log.
            tools=(["Read", "Grep", "Glob", "Bash"] if self.task.is_todos
                   else ["Read", "Grep", "Glob", "Bash", "Write", "Edit"] if self.task.is_ideation else None),
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": (
                    SURVEY_SYSTEM if self.task.is_survey
                    else DESIGN_SYSTEM if self.task.is_design
                    else power_system(self.config.workspace) if self.task.is_power
                    else TODOS_SYSTEM if self.task.is_todos
                    else IDEATION_SYSTEM if self.task.is_ideation
                    else GENERATION_SYSTEM
                ),
            },
            permission_mode="default",
            # The SDK stops reading the CLI's output at 1 MB per message, and
            # one Read of a ~500 KB PNG (base64 inside a JSON message) crossed
            # it and ended a landmark task. Agents review rendered previews all
            # the time, so allow messages far larger than any image they open.
            max_buffer_size=AGENT_MAX_BUFFER_BYTES,
            # Stream token deltas so the UI can render text as it arrives
            # instead of a block at a time.
            include_partial_messages=True,
            # On a high-effort run thinking is most of the wall clock — one
            # goddess-pose task spent 122s in a single block before its first
            # visible token, and the panel showed nothing for it. The CLI omits
            # thinking from the stream unless a display is asked for, which is
            # why not one `thinking` event exists in 157k rows. Ask for it, and
            # the panel's collapsed thinking step fills in as it arrives.
            thinking={"type": "adaptive", "display": "summarized"},
            can_use_tool=decide,
            # Claude only; the other agents ignore them (see `_native_hooks`).
            hooks=self._hooks(),
            mcp_servers=(
                {
                    "survey": surveyor.survey_server(
                        self.config.project_datasets(self.task.project),
                        # Only what this message brought. The project's data
                        # directory keeps every upload ever made to it, and a
                        # survey shown the lot spends its first turns working
                        # out which of them the operator actually meant.
                        self.task.survey_payload()["attachments"],
                    ),
                    # A survey asks too. Pre-planning is where a question
                    # belongs: it is the one step that has read the guide and
                    # looked at the material, and asking here parks a task with
                    # an activity pane rather than leaving a sentence in the
                    # chat that the next planning call will not remember.
                    "dex": self._ask_user_server(),
                }
                if self.task.is_survey
                else {"dex": self._ask_user_server()}
            ),
            # A survey reads structure and writes nothing, so it is given the
            # four survey tools and denied every built-in one. This is the
            # guarantee that a thousand-page document never enters the context:
            # not a line in the prompt asking nicely, but the absence of any
            # tool that could do it. `allowed_tools` is left unset for every
            # other scope, where the permission callback is what decides.
            **(
                {"allowed_tools": surveyor.TOOL_NAMES + ["mcp__dex__ask_user"]}
                if self.task.is_survey
                else {}
            ),
            # A survey's verdict comes back as structured output: the result
            # is its JSON, checked against the schema, never prose around it.
            **(
                {"output_format": {"type": "json_schema", "schema": surveyor.SURVEY_SCHEMA}}
                if self.task.is_survey
                else {}
            ),
            max_turns=(
                surveyor.MAX_TURNS if self.task.is_survey else self.config.max_turns
            ),
            # Read at task start, so a change applies to new work while runs
            # already going keep the effort they were planned with.
            effort=effort,  # type: ignore[arg-type]
            setting_sources=[],  # ignore local .claude config; the brief is the spec
            # Continues the earlier run's conversation when there is one, so the
            # agent keeps what it already worked out instead of starting over.
            resume=resume_session,
            stderr=lambda line: self.emit("error", message=line[:500], fatal=False),
            # The run's environment: what it skips and who its writes are
            # attributed to (see above).
            **({"env": env} if env else {}),
        )

        self._native_hooks = self._on_claude(options.model)
        self._refresh_utils_index()
        if self.task.is_survey:
            payload = self.task.survey_payload()
            prompt = survey_prompt(
                message=payload["message"],
                attachments=payload["attachments"],
                urls=payload["urls"],
                project=self.task.project or self.config.default_project,
                guide=payload["guide"],
            )
        elif self.task.is_design:
            # A design turn carries its conversation in `problem`, packed by the
            # API, because a task has one prompt field and the chat has a
            # history the model needs.
            payload = self.task.design_payload()
            prompt = design_prompt(
                message=payload["message"],
                project=self.task.project or self.config.default_project,
                project_dir=self.task_dir,
                python=Path(sys.executable),
                workspace=self.config.workspace,
                guide=payload["guide"],
                history=payload["history"],
            )
        elif self.task.is_power:
            from .linear import linear_context, ship_brief  # noqa: PLC0415

            prompt = power_prompt(self.task.problem, self.task_dir, self.config.workspace,
                                  ship=await ship_brief(self.store.db, self.task),
                                  follow_up=await linear_context(self.store, self.task, self.task_dir))
        elif self.task.is_todos:
            prompt = todos_prompt(self.task.problem)
        elif self.task.is_ideation:
            from .game_chat import game_root as _game_root  # noqa: PLC0415 -- the API module, imported lazily

            prompt = ideation_prompt(
                self.task.problem, self.task_dir,
                self.task.project_dir(self.config.assets_dir, self.config.default_project),
                sorted(skills.read_enabled(self.task.project_dir(self.config.assets_dir, self.config.default_project)).skills),
                game=_game_root(self.config, self.task.project),
            )
        else:
            prompt = generation_prompt(
                problem=self.task.problem,
                task_dir=self.task_dir,
                python=Path(sys.executable),
                manim_available=manim_available(),
                project_wide=self.task.project_wide,
                workspace=self.config.workspace,
                datasets_dir=self.config.project_datasets(self.task.project),
                skills=self._enabled_skills(),
                linked=self._linked_sources(),
            )

        # Tests switched off by whoever started it (a game chat's switch),
        # inherited from the task that asked for this one (design/18).
        if not self.task.e2e and not self.task.is_survey:
            prompt += E2E_OFF
            self.emit("text", text="End-to-end tests are off for this task.")

        # A session another agent kept (a Claude task continued on OpenCode,
        # say) cannot be resumed by this one: a fresh session gets the whole
        # brief, told that earlier work is already in the directory.
        if resume_session and not self._resumable(options.model, resume_session):
            self.emit("text", text="The previous session was another agent's; starting a fresh session on the same package.")
            import dataclasses

            options = dataclasses.replace(options, resume=None)
            resume_session = None
            prompt = FRESH_AFTER_LOST_SESSION + prompt

        # Woken after waiting on other tasks (deps.py): the session already has
        # the brief, so it is told only how they went. A fresh session (the old
        # one lost) gets the brief and the news together.
        brief_prompt = prompt
        woken = bool(self.task.wake_note)
        if self.task.wake_note:
            prompt = self.task.wake_note if resume_session else f"{prompt}\n\n{self.task.wake_note}"
            self.emit("text", text="Resumed: the tasks it waited on are done.")
            note, self.task.wake_note = self.task.wake_note, None
            try:
                await self.store.db.pool.execute("UPDATE tasks SET wake_note = NULL WHERE id = $1", self.task.id)
            except Exception:
                log.exception("could not clear the wake note of %s", self.task.id)
            brief_prompt = f"{brief_prompt}\n\n{note}"

        # A follow-up to a task that succeeded starts from the summary of its
        # session rather than the whole of it, when the operator chose so.
        compact = await self._compacts(options.model, resume_session, woken)

        # Taken before the agent runs, so what it wrote can be told apart from
        # what it inherited: a resumed attempt continues its parent's package,
        # and siblings sharing one open onto a directory that already has files
        # in it. Against emptiness alone, both would pass without lifting a
        # finger.
        before = self._artifacts() if self.task.builds_package else {}
        self._artifacts_before = before

        # A local model's token stats are read from the model router while it runs
        # (the agent's own reports of them add up wrong); stopped in the finally.
        self._start_proxy_stats()

        try:
            async with asyncio.timeout(self.config.task_timeout_s):
                async with self._client(options) as client:
                    if compact:
                        await self._compact(client)
                    await self._query(client, prompt)
                    await self._converse(client)
                    # A session resumed after it was cut off mid-turn (a server
                    # restart, a pause for capacity) can answer with an empty
                    # turn: nothing ran. Nudge it once to carry on.
                    if resume_session and self.task.turns == 0 and not self.task.is_chat:
                        self.emit("text", text="The resumed session did not run; asking it to carry on.")
                        await self._query(client, RESUME_NUDGE)
                        async for message in client.receive_response():
                            self._observe(message)
                # Still nothing: that session cannot go on. Start a fresh one on
                # the same package, told that earlier work is already there.
                if (resume_session and self.task.turns == 0 and not self.task.is_chat
                        and self.task.state not in (TaskState.FAILED, TaskState.PAUSED)):
                    self.emit("text", text="The resumed session still did not run; starting a fresh session on the same package.")
                    import dataclasses
                    async with self._client(dataclasses.replace(options, resume=None)) as client:
                        await self._query(client, FRESH_AFTER_LOST_SESSION + brief_prompt)
                        async for message in client.receive_response():
                            self._observe(message)
        except asyncio.CancelledError:
            self.task.finished_at = time.time()
            self.task.activity = None
            # Told apart by who cancelled it: dex making room is a pause it will
            # undo, a person pressing Stop is a cancellation it will not.
            if self.task.archived:
                self.set_state(TaskState.ARCHIVED)
            else:
                self.set_state(
                    TaskState.PAUSED if self.task.preempted else TaskState.CANCELLED
                )
            raise
        except TimeoutError:
            if self._review_result:
                # The timeout caught the pre-finish review's turn — the
                # optional one, given after the work was done and its result
                # recorded. A safety net does not fail the run it was
                # checking: close on the outcome the work before it earned,
                # the same way a clean end does.
                self.emit("text", text="The pre-finish check was cut short by the task's time "
                                       "limit; the task closes on the work before it.")
                await self._verdict()
            else:
                self._fail(f"timed out after {self.config.task_timeout_s:.0f}s")
        except Exception as exc:  # surfaced to the operator, never swallowed
            text = f"{type(exc).__name__}: {exc}"
            # A refusal from the CLI's raw path arrives raised rather than
            # yielded; same spent limit, same pause.
            if is_usage_limit_error(text):
                self._pause_for_limit(text)
            else:
                self._fail(text)
        else:
            await self._verdict()
        finally:
            self._stop_proxy_stats()
            try:
                self._count_scripted()
            except Exception:
                log.exception("could not count what %s changed", self.task.id)
            for future in list(self.task.pending.values()):
                if not future.done():
                    future.cancel()
            self.task.pending.clear()
            # A run that did not finish clean promotes nothing: drop its copies.
            leftover = getattr(self, "_skill_work_dir", None)
            if leftover is not None and self.task.state not in (TaskState.SUCCEEDED, TaskState.BLOCKED):
                import shutil

                shutil.rmtree(leftover, ignore_errors=True)
                self._skill_work_dir = None
            # An ideation run's sandbox scratch is temporary: gone once the run is
            # over, kept while it is only paused or blocked.
            if self.task.is_ideation and self.task.state.terminal:
                from . import sandbox  # noqa: PLC0415

                sandbox.clear_scratch(self.task_dir)

    async def _compacts(self, model: str | None, session: str | None, woken: bool) -> bool:
        """Whether this run compacts the session it resumes first: a new
        follow-up attempt (not a pause or a wake) of a task that succeeded, on
        Claude, with auto-compact on."""
        if (not session or woken or self.task.is_chat or self.task.turns
                or not self.task.parent_id or antigravity.is_agy(model) or opencode.is_oc(model)
                or codex.is_codex(model)):
            return False
        if not await self.settings.auto_compact():
            return False
        parent = await self.store.get(self.task.parent_id)
        return parent is not None and parent.state is TaskState.SUCCEEDED

    async def _compact(self, client: Any) -> None:
        """Compact the resumed session, so the follow-up starts from its
        summary. A compaction that fails leaves the session whole."""
        self.emit("text", text="The previous attempt succeeded; compacting its session to a summary first.")
        try:
            await self._query(client, COMPACT)
            async for message in client.receive_response():
                # Its result is not a turn of this task: only a failure is told.
                if isinstance(message, ResultMessage) and message.is_error:
                    self.emit("text", text=f"Compaction failed ({message.result or 'no reason given'}); "
                                           "continuing with the whole session.")
                elif isinstance(message, SystemMessage) and message.subtype == "compact_boundary":
                    self.emit("text", text="Compacted: this attempt starts from the summary.")
        except Exception as exc:
            log.exception("could not compact the session of %s", self.task.id)
            self.emit("text", text=f"Compaction failed ({type(exc).__name__}); continuing with the whole session.")

    def _resumable(self, model: str | None, session: str) -> bool:
        """Whether the agent this model runs on can resume `session`: OpenCode
        keeps `ses_…` ids, Antigravity and Codex the conversations and threads
        they have on disk, Claude the rest."""
        if (antigravity.is_agy(model) or opencode.is_oc(model) or codex.is_codex(model)) and self.task.is_survey:
            model = self.config.planner_model  # a survey runs on Claude (`_client`)
        on_agy = (antigravity.gemini_home() / "antigravity-cli" / "brain" / session).is_dir()
        on_codex = codex.has_thread(session)
        if opencode.is_oc(model):
            return session.startswith("ses_")
        if antigravity.is_agy(model):
            return on_agy
        if codex.is_codex(model):
            return on_codex
        return not session.startswith("ses_") and not on_agy and not on_codex

    def _client(self, options: ClaudeAgentOptions) -> Any:
        """The agent for this task's model: Claude, Antigravity on its CLI
        (design/27), OpenCode on the Go plan (design/28), or Codex on the
        ChatGPT plan (design/29)."""
        other = antigravity.is_agy(options.model) or opencode.is_oc(options.model) or codex.is_codex(options.model)
        if other and self.task.is_survey:
            # A survey is held to its four tools by `allowed_tools`, which only
            # Claude's CLI enforces: it stays on Claude, on the planner's model.
            import dataclasses

            options = dataclasses.replace(options, model=self.config.planner_model)
        if antigravity.is_agy(options.model):
            return antigravity.AgyClient(options, notice=lambda text: self.emit("text", text=text))
        if opencode.is_oc(options.model):
            return opencode.OpencodeClient(options, notice=lambda text: self.emit("text", text=text),
                                           project=self.task.project, task_id=self.task.id)
        if codex.is_codex(options.model):
            return codex.CodexClient(options, notice=lambda text: self.emit("text", text=text),
                                     status=self._status_line)
        return ClaudeSDKClient(options=options)

    def _status_line(self, line: str) -> None:
        """An agent's own one-line note on what it is doing (Codex's
        commentary): the task's activity, as a tool's title is."""
        if self.task.state is TaskState.RUNNING and line and line != self.task.activity:
            self.task.activity = line
            self.set_state(TaskState.RUNNING)

    def _machine(self, snapshot: Any) -> None:
        """The local model proxy's latest reading of the Mac and its server
        (power, DRAM, GPU, tokens per second), as a `machine` event for the task
        panel: at most one per MACHINE_EVERY_S, since the proxy tags every reply
        and a fresh reading comes only every few seconds."""
        now = time.time()
        if not isinstance(snapshot, dict) or now - self._machine_sent < MACHINE_EVERY_S:
            return
        keep = {k: snapshot[k] for k in MACHINE_KEYS if isinstance(snapshot.get(k), dict)}
        if not keep:
            return
        self._machine_sent = now
        self.emit("machine", **keep)

    def _start_proxy_stats(self) -> None:
        """A local model's token stats come from the model router, which counts
        every request's tokens itself (its /api/tasks, summed by the X-Task-Id
        each local request carries): the agent's own reports of them add up wrong
        (a task showed a 4-billion-token context). A cloud model's stats stay the
        agent's, and a router that does not answer leaves them as they were."""
        if self._proxy_stats is None and opencode.is_local(self.task.model):
            self._proxy_stats = asyncio.create_task(
                self._proxy_stats_loop(), name=f"dex-proxy-stats-{self.task.id}")

    async def _proxy_stats_loop(self) -> None:
        """Every PROXY_STATS_EVERY_S, what the router counted for this task's own
        requests, as a `proxy_stats` event when it has moved. A router answering
        without the endpoint (an older one) ends the poll: there is nothing to
        read there."""
        import httpx

        entry = opencode._local(self.task.model) or {}
        base = str(entry.get("url") or opencode.ROUTER_URL).rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        names = {str(entry.get(k) or "").lower() for k in ("served", "id")} - {""}
        # What the task has already filed: the baseline for the differences the
        # readings are filed as. A resumed task's earlier spend is in its rows
        # already, so counting from there keeps it from being counted twice.
        row = await self.store.db.pool.fetchrow(
            """SELECT COALESCE(sum(cost_usd), 0) AS cost,
                      COALESCE(sum(input_tokens), 0) AS input_tokens,
                      COALESCE(sum(cache_read_tokens), 0) AS cache_read_tokens,
                      COALESCE(sum(cache_write_tokens), 0) AS cache_write_tokens,
                      COALESCE(sum(output_tokens), 0) AS output_tokens,
                      COALESCE(sum(thinking_tokens), 0) AS thinking_tokens
                 FROM task_usage WHERE task_id = $1""", self.task.id)
        self._proxy_persisted = {"cost": float(row["cost"]),
                                 **{k: float(row[k]) for k in row.keys() if k != "cost"}}
        async with httpx.AsyncClient(timeout=5.0) as client:
            while True:
                await asyncio.sleep(PROXY_STATS_EVERY_S)
                try:
                    reply = await client.get(f"{base}/api/tasks", params={"ids": self.task.id})
                    if reply.status_code == 404:
                        return  # an older router, without the endpoint: nothing to read
                    if reply.status_code != 200:
                        continue
                    rows = (reply.json().get("tasks") or {}).get(self.task.id) or []
                except (httpx.HTTPError, ValueError):
                    continue
                # The row of this task's model, when the router served more than one.
                stats = (next((r for r in rows if str(r.get("model") or "").lower() in names), None)
                         or (rows[0] if len(rows) == 1 else None))
                if not isinstance(stats, dict) or not stats.get("requests"):
                    continue
                data = {
                    "contextTokens": int(stats.get("context_tokens") or 0),
                    "requests": int(stats.get("requests") or 0),
                    "inTokens": int(stats.get("tokens_in") or 0),
                    "cachedTokens": int(stats.get("tokens_cached") or 0),
                    "outTokens": int(stats.get("tokens_out") or 0),
                    "reasoningTokens": int(stats.get("tokens_reasoning") or 0),
                    "prefillTokens": int(stats.get("prefill_tokens") or 0),
                    "prefillMs": round(float(stats.get("prefill_ms") or 0), 1),
                    "decodeMs": round(float(stats.get("decode_ms") or 0), 1),
                }
                cost = float(stats.get("cost_total") or 0)
                if data != self._proxy_last:
                    self._proxy_last = data
                    self.emit("proxy_stats", **data)
                    self._persist_proxy_stats(data, cost)

    def _persist_proxy_stats(self, data: dict[str, int], cost: float) -> None:
        """The router's counts are the truth for local models: the task's row
        says what its own requests cost and read, and the boxes read it."""
        ctx = int(data.get("contextTokens") or 0)
        if ctx > 0 and ctx != self.task.context_tokens:
            self.task.context_tokens = ctx
            asyncio.create_task(self._store_context(ctx))
        counts = {
            "input_tokens": max(0, int(data.get("inTokens") or 0) - int(data.get("cachedTokens") or 0)),
            "cache_read_tokens": int(data.get("cachedTokens") or 0),
            "cache_write_tokens": 0,
            "output_tokens": int(data.get("outTokens") or 0),
            "thinking_tokens": int(data.get("reasoningTokens") or 0),
        }
        if any(counts.values()):
            self.task.tokens = counts
            asyncio.create_task(self._store_tokens(counts))
        if cost > 0 and cost != self.task.cost_usd:
            self.task.cost_usd = cost
            self.task.cost_is_estimate = False
            asyncio.create_task(self._store_cost(cost, estimate=False))
            self.emit("cost", costUsd=cost, estimate=False)
        # The dashboard sums `task_usage`, so the router's counts are filed
        # there too: the difference since the last filing, in this hour and
        # skill, as the boxes count them. The poll only calls this when a
        # reading has moved, and a baseline already at the reading files
        # nothing; a regression (the router's own restart) files nothing too.
        last = self._proxy_persisted or {
            "cost": 0.0, "input_tokens": 0.0, "cache_read_tokens": 0.0,
            "cache_write_tokens": 0.0, "output_tokens": 0.0, "thinking_tokens": 0.0}
        deltas = {k: max(0, counts[k] - last[k]) for k in counts}
        cost_delta = max(0.0, cost - last["cost"])
        self._proxy_persisted = {"cost": float(cost), **{k: float(v) for k, v in counts.items()}}
        if cost_delta > 0 or any(deltas.values()):
            hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
            asyncio.create_task(self._store_proxy_usage(hour, cost_delta, deltas))

    async def _store_proxy_usage(self, hour: datetime, cost: float, counts: dict[str, float]) -> None:
        try:
            await self.store.add_usage(self.task.id, hour, self._skill, cost,
                                       {k: int(v) for k, v in counts.items()})
        except Exception:
            log.exception("could not record the router's usage for %s", self.task.id)

    def _stop_proxy_stats(self) -> None:
        poll = self._proxy_stats
        self._proxy_stats = None
        if poll is not None and not poll.done():
            poll.cancel()

    async def _query(self, client: Any, prompt: str) -> None:
        """Start a turn: the model is given new input, after its process starts."""
        self._meter.boundary(time.time(), cold=True)
        await client.query(prompt)

    def _accrue(
        self, usage: Any, message_id: str | None = None, *, subagent: bool = False, lane: Any = None,
        ends: bool = False,
    ) -> None:
        """Add one message's usage to the rollup and the running estimate.

        Guarded separately from `_observe` so a pricing problem costs only the
        estimate, not the tool and text events in the same message.
        """
        if not usage:
            return
        if opencode.is_local(self.task.model):
            # The router counts local models' requests itself, per request and
            # per task; the agent's reports of them add up wrong (a task showed
            # a fifteen-million-token context). The router's counts land through
            # _persist_proxy_stats instead.
            return
        try:
            as_dict = usage if isinstance(usage, dict) else getattr(usage, "__dict__", None)
            if message_id and isinstance(as_dict, dict):
                # A message's usage arrives in parts (each block's, then the
                # final output count alone): price what it amounts to so far.
                merged = self._message_raw.setdefault(message_id, {})
                for key, value in as_dict.items():
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        merged[key] = max(merged.get(key) or 0, value)
                    elif value:
                        merged[key] = value
                as_dict = dict(merged)
            seen = self._message_usage.get(message_id, {}) if message_id else {}
            now = {
                "cost": pricing.estimate(self.task.model or self.config.model, as_dict),
                **pricing.tokens(as_dict),
            }
            added = {k: max(0, v - seen.get(k, 0)) for k, v in now.items()}
            if message_id:
                self._message_usage[message_id] = {k: max(v, seen.get(k, 0)) for k, v in now.items()}
        except Exception:
            log.exception("could not price usage for task %s", self.task.id)
            return
        cost = added.pop("cost")
        speed = None
        span = None
        try:
            speed = self._meter.usage(time.time(), throughput.in_tokens(added),
                                      int(added.get("output_tokens", 0)), message_id, lane, ends=ends)
            # The span this change's tokens and seconds cover, read with the
            # change itself: the panel's window clips a long call with it.
            span = self._meter.last_span
        except Exception:
            log.exception("could not time usage for task %s", self.task.id)
        if not any(added.values()) and cost <= 0 and not speed:
            return
        hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        key = (hour, self._skill)
        self._run_costs[key] = self._run_costs.get(key, 0.0) + cost
        self._write_usage(self.store.add_usage, self.task.id, hour, self._skill, cost,
                          {k: int(v) for k, v in added.items()})
        if speed:
            self._write_usage(self.store.add_throughput, self.task.id, hour, self._skill, speed)
        # The context window is this call's whole usage, not what it added: each
        # call rereads everything before it. A subagent's calls have a window of
        # their own, so only the main agent's move it.
        context = 0 if subagent else pricing.context_tokens(
            self._message_usage.get(message_id, now) if message_id else now)
        resized = context > 0 and context != self.task.context_tokens
        if resized:
            self.task.context_tokens = context
            asyncio.create_task(self._store_context(context))
        if cost > 0:
            self._estimated_cost += cost
            self.task.cost_usd = self._estimated_cost
            self.task.cost_is_estimate = True
        if cost > 0 or resized or speed:
            extra = {"throughput": {
                "in": int(speed["in_tokens"]), "inS": round(speed["in_seconds"], 3),
                "out": int(speed["out_tokens"]), "outS": round(speed["out_seconds"], 3),
                # When the change's tokens and seconds were spent: the panel
                # clips a call's span to the trailing window with it, so a call
                # longer than the window counts only the part inside it.
                **({"start": round(span[0], 3)} if span else {}),
            }} if speed else {}
            self.emit("cost", costUsd=self.task.cost_usd or 0.0, estimate=self.task.cost_is_estimate,
                      contextTokens=self.task.context_tokens, **extra)
        if cost > 0:
            asyncio.create_task(self._store_cost(self._estimated_cost, estimate=True))

    def _note_skill(self, tool: str, tool_input: dict[str, Any] | None) -> None:
        """Follow which skill the task is working with, so spend lands on it."""
        if self.task.is_power:
            return
        if self._attribution is None:
            self._attribution = skills.attribution(self.config.workspace)
        found = self._attribution.find(tool, tool_input)
        if not found or self._skill in found:
            return
        self._skill = found[0]
        if not self._skill_named:
            self._skill_named = True
            for (hour, skill), cost in list(self._run_costs.items()):
                if skill == "":
                    del self._run_costs[(hour, skill)]
                    key = (hour, self._skill)
                    self._run_costs[key] = self._run_costs.get(key, 0.0) + cost
            self._write_usage(self.store.name_usage_skill, self.task.id, self._skill)

    def _settle_change(self, tool_id: str, *, ok: bool) -> None:
        """A write went through: its lines count. One that was refused never happened."""
        change = self._pending_changes.pop(tool_id, None)
        if change is None or not ok:
            return
        path, lines = change.path, change.additions
        self._changed_paths.add(path)
        if is_work(path):
            self._note_file(change)
            code = is_code(path)
            self._write_usage(self._record_changes, lines if code else 0, 0 if code else lines)

    def _note_file(self, change: FileChange) -> None:
        """Fold one write into the summary's entry for its file: two edits read as one."""
        seen = self._file_tallies.setdefault(change.path, {
            "additions": 0, "deletions": 0, "created": change.created,
            "added": [], "changed": [], "removed": [], "line": None,
        })
        seen["additions"] += change.additions
        seen["deletions"] += change.deletions
        for key in ("added", "changed", "removed"):
            seen[key] = list(dict.fromkeys(seen[key] + getattr(change, key)))
        # Removed and put back (a rewrite by Write) is a change, not news; added
        # in this run is the news, whatever was edited inside it afterwards.
        back = set(seen["added"]) & set(seen["removed"])
        seen["added"] = [n for n in seen["added"] if n not in back]
        seen["removed"] = [n for n in seen["removed"] if n not in back]
        seen["changed"] = [n for n in dict.fromkeys(seen["changed"] + sorted(back)) if n not in seen["added"]]
        if change.first_line and (seen["line"] is None or change.first_line < seen["line"]):
            seen["line"] = change.first_line
        self._changed_files[change.path] = describe(
            seen["additions"], seen["deletions"], created=seen["created"],
            added=seen["added"], changed=seen["changed"], removed=seen["removed"], line=seen["line"],
        )

    def _scripted_changes(self) -> list[tuple[Path, int]]:
        """Files in the package that changed with no diff, which a command wrote, and their lines."""
        if not self.task.builds_package:
            return []
        root = self.config.workspace.resolve()
        changed = {str((root / p).resolve()) for p in self._changed_paths}
        found = []
        for relative, written in self._artifacts().items():
            path = (self.task_dir / relative).resolve()
            if self._artifacts_before.get(relative) == written or str(path) in changed or not is_work(relative):
                continue
            found.append((path, file_lines(path)))
        return found

    def _summary_links(self, summary: str) -> dict[str, str]:
        """Each file the summary mentions that exists, by its path from the assets root."""
        try:
            return summary_links(
                summary,
                task_dir=self.task_dir,
                project_dir=self.config.project_dir(self.task.project),
                assets_dir=self.config.assets_dir,
                ideas_dir=self.config.ideas_dir,
            )
        except Exception:
            log.exception("could not link the files %s's summary names", self.task.id)
            return {}

    def _summary_files(self) -> str:
        """The closing summary's list of every file this run changed (changes.files_section)."""
        files = dict(self._changed_files)
        root = self.config.workspace.resolve()
        try:
            scripted = self._scripted_changes()
        except Exception:
            log.exception("could not list what %s's commands wrote", self.task.id)
            scripted = []
        for path, lines in scripted:
            label = str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
            files.setdefault(label, describe(lines, 0, scripted=True))
        return files_section(files)

    def _count_scripted(self) -> None:
        """Files that changed in the package with no diff, which a command wrote: counted
        whole, since the old copy is gone. Also how a task that changed nothing gets its row."""
        code = assets = 0
        for path, lines in self._scripted_changes():
            code, assets = (code + lines, assets) if is_code(path) else (code, assets + lines)
        self._write_usage(self._record_changes, code, assets)

    async def _record_changes(self, code: int, assets: int) -> None:
        """Add to the rollup, and tell the Library if the package changed magnitude."""
        await self.store.add_changes(self.task.id, code, assets)
        project = self.task.project or self.config.default_project
        package = self.task.output_slug or self.task.slug
        tags = await self.store.package_sizes(project, package)
        if tags != self._size_tags:
            self._size_tags = tags
            self.emit("package_sizes", slug=package, projectSlug=project, tags=tags)

    def _settle_usage(self, total: float) -> None:
        """Correct this run's rollup rows to the agent's own total.

        The estimate is list price and misses what only the agent knows, so
        the rows keep its shape and take the real figure. A resumed session's
        total includes everything before it, which the rollup already holds.
        """
        if total <= 0:
            return

        async def settle() -> None:
            earlier = await self.store.session_usage(self.task.id, self.task.session_id)
            own = max(0.0, total - max(0.0, earlier - self._estimated_cost))
            if self._estimated_cost <= 0:
                hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
                self._run_costs[(hour, self._skill)] = own
                await self.store.add_usage(self.task.id, hour, self._skill, own, {})
            elif own > 0:
                factor = own / self._estimated_cost
                for (hour, skill), cost in self._run_costs.items():
                    self._run_costs[(hour, skill)] = cost * factor
                    await self.store.add_usage(self.task.id, hour, skill, cost * (factor - 1), {})
            self._estimated_cost = own or self._estimated_cost

        self._write_usage(settle)

    def _write_usage(self, write: Any, *args: Any) -> None:
        async def run() -> None:
            async with self._usage_lock:
                try:
                    await write(*args)
                except Exception:
                    log.exception("could not record usage for %s", self.task.id)

        task = asyncio.create_task(run())
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)

    async def _record_limit(self, info: dict[str, Any]) -> None:
        """Keep the reading. Never let it interfere with the run."""
        try:
            await self.settings.record_limit(info)
        except Exception:
            log.exception("could not record the rate limit reading")
            return
        # A rejection is the CLI saying it refused this call. The watcher
        # decides what to hold every five minutes; a rejection can strand a
        # whole queue in those five, so it is asked to re-decide now.
        if str(info.get("status")) == "rejected" and self.on_limit_reading is not None:
            try:
                await self.on_limit_reading()
            except Exception:
                log.exception("could not re-decide the usage hold")

    async def _store_cost(self, cost: float, *, estimate: bool) -> None:
        try:
            await self.store.set_cost(self.task.id, cost, estimate=estimate)
        except Exception:
            log.exception("could not record cost for %s", self.task.id)

    async def _hand_survey_on(self, result: str) -> None:
        """Give a finished survey to whoever plans from it."""
        if self.surveyed is None:
            log.warning("survey %s finished with nobody to plan from it", self.task.id)
            return
        try:
            await self.surveyed(self.task, result)
        except Exception:
            # The survey itself succeeded and its activity is on record; a
            # failure to plan from it must not mark the run as failed.
            log.exception("could not plan from survey %s", self.task.id)

    def _chat_game_roots(self) -> tuple[Path, ...]:
        """The game folder a chat task may write into, from .dex/game-chat.json."""
        if not self.task.is_chat:
            return ()
        from .game_chat import game_root  # noqa: PLC0415 -- the API module, imported lazily

        root = game_root(self.config, self.task.project)
        return (root,) if root else ()

    async def take_notes(self) -> list[str]:
        """The follow-up notes queued for this run since it started, marked delivered.

        `TaskManager.queue_message` flags them on the live task; nothing is
        read from the database until it has. Their run options apply from now.
        """
        if not self.task.notes_waiting or self.task.inbox is None:
            return []
        self.task.notes_waiting = False
        try:
            notes = TaskMessageStore(self.store.db)
            options = await notes.pending_options(self.task.id)
            held = await notes.take(self.task.id)
        except Exception:
            log.exception("could not take the notes for %s", self.task.id)
            return []
        if held:
            if options:
                self.task.options = {**(self.task.options or {}), **options}
                await self.store.set_options(self.task.id, self.task.options)
            self._run_notes.extend(held)
            self.emit("task_message_delivered", count=len(held), startedTaskId=self.task.id)
            self.emit("text", text=f"A follow-up note arrived: taking it into account now "
                                   f"({len(held)} note{'s' if len(held) != 1 else ''}).")
        return held

    # ------------------------------------------------------------- finish check

    def _finish_review_applies(self) -> bool:
        """Whether a run gets the pre-finish review: the scopes that carry the
        tools to start or continue tasks, since the review's remedy is to
        delegate the missed work. A survey only answers, a split only adds
        todos, an ideation run proposes and logs, and a power task without a
        todo starts none either: nothing for them to have missed starting."""
        if self.task.is_survey or self.task.is_todos or self.task.is_ideation:
            return False
        return not (self.task.is_power and not self.task.todo)

    def _finish_problem(self) -> str:
        """The request the review checks against: the brief — for a design turn
        the message it carries, since its problem is the packed conversation."""
        if self.task.is_design:
            return self.task.design_payload()["message"]
        return self.task.problem or ""

    def _finish_skill_list(self) -> list[tuple[str, str, str]]:
        """(name, description, thread) of every skill the project has on.

        A skill that declares no thread still gets one named for it the first
        time its work is started (deps.skill_thread), so every skill here names
        the thread its work belongs in.
        """
        from .deps import skill_thread_title  # noqa: PLC0415

        project_dir = self.task.project_dir(self.config.assets_dir, self.config.default_project)
        threaded = skills.thread_skills(self.config.workspace, project_dir)
        found = []
        for name, version in skills.read_enabled(project_dir).skills.items():
            skill = skills.find(self.config.workspace, name, version)
            if skill is None:
                continue
            thread = threaded[name].thread if name in threaded else skill_thread_title(name)
            found.append((name, skill.description, thread))
        return found

    async def _finish_dep_list(self) -> list[dict[str, Any]]:
        """The tasks this one started, continued or waits on, and where they stand."""
        if self.graph is None:
            return []
        try:
            ids = await self.graph.store.of(self.task.id)
            return await self.graph.statuses(ids[-20:]) if ids else []
        except Exception:
            log.exception("could not read the dependencies of %s for its finish review", self.task.id)
            return []

    async def _finish_review(self) -> str | None:
        """The pre-finish stage's review turn, or None when the run may end.

        Once per run, at the point the run would otherwise close: the request
        and the follow-ups it took, the skills the project has on — each with
        the thread its work belongs in — and the tasks this one started,
        continued or waits on, for the agent to check that nothing the request
        asks for was left undone or unstarted, and to do what was missed
        before the summary (`_converse` gives it as the turn before the end).
        A run that starts work there ends blocked and is resumed to finish;
        one that finds nothing missed ends with its summary, as before.
        """
        if (self._finish_checked or not self._finish_review_applies() or self.graph is None
                or self.task.state in (TaskState.FAILED, TaskState.PAUSED)):
            return None
        self._finish_checked = True
        try:
            self.emit("text", text="Pre-finish check: verifying the request was carried through "
                                   "before the summary.")
            return finish_review_prompt(
                problem=self._finish_problem(),
                follow_ups=self._run_notes[-5:],
                skills=self._finish_skill_list(),
                deps=await self._finish_dep_list(),
            )
        except Exception:
            # The check is a safety net, not a gate: a failure to build it lets
            # the run close as it would have, rather than failing the task.
            log.exception("could not build the finish review for %s", self.task.id)
            return None

    async def _converse(self, client: ClaudeSDKClient) -> None:
        """Run a task: its turns, plus whatever a person types meanwhile.

        Each message (`task.inbox`, filled by the game chat and the task's
        activity chat) interrupts the turn under way and goes to the same
        session as the next turn, so the agent takes it into account at once
        rather than after finishing what it was doing. What was held for this
        task before it started goes first. The run ends when a turn finishes
        with nothing left in the inbox; anything typed after that point is
        held as a follow-up note and starts the next attempt.
        """
        inbox: asyncio.Queue[str] = asyncio.Queue()
        self.task.inbox = inbox
        notes = TaskMessageStore(self.store.db)
        options = await notes.pending_options(self.task.id)
        self.task.notes_waiting = False  # what is held now is taken here
        if held := await notes.take(self.task.id):
            inbox.put_nowait("\n\n".join(held))
            self.task.options = {**(self.task.options or {}), **options}
            await self.store.set_options(self.task.id, self.task.options)
            self.emit("task_message_delivered", count=len(held), startedTaskId=self.task.id)
        due = 1  # turns still to finish: the opening prompt
        interrupted: asyncio.Event | None = None
        retries = 0

        # Set while every turn has finished but background work is still
        # running: the next turn is one the harness starts when a job ends.
        idle = False
        idle_since = 0.0
        self._background = {}
        self._background_agents = set()

        async def feed() -> None:
            nonlocal due, interrupted, idle
            while True:
                text = await inbox.get()
                # The pre-finish review checks the follow-ups against the
                # request: a live message is one of the follow-ups. It also
                # cuts the review turn short, whose result then never comes.
                self._run_notes.append(text)
                self._review_result = False
                # Stop the turn under way and wait for it to wind down, so its
                # result is not taken for the new turn's.
                interrupted = asyncio.Event()
                # What the agent was waiting for an answer to is dropped: this
                # message is what it gets instead.
                for waiting in list(self.task.pending.values()):
                    waiting.cancel()
                if idle:
                    # Between turns, waiting on background work: there is no
                    # turn to stop, and no interrupted result will come.
                    idle = False
                else:
                    with contextlib.suppress(Exception):
                        await client.interrupt()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(interrupted.wait(), timeout=20)
                interrupted = None
                due += 1
                who = "player" if self.task.is_chat else "operator"
                self.emit("text", text=f"The {who} sent a message: taking it into account.")
                await self._query(client, chat_interjection(text, chat=self.task.is_chat))

        feeder = asyncio.create_task(feed(), name=f"dex-chat-inbox-{self.task.slug}")
        messages = client.receive_messages().__aiter__()
        try:
            while True:
                try:
                    if idle:
                        left = idle_since + self._background_cap(client) - time.monotonic()
                        message = await asyncio.wait_for(messages.__anext__(), max(left, 0.001))
                    else:
                        message = await messages.__anext__()
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    jobs = self._background_jobs(client)
                    self.emit("text", text=f"Stopped waiting for background work after "
                                           f"{self._background_cap(client) / 60:.0f} minutes: "
                                           + "; ".join(jobs.values() or ["unnamed"]) + ".")
                    break
                self._track_background(message)
                if idle and not isinstance(message, (ResultMessage, SystemMessage, RateLimitEvent)):
                    # The harness started a turn of its own: a job finished and
                    # the agent is reading its result.
                    idle = False
                    due += 1
                    self.task.activity = None
                    if self.task.state is TaskState.RUNNING:
                        self.set_state(TaskState.RUNNING)
                if isinstance(message, ResultMessage) and interrupted is not None and not interrupted.is_set():
                    # The turn the player's message cut short ends as an error;
                    # that is the interrupt, not a failure, so it is not reported.
                    interrupted.set()
                    due = max(0, due - 1)
                    continue
                if (isinstance(message, ResultMessage) and message.is_error
                        and CONNECTION_ERROR.search(message.result or "") and retries < CONNECTION_RETRIES):
                    # The connection failed, not the work: the same turn goes on.
                    retries += 1
                    delay = RETRY_BASE_S * 2 ** (retries - 1)
                    self.emit("text", text=f"{(message.result or '').strip()} - trying again in "
                                           f"{delay:.0f}s ({retries} of {CONNECTION_RETRIES}).")
                    await asyncio.sleep(delay)
                    await self._query(client, CARRY_ON)
                    continue
                if isinstance(message, ResultMessage) and self._park_cut:
                    break  # the parked turn dex cut short: blocked by `run`, not failed
                if (self._park_on and not self._park_cut and not self._native_hooks
                        and isinstance(message, AssistantMessage)
                        and any(isinstance(b, ToolUseBlock) for b in message.content)):
                    # Parked, and the agent carried on instead of ending its turn
                    # (any call, wait_for_tasks again included: one agent called
                    # it 30 times in five minutes, its dependency never starting):
                    # dex ends it, so this task gives up its slot and what it waits
                    # on runs (a story once polled for minutes, its e2e task queued
                    # behind every other, then ran the e2e test itself).
                    self._park_cut = True
                    self.emit("text", text="Parked, but the agent went on working: ending its turn so what "
                                           "it waits on can run.")
                    with contextlib.suppress(Exception):
                        await client.interrupt()
                    continue
                self._observe(message)
                if not isinstance(message, ResultMessage):
                    continue
                due = max(0, due - 1)
                if due == 0 and inbox.empty() and interrupted is None:
                    if not self._park_on and (held := await self.take_notes()):
                        # Queued while the turn ran, and it ended before another
                        # call took them: the next turn, in this same session.
                        due += 1
                        await self._query(client, note_between_steps(held, call=False))
                        continue
                    if not self._park_on and (jobs := self._background_jobs(client)):
                        # Work the agent left running: the session stays open
                        # until it finishes and the agent has read the result.
                        if not idle:
                            idle, idle_since = True, time.monotonic()
                        self.task.activity = (f"waiting on background work: "
                                              + "; ".join(jobs.values()))[:200]
                        if self.task.state is TaskState.RUNNING:
                            self.set_state(TaskState.RUNNING)
                        continue
                    # The pre-finish stage: once per run, before the run closes,
                    # the agent checks the request against the skills and the
                    # tasks it started, and does anything they show missed.
                    if not self._park_on and (review := await self._finish_review()) is not None:
                        due += 1
                        self._review_result = True
                        await self._query(client, review)
                        continue
                    break
        finally:
            feeder.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await feeder
            if hasattr(messages, "aclose"):
                with contextlib.suppress(Exception):
                    await messages.aclose()
            self.task.inbox = None
            # Still unread in the database: delivered as the next attempt.
            self.task.notes_waiting = False
            # Typed after the last turn ended: kept for the follow-up attempt.
            while not inbox.empty():
                text = inbox.get_nowait()
                with contextlib.suppress(Exception):
                    await TaskMessageStore(self.store.db).add(self.task.id, text)

    _background: dict[str, str] = {}

    def _track_background(self, message: Any) -> None:
        """Keep `_background` (job id -> what it is) up to date from Claude's
        task messages, and say in the activity when a job starts or ends.

        `background_tasks_changed` carries the whole list and is taken as it
        is; a start adds a job, a terminal status from either a notification
        or an update removes it (the CLI sends only one of the two at times).
        """
        try:
            if isinstance(message, TaskStartedMessage):
                self._background[message.task_id] = message.description or message.task_type or "a job"
                if (message.task_type or "") in AGENT_TASK_TYPES:
                    self._background_agents.add(message.task_id)
            elif isinstance(message, TaskNotificationMessage):
                if self._background.pop(message.task_id, None) is not None or message.summary:
                    self.emit("text", text=f"Job {message.status}: "
                                           f"{(message.summary or message.task_id).strip()[:300]}")
            elif isinstance(message, TaskUpdatedMessage):
                status = (message.patch or {}).get("status") or getattr(message, "status", None)
                if status in TERMINAL_TASK_STATUSES and message.task_id in self._background:
                    what = self._background.pop(message.task_id)
                    self.emit("text", text=f"Job {status}: {what}")
            elif isinstance(message, SystemMessage) and message.subtype == "background_tasks_changed":
                tasks = (message.data or {}).get("tasks")
                if isinstance(tasks, list):
                    self._background = {
                        str(t.get("task_id") or t.get("id")): str(t.get("description") or t.get("task_type") or "a job")
                        for t in tasks if isinstance(t, dict) and (t.get("task_id") or t.get("id"))
                        and t.get("status", "running") not in TERMINAL_TASK_STATUSES
                    }
        except Exception:
            log.exception("could not track background work for %s", self.task.id)

    _background_agents: set[str] = set()

    def _background_cap(self, client: Any) -> float:
        """How long to wait for what is left: the long wait while agent work
        is among it, the shorter one for commands alone."""
        agents = getattr(client, "background_agents", None)
        if callable(agents):
            with contextlib.suppress(Exception):
                return BACKGROUND_WAIT_S if agents() else BACKGROUND_SHELL_WAIT_S
        live = set(self._background_jobs(client))
        return BACKGROUND_WAIT_S if live & self._background_agents else BACKGROUND_SHELL_WAIT_S

    def _background_jobs(self, client: Any) -> dict[str, str]:
        """Background work still running: the client's own count when it keeps
        one (OpenCode), else what Claude's task messages said."""
        pending = getattr(client, "pending_background", None)
        if callable(pending):
            with contextlib.suppress(Exception):
                return dict(pending())
            return {}
        return dict(self._background)

    async def _post_design_reply(
        self, thread_id: str, summary: str, failed: bool = False
    ) -> None:
        """Append a design turn's answer to its thread.

        Written through the same store the API uses, so a reload shows it; the
        event is what puts it on screen without one.
        """
        try:
            message = ThreadMessage(
                role="dex", kind="text", text=summary.strip()[:4000],
                # `taskId` is what lets the reader open the run behind the
                # reply; without it a finished turn's activity is unreachable.
                data={
                    "project": self.task.project,
                    "taskId": self.task.id,
                    "failed": failed,
                },
            )
            await ThreadStore(self.store.db).append(thread_id, message)
            self.bus.publish(
                Event(
                    type="thread_message",
                    data={"threadId": thread_id, "message": message.to_json()},
                    project=self.task.project,
                )
            )
        except Exception as exc:
            # The run itself succeeded; failing to echo it must not undo that.
            # But it must not be silent either: this swallowed an ImportError
            # for every design turn ever run — `ThreadMessage` was imported
            # from the wrong module — and the only trace was a line in a log
            # nobody reads, while the thread quietly lost every reply.
            log.exception("could not post the design reply for %s", self.task.id)
            self.emit(
                "error",
                message=f"The turn finished but its reply could not be posted: {exc}",
                fatal=False,
            )

    async def _store_context(self, tokens: int) -> None:
        try:
            await self.store.set_context_tokens(self.task.id, tokens)
        except Exception:
            log.exception("could not record the context size for %s", self.task.id)

    async def _store_tokens(self, counts: dict[str, int]) -> None:
        try:
            await self.store.set_tokens(self.task.id, counts)
        except Exception:
            log.exception("could not record tokens for %s", self.task.id)

    async def _store_session(self, session_id: str) -> None:
        try:
            await self.store.set_session(self.task.id, session_id)
        except Exception:
            log.exception("could not record session for %s", self.task.id)

    def _enabled_skills(self) -> list[tuple[str, str, str, bool]]:
        """Every enabled skill: name, description, directory, and whether it
        has `utils/` a helper could be promoted into.

        The path is the versioned one, because that is the only path the
        permission policy allows. A widget-only skill is still listed — its
        `SKILL.md` is worth reading — but without the promote line, since there
        is nowhere in it to put a module.
        """
        try:
            project_dir = self.task.project_dir(
                self.config.assets_dir, self.config.default_project
            )
            on = skills.read_enabled(project_dir).skills
            # Matched on name *and* version. Two versions of a skill can sit
            # side by side, and matching the name alone listed both — which
            # tells a task to read two sets of instructions and leaves it to
            # guess which directory it may write to.
            work = getattr(self, "_skill_work", None) or {}
            return [
                # The task's own working copy when it has one: that is where it
                # reads the instructions and where a promotion goes.
                (s.name, s.description, str(work[s.name][1]) if s.name in work else str(s.path), s.utils_dir.is_dir())
                for s in skills.all_skills(self.config.workspace)
                if on.get(s.name) == s.version
            ]
        except Exception:
            log.exception("could not read the enabled skills for %s", self.task.id)
            return []

    _skill_work: dict | None = None

    def _prepare_skill_work(self) -> None:
        """Give this task its own working copy of each enabled skill.

        A promotion is written there, not into the published version other
        tasks share, and applied at the end under the skill's lock onto
        whatever version the project is on by then (`skills.promote`). A design
        turn edits drafts instead and gets none.
        """
        self._skill_work = None
        if self.task.is_design:
            return
        try:
            root = self.config.state_dir / "skill-work" / self.task.id
            self._skill_work_dir = root
            self._skill_work = skills.work_copies(
                self.config.workspace,
                self.task.project_dir(self.config.assets_dir, self.config.default_project),
                root,
            )
        except Exception:
            # Without copies the task simply cannot promote: the shared
            # versions stay out of its writable roots either way.
            log.exception("could not copy skills for %s", self.task.id)
            self._skill_work = {}

    def _adopt_drafts(self) -> None:
        """Publish what a design turn authored, and move every project onto it.

        Different from a task's promotion on purpose. A task writing a helper
        is doing it in passing, so only its own project moves. A design turn is
        an authoring act — deliberate, and tested before it lands — so
        everything on that skill moves, or the thing just designed is running
        nowhere.

        Only what this turn drafted: the drafts on disk when the run started
        are snapshotted (`_drafts_before`) and the turn publishes just the ones
        that appeared or changed since. A draft another conversation left
        half-written stays on disk for its own conversation to finish.
        """
        try:
            before: dict[str, str] = getattr(self, "_drafts_before", {})
            names = {
                name for name, digest in skills.draft_fingerprints(self.config.workspace).items()
                if before.get(name) != digest
            }
            if not names:
                return
            done = skills.adopt(self.config.workspace, self.config.assets_dir, names=names)
            for name, version, moved in done:
                log.info("published %s@%s onto %s", name, version, moved or "nobody")
                where = ", ".join(moved) if moved else "no project yet"
                self.emit(
                    "text",
                    text=f"Published `{name}@{version}` — {where} now on it.",
                )
        except Exception:
            log.exception("could not adopt drafts after %s", self.task.id)

    def _resync_skills(self) -> None:
        """Publish what this task promoted: per skill, locked, rebased onto the project's version now.

        After the run, not during it: a task that promoted a helper and then
        failed its own checks should not leave a published version behind.
        Never fails a task: the work is done and on disk either way. A
        promotion that collides with another (both changed the same lines) is
        not published; the task's copy is kept in its package for a person.
        """
        work = getattr(self, "_skill_work", None)
        try:
            if work:
                project_dir = self.task.project_dir(self.config.assets_dir, self.config.default_project)
                out = skills.promote(self.config.workspace, project_dir, work,
                                     state_dir=self.config.state_dir, owner=self.task.slug)
                if out["changed"]:
                    names = ", ".join(f"{n}@{v}" for n, v in out["changed"].items())
                    log.info("task %s promoted into %s", self.task.id, names)
                    self.emit("text", text=f"Published {names} with this task's helpers, on top of "
                              "whatever other tasks promoted meanwhile. This project is on it.")
                for name, files in out["conflicts"].items():
                    keep = self.task_dir / "promotion-conflicts" / name
                    import shutil
                    shutil.rmtree(keep, ignore_errors=True)
                    shutil.copytree(work[name][1], keep)
                    self.emit("text", text=f"Not promoted into {name}: another task changed the same "
                              f"lines of {', '.join(files)} meanwhile. This task's copy is in "
                              f"promotion-conflicts/{name}/ for a person to merge.")
        except Exception:
            log.exception("could not promote skills after %s", self.task.id)
        finally:
            cleanup = getattr(self, "_skill_work_dir", None)
            if cleanup is not None:
                import shutil

                shutil.rmtree(cleanup, ignore_errors=True)
                self._skill_work_dir = None

    def _linked_sources(self) -> list[tuple[str, str]]:
        """Directories linked into this project from elsewhere on the machine.

        Read now rather than at task start for the same reason the rest is: a
        link made while a batch is queued should reach the tasks that have not
        started yet.
        """
        found = []
        for link in local_sources.links(
            self.config.project_datasets(self.task.project)
        ):
            if not link.readable:
                # Listed as broken rather than dropped. A task told nothing is
                # there reports a missing file; one told the link is broken
                # says something the operator can act on.
                found.append((link.name, f"**unreadable** — `{link.target}` is not listable"))
                continue
            count = f"{link.entries:,}{'+' if link.partial else ''}"
            found.append((link.name, f"{count} entries, on `{link.target}`"))
        return found

    def _refresh_utils_index(self) -> None:
        """Rewrite the project's `utils/API.md` before the agent reads it.

        The guides send a task to that one file instead of the modules — 13% of
        the bytes — but a generated index is only worth reading if it is true.
        Doing it here means it cannot drift behind a module a previous task
        changed and forgot to regenerate. Writes only on a real difference, so
        in the steady state it touches nothing and the watcher stays quiet.
        """
        project_dir = self.task_dir if self.task.project_wide else self.task_dir.parent
        try:
            from .tools.utils_api import write

            write(project_dir)
        except Exception:
            # An index is a convenience. Never fail a task over one.
            log.exception("could not refresh the utils index for %s", project_dir)

    def _time_delta(self, message: Any) -> None:
        """Mark a model's output as it streams, for its tokens per second."""
        event = getattr(message, "event", None) or {}
        kind, index = event.get("type"), event.get("index")
        lane = getattr(message, "parent_tool_use_id", None)
        now = time.time()
        if kind == "message_start":
            self._streaming_message[lane] = (event.get("message") or {}).get("id")
        elif kind == "message_delta":
            # A message's final output count comes only here: the per-block
            # messages carry what had been written when each block began.
            message_id = self._streaming_message.get(lane)
            if message_id and event.get("usage"):
                self._accrue(event["usage"], message_id, subagent=lane is not None, lane=lane, ends=True)
        elif kind == "content_block_start":
            # The model has begun this block: a thinking block's text may only
            # arrive whole, at its end, so its first delta is no first token.
            self._meter.token(now, lane)
            self._block_started[(lane, index)] = now
        elif kind == "content_block_delta":
            self._meter.token(now, lane)
            self._block_started.setdefault((lane, index), now)
        elif kind == "content_block_stop":
            started = self._block_started.pop((lane, index), None)
            if started is not None:
                self._meter.token(now, lane)
                if now - started > throughput.STREAM_GAP:
                    self._meter.stream(lane)

    def _translate_delta(self, message: Any) -> None:
        """One Anthropic stream event -> an append to a text or thinking block."""
        event = getattr(message, "event", None) or {}
        kind = event.get("type")
        index = event.get("index")

        if kind == "content_block_start":
            block = event.get("content_block") or {}
            block_type = block.get("type")
            if block_type in ("text", "thinking"):
                self._blocks[index] = f"{message.uuid}:{index}"
                self._block_kinds[index] = block_type
            return

        if kind == "content_block_delta":
            delta = event.get("delta") or {}
            block_id = self._blocks.get(index)
            if block_id is None:
                return
            if delta.get("type") == "text_delta" and delta.get("text"):
                self.emit("text_delta", id=block_id, delta=delta["text"])
            elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                self._thinking_streams = True
                self.emit("thinking_delta", id=block_id, delta=delta["thinking"])
            return

        if kind == "content_block_stop":
            block_id = self._blocks.pop(index, None)
            self._block_kinds.pop(index, None)
            if block_id is not None:
                self.emit("block_end", id=block_id)

    def _artifacts(self) -> dict[Path, int]:
        """Every artifact in the package, and when it was last written.

        The watcher's own test, so what it already declines to announce —
        `__pycache__`, `.cues`, a half-written `.part` — is not counted here
        either. Relative paths, because the ignore list is matched against path
        parts and the absolute prefix is none of its business.
        """
        found: dict[Path, int] = {}
        if not self.task_dir.is_dir():
            return found
        for path in self.task_dir.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(self.task_dir)
            if not is_artifact(relative):
                continue
            try:
                found[relative] = path.stat().st_mtime_ns
            except OSError:  # vanished mid-walk; it is not output either way
                continue
        return found

    def _wrote_anything(self, before: dict[Path, int]) -> bool:
        """Whether this run put a file worth showing into its package.

        A file nobody had before, or one whose contents were rewritten. Asking
        only whether the directory is non-empty would let a run that inherited
        a full package coast on somebody else's work.
        """
        return any(
            before.get(relative) != written
            for relative, written in self._artifacts().items()
        )

    def _pause_for_limit(self, result: str) -> None:
        """The agent refused work because a limit is spent: Claude's, or the
        quota of the provider an `agy:`/`oc:`/`codex:` model runs on (a 429).

        Failing here throws away a task somebody is waiting on, and the queue
        dispatches the next one into the same refusal — one failure per task,
        and a batch of them fails itself to death inside a minute (fifty-five
        tasks in seventy seconds on 27 Oct). So this is the shape of the other
        limit paths instead: the run stops in place, keeps its agent session
        on the row, and dex holds the fleet until the window the CLI named has
        rolled over, whereupon rebalance puts the paused work back.
        """
        self.task.activity = limit_pause_note(result, self.task.model)
        # Not failed, so no terminal fields: the task has not ended, it has
        # stopped where the window caught it.
        self.task.finished_at = None
        self.set_state(TaskState.PAUSED)
        asyncio.create_task(self._store_limit_pause(result))

    async def _store_limit_pause(self, result: str = "") -> None:
        """Persist the pause, with the session to resume, and hold the fleet."""
        try:
            await self.store.set_state(
                self.task.id,
                TaskState.PAUSED,
                resumed_from=self.task.session_id,
                activity=self.task.activity,
                finished_at=None,
            )
        except Exception:
            log.exception("could not persist the usage pause for %s", self.task.id)
        # A rejected call does not always carry a reading: some refusals come
        # back as the error text alone. The watcher needs one to hold on, or
        # the fleet keeps dispatching into the same refusal; a conservative
        # shared-weekly reading is corrected by the next probe (or the next
        # run's own RateLimitEvent) a few minutes later.
        own = provider_window(self.task.model)
        try:
            if own is not None:
                # Antigravity and OpenCode report no usage as they go: their
                # refusal is the reading, held until the reset it names (an
                # hour when it names none; a refusal after that sets it again).
                wait = resets_in(result) or 3600.0
                await self.settings.record_limit(
                    {"rateLimitType": own, "status": "rejected", "resetsAt": time.time() + wait})
            else:
                snapshot = await self.settings.limit_snapshot()
                fresh = [
                    w for w, r in snapshot.items()
                    if isinstance(r, dict) and r.get("status") == "rejected"
                    and time.time() - r.get("seenAt", 0) < 60
                ]
                if not fresh:
                    await self.settings.record_limit(
                        {"rateLimitType": "seven_day", "status": "rejected"})
        except Exception:
            log.exception("could not record a synthetic reading for %s", self.task.id)
        if self.on_limit_reading is not None:
            try:
                await self.on_limit_reading()
            except Exception:
                log.exception("could not re-decide the usage hold")

    def _fail(self, message: str) -> None:
        if self.task.archived:
            # Archived out from under the run. The SDK reports the vanished
            # subprocess as an error; there is nothing wrong and nothing to
            # resume.
            self.task.activity = None
            self.set_state(TaskState.ARCHIVED)
            return
        if self.task.preempted:
            # dex stopped this itself — a restart, or making room. The agent
            # reports that as an error because its subprocess vanished, but
            # nothing is wrong with the work and it should go again.
            self.task.finished_at = None
            self.task.activity = None
            self.set_state(TaskState.PAUSED)
            return
        # Missing credentials is by far the most common first-run failure, and
        # the SDK's own wording ("Please run /login") points at the wrong fix
        # for a server, so say what to actually do.
        if is_auth_error(message):
            message = f"{message}\n\n{AUTH_HINT}"
        self.task.error = message
        self.task.finished_at = time.time()
        self.task.activity = None
        self.emit("error", message=message, fatal=True)
        self.set_state(TaskState.FAILED, error=message)
        if self.task.is_design and self.task.thread_id:
            # A design turn that succeeds posts its answer into the thread, and
            # that message is the only thing linking back to the run. One that
            # failed posted nothing, so the turn vanished from the conversation
            # the moment it stopped being live — no reply, no chip, no way back
            # to the activity that would say what went wrong.
            asyncio.create_task(
                self._post_design_reply(
                    self.task.thread_id, f"That turn failed.\n\n{message}", failed=True
                )
            )

    # ------------------------------------------------------------- translate

    def _observe(self, message: Any) -> None:
        """Translate one message, never letting that failure end the run.

        Reporting is not the work. A bad cost estimate, an unexpected message
        shape, or a formatting slip should cost a line in the log, not the task
        the agent is part-way through. Errors from *receiving* messages are a
        different matter and still fail the run — those mean the agent itself
        has stopped.
        """
        try:
            self._translate(message)
        except Exception:
            kind = type(message).__name__
            log.exception("could not translate a %s for task %s", kind, self.task.id)
            self.emit(
                "error",
                message=f"Could not render a {kind} from the agent; the run continues.",
                fatal=False,
            )

    def _translate(self, message: Any) -> None:
        if isinstance(message, StreamEvent):
            self._time_delta(message)
            self._translate_delta(message)
            return

        if isinstance(message, SystemMessage):
            if message.subtype == "model_request":
                # The local model relay saw a request go out: a new call.
                self._meter.boundary(time.time())
                return
            if message.subtype == "machine":
                self._machine(message.data)
                return
            if message.subtype == "init":
                session_id = message.data.get("session_id")
                if session_id and session_id != self.task.session_id:
                    self.task.session_id = session_id
                    # Recorded immediately: if the server dies mid-run, this is
                    # the only handle on the work the agent has already done.
                    asyncio.create_task(self._store_session(session_id))
            return

        if isinstance(message, AssistantMessage):
            lane = getattr(message, "parent_tool_use_id", None)
            if message.content:
                # A finished block (a tool call, a whole part) is output too.
                self._meter.token(time.time(), lane)
            # A message of usage alone (OpenCode, Codex, Antigravity) closes
            # its model call; Claude's come with each block, mid-call.
            self._accrue(getattr(message, "usage", None), getattr(message, "message_id", None),
                         subagent=lane is not None, lane=lane, ends=not message.content)
            for block in message.content:
                # Text already arrived as deltas; re-emitting the completed
                # block here would duplicate every word.
                if isinstance(block, TextBlock):
                    continue
                if isinstance(block, ThinkingBlock):
                    # Thinking usually arrives as deltas too — but when the CLI
                    # hands it over only as a finished block, skipping it here
                    # dropped it entirely and the task looked idle for minutes.
                    #
                    # Matching this text against what streamed is what the first
                    # version did, and it duplicated every block in the panel:
                    # the SDK yields this message before the block's trailing
                    # `content_block_stop`, so the comparison ran against a set
                    # that did not have the text yet. One delta anywhere in the
                    # run is proof enough that the deltas are coming.
                    if block.thinking and not self._thinking_streams:
                        self.emit("thinking", text=block.thinking)
                    continue
                if isinstance(block, ToolUseBlock):
                    self._note_skill(block.name, block.input)
                    # A step's one line: what it does, its paths cut short (dex.steps).
                    title = step_title(block.name, block.input, output_dir=str(self.task_dir), project=self.task.project)
                    self.task.activity = title
                    self.emit(
                        "tool",
                        id=block.id,
                        name=block.name,
                        title=title,
                        input=_trim_input(block.input),
                        # Carried on the tool event so the UI's status line
                        # updates the moment a tool starts. Without this the
                        # activity only refreshed on a state transition, which
                        # is what made the status look stale.
                        activity=title,
                    )
            return

        if isinstance(message, UserMessage):
            content = message.content if isinstance(message.content, list) else []
            if any(isinstance(block, ToolResultBlock) for block in content):
                # The model reads the result next: its next call starts here.
                self._meter.boundary(time.time(), getattr(message, "parent_tool_use_id", None))
            for block in content:
                if isinstance(block, ToolResultBlock):
                    self._settle_change(block.tool_use_id, ok=not block.is_error)
                    self.emit(
                        "tool_result",
                        id=block.tool_use_id,
                        ok=not block.is_error,
                        output=_flatten(block.content)[:4000],
                    )
            return

        if isinstance(message, RateLimitEvent):
            # How much of a Claude limit is gone. The CLI only says so while a
            # run is in flight, so recording it here is the only way dex learns
            # it at all — the usage watcher decides what to do about it.
            info = message.rate_limit_info
            asyncio.create_task(self._record_limit(dict(info.raw)))
            return

        if isinstance(message, ResultMessage):
            review = self._review_result
            self._review_result = False
            # The agent's own total supersedes the running estimate — except
            # for local models, whose cost and tokens the router counts from
            # the requests themselves.
            if message.total_cost_usd is not None and not opencode.is_local(self.task.model):
                self._settle_usage(message.total_cost_usd)
                self.task.cost_usd = message.total_cost_usd
                self.task.cost_is_estimate = False
                asyncio.create_task(
                    self._store_cost(message.total_cost_usd, estimate=False)
                )
                self.emit("cost", costUsd=message.total_cost_usd, estimate=False)
            # Tokens come from the result rather than the streamed messages:
            # only this payload carries `output_tokens_details`, which is the
            # one place thinking is reported apart from the output it is part of.
            counts = ({} if opencode.is_local(self.task.model)
                      else pricing.tokens(getattr(message, "usage", None)))
            if any(counts.values()):
                self.task.tokens = counts
                asyncio.create_task(self._store_tokens(counts))
            self.task.turns = message.num_turns
            if review:
                # The pre-finish review's turn closes no result of its own:
                # the run's result is the turn before it — its summary — or,
                # when the review started work, the resumed run's. What the
                # review says is activity, not a second ending. An error in
                # the review's own turn is no exception: the check is a safety
                # net bolted on after the work is done, and a safety net that
                # cannot run must not fail the run it was checking — the check
                # is inconclusive, and the run closes on the outcome the work
                # before it earned (`run._verdict`). Said in the activity, so
                # the skipped check is not silent.
                if message.is_error:
                    self.emit("text", text=(
                        "The pre-finish check could not run "
                        f"({(message.result or 'no reason given').strip()[:200]}): "
                        "a safety net does not fail the run — the task closes "
                        "on the outcome the work before it earned."))
                return
            if self.task.is_survey and isinstance(message.structured_output, dict):
                message.result = json.dumps(message.structured_output)
            if self.task.is_survey and self.task.thread_id and message.result:
                # A survey is a means, not an end: nothing it says is useful
                # until the planner has turned it into tasks the operator can
                # choose from. Handing it straight on is what makes the two
                # runs read as one step in the thread.
                asyncio.create_task(self._hand_survey_on(message.result))
            elif (self.task.is_design or self.task.is_chat) and self.task.thread_id and message.result:
                # The design thread is a conversation, so it needs the reply in
                # line. The task panel still holds the whole run; this is the
                # part somebody reading the thread should not have to dig for.
                # A game chat's Chats thread reads the same way in dex.
                asyncio.create_task(
                    self._post_design_reply(self.task.thread_id, message.result)
                )
            # The narrative, then where the work is: a follow-up on a finished
            # task starts from this summary instead of the whole session.
            summary = (message.result or "")[:4000]
            if files := self._summary_files():
                summary = f"{summary.rstrip()}\n\n{files}" if summary.strip() else files
            self.emit(
                "result",
                ok=not message.is_error,
                durationMs=message.duration_ms,
                turns=message.num_turns,
                costUsd=message.total_cost_usd,
                summary=summary,
                # The files it mentions that exist, for the panel to link (dex.summary_links).
                links=self._summary_links(summary),
            )
            if message.is_error:
                result = message.result or "agent reported an error"
                if is_usage_limit_error(result):
                    self._pause_for_limit(result)
                else:
                    self._fail(result)


def _flatten(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def _trim_input(data: dict[str, Any], limit: int = 600) -> dict[str, Any]:
    """Tool inputs can hold whole files; the UI only needs a preview."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        text = value if isinstance(value, str) else repr(value)
        out[key] = text if len(text) <= limit else text[:limit] + f"… (+{len(text) - limit} chars)"
    return out



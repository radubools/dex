"""A run that ends cleanly having written nothing is done, not failed.

This file used to say the opposite: eight tasks in one batch had ended their
turns to wait for a sibling's file, and the empty package was how that showed
— failing it kept the session so the wait could be picked back up. But a task
can also be asked only a question — "how many flat sides does this character
have?" — and answering it writes no files at all. Failing every empty package
made those come out red as if asking had broken something, so an empty package
is no longer a failure: writing nothing can be the result.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dex.bus import EventBus
from dex.models import Task, TaskState
from dex.runner import TaskRunner
from dex.store import SettingsStore, TaskStore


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


def agent_that(write) -> type:
    """A client that writes while the run is open, as a real agent would."""

    class WritingClient(QuietClient):
        async def query(self, prompt):
            write()

    return WritingClient


@pytest.fixture
async def run_task(config, db, monkeypatch):
    bus = EventBus(db)
    store = TaskStore(db)

    async def go(task: Task, client: type = QuietClient) -> Task:
        monkeypatch.setattr("dex.runner.ClaudeSDKClient", client, raising=False)
        await store.create(task)
        await TaskRunner(task, config, bus, store, SettingsStore(db)).run()
        return task

    try:
        yield go
    finally:
        await bus.stop()


def package_task(**fields) -> Task:
    fields.setdefault("slug", "section-one")
    task = Task(problem="Translate §1", title="§1", **fields)
    task.project = "algorithms"
    return task


def package_of(config, name: str = "section-one") -> Path:
    return config.assets_dir / "algorithms" / name


# ------------------------------------------------------------ nothing at all


async def test_a_task_that_wrote_nothing_succeeds(run_task):
    """A task may be asked only a question, and answering it is a result."""
    task = await run_task(package_task())

    assert task.state is TaskState.SUCCEEDED
    assert task.error is None


async def test_a_task_that_wrote_an_artifact_succeeds(run_task, config):
    package = package_of(config)

    def write():
        package.mkdir(parents=True, exist_ok=True)
        (package / "notes.md").write_text("# §1\n", encoding="utf-8")

    task = await run_task(package_task(), agent_that(write))

    assert task.state is TaskState.SUCCEEDED
    assert task.error is None


async def test_a_project_wide_sweep_is_not_judged_on_a_package(run_task, config):
    """It edits packages that are already there and has none of its own."""
    (config.assets_dir / "algorithms").mkdir(parents=True, exist_ok=True)

    task = await run_task(package_task(scope="project"))

    assert task.state is TaskState.SUCCEEDED


# ------------------------------------------------------- a question answered


async def _parent_with_notes(db, delivered: bool) -> Task:
    """A finished attempt someone typed into, and whether its notes went out."""
    from dex.store import TaskMessageStore

    parent = package_task(slug="boss")
    parent.state = TaskState.SUCCEEDED
    await TaskStore(db).create(parent)
    messages = TaskMessageStore(db)
    await messages.add(parent.id, "How many flat sides does this character have?")
    if delivered:
        await messages.take(parent.id)
    return parent


def _old_package(config, name: str) -> Path:
    package = package_of(config, name)
    package.mkdir(parents=True)
    model = package / "boss.glb"
    model.write_bytes(b"glTF")
    return package


async def test_a_follow_up_that_only_answers_a_question_succeeds(run_task, config, db):
    """A note to a finished task is as often a question as a change.

    "How many flat sides does this character have?" was answered in full and
    used to come out red, as if asking had broken something.
    """
    _old_package(config, "boss")
    parent = await _parent_with_notes(db, delivered=True)

    task = package_task(slug="boss-2")
    task.output_slug = "boss"
    task.parent_id = parent.id
    task.attempt = 2
    task.resumed_from = "sess-1"
    task = await run_task(task)

    assert task.state is TaskState.SUCCEEDED
    assert task.error is None


# ------------------------------------------------------------------- telling
# The runner's behaviour is only half of it: an agent that is never told how
# its turn ends cannot be blamed for parking itself. The brief has to say so,
# and say the same thing the runner does.


def test_the_brief_says_that_ending_the_turn_ends_the_task():
    from dex.prompts import GENERATION_SYSTEM

    assert "Your turn is the task" in GENERATION_SYSTEM
    # Background work holds the run open (runner `_converse`); nothing else wakes it.
    assert "Background work you started (a command run in the background, a subagent) holds the task open" in GENERATION_SYSTEM
    assert "Nothing else wakes you" in GENERATION_SYSTEM
    assert "stop any background command whose result you will not read" in GENERATION_SYSTEM
    assert "wait for it inside this turn" in GENERATION_SYSTEM
    assert "mcp__dex__ask_user" in GENERATION_SYSTEM


def test_the_brief_says_what_ending_a_turn_to_wait_costs():
    """It must say exactly what the runner does, or it is a bluff."""
    from dex.prompts import GENERATION_SYSTEM

    assert "the package stays empty, and the task ends having done nothing" in GENERATION_SYSTEM


def test_the_brief_says_siblings_are_not_a_sequence():
    from dex.prompts import GENERATION_SYSTEM

    assert "Other tasks are not a sequence" in GENERATION_SYSTEM
    assert "queued alongside you is running" in GENERATION_SYSTEM


def test_the_planner_is_told_not_to_plan_a_dependency():
    """The root cause: a plan whose tasks need each other cannot come out."""
    from dex.prompts import planner_prompt

    prompt = planner_prompt("translate this page", ["two-sum"], "algorithms", "# guide")

    assert "Never plan a task that needs another task's output" in prompt
    # Not spanning the line wrap: this template is hard-wrapped.
    assert "way for one task to wait for another" in prompt


def test_the_planner_is_told_a_shared_package_is_the_exception():
    from dex.prompts import planner_prompt

    prompt = planner_prompt("translate this page", ["two-sum"], "algorithms", "# guide")

    assert "the rare exception" in prompt
    assert "the default is not to use it" in prompt
    # And that sharing does not buy them an order to run in.
    assert "A shared `package` does not change this" in prompt

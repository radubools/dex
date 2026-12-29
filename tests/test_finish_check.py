"""The pre-finish review: the turn dex gives a task before its final summary.

A run's turn ends with nothing else holding it open, and before the run closes
the agent is given one more turn — the review — carrying the request, the
follow-ups the run took, the skills the project has on (each with the thread
its work belongs in) and the tasks it started, continued or waits on. It does
what the check shows missed, itself or by starting the task that owns it, and
then ends; a run that started work ends blocked and is resumed to finish
(runner._finish_review, prompts.finish_review_prompt).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from claude_agent_sdk import ResultMessage

from dex.bus import EventBus
from dex.models import Task, TaskState
from dex.queue import TaskManager
from dex.runner import TaskRunner
from dex.store import SettingsStore, TaskMessageStore, ThreadStore


@pytest.fixture
async def manager(config, db):
    bus = EventBus(db)
    await bus.start()
    m = TaskManager(config, bus, db)
    try:
        yield m
    finally:
        await m.graph.stop()
        await bus.stop()


class Client:
    """A stand-in agent: every turn it is given ends at once."""

    def __init__(self):
        self.sent: list[str] = []
        self.results: asyncio.Queue = asyncio.Queue()

    def finish_turn(self):
        self.results.put_nowait(ResultMessage(subtype="result", duration_ms=1, duration_api_ms=1,
                                              is_error=False, num_turns=1, session_id="s"))

    async def interrupt(self):
        self.finish_turn()

    async def query(self, text):
        self.sent.append(text)
        self.finish_turn()

    async def receive_messages(self):
        while True:
            yield await self.results.get()


class SimpleGraph:
    """Enough of a graph for `_finish_review` to get past its guard."""

    class store:
        @staticmethod
        async def of(_task_id: str) -> list[str]:
            return []


def enable_skill(config, name: str, version: str, thread: str, description: str,
                 project: str = "algorithms") -> None:
    """A skill on disk, and the project recording it as on."""
    skill_dir = config.workspace / "skills" / name / version
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "skill.json").write_text(json.dumps(
        {"name": name, "description": description, "thread": thread}))
    project_dir = config.assets_dir / project
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "skills.json").write_text(json.dumps({"skills": {name: version}}))


def result(text: str = "done") -> ResultMessage:
    return ResultMessage(subtype="result", duration_ms=1, duration_api_ms=1,
                         is_error=False, num_turns=1, session_id="s", result=text)


async def test_the_review_turn_comes_before_the_run_closes(manager, db, config):
    task = await manager.submit("tell a story", title="Story", slug="story-x")
    runner = TaskRunner(task, config, manager.bus, manager.tasks, SettingsStore(db))
    runner.graph = manager.graph
    runner._observe = lambda message: None
    client = Client()
    await client.query("opening")

    await asyncio.wait_for(runner._converse(client), timeout=5)

    # The opening turn, then the review: once, and the run closes on it.
    assert len(client.sent) == 2
    review = client.sent[1]
    assert review.startswith("# Pre-finish check")
    assert "tell a story" in review  # the request, restated
    assert "(none — this task has started, continued or waits on nothing)" in review
    assert "(none — the project has no skills on)" in review
    assert runner._finish_checked
    # Asking again gives nothing: the review is once per run.
    assert await runner._finish_review() is None


async def test_the_review_lists_the_skills_with_their_threads_and_the_dependencies(manager, db, config):
    enable_skill(config, "testflight", "abc123", "Releases",
                 "Deploy a game to TestFlight, mandatory as the last step of every task.")
    thread = await ThreadStore(db).create("Releases", "algorithms")
    task = await manager.submit("add a story to the chinese game", title="Story", slug="story-x")
    child = await manager.submit("deploy chinese to TestFlight", title="Deploy chinese",
                                 thread_id=thread.id)
    await manager.graph.store.add(task.id, child.id, "started")

    runner = TaskRunner(task, config, manager.bus, manager.tasks, SettingsStore(db))
    runner.graph = manager.graph
    runner._observe = lambda message: None
    client = Client()
    await client.query("opening")

    await asyncio.wait_for(runner._converse(client), timeout=5)

    review = client.sent[1]
    # The skill, what it is for, and the thread its work belongs in.
    assert "`testflight`" in review
    assert "Deploy a game to TestFlight" in review
    assert "thread: Releases" in review
    # The task the run started, and where it stands.
    assert "Deploy chinese" in review
    assert "queued" in review and "not done yet" in review


async def test_the_review_carries_the_follow_ups_the_run_took(manager, db, config):
    task = await manager.submit("tell a story", title="Story", slug="story-x")
    await TaskMessageStore(db).add(task.id, "and push it to TestFlight when done")
    runner = TaskRunner(task, config, manager.bus, manager.tasks, SettingsStore(db))
    runner.graph = manager.graph
    runner._observe = lambda message: None
    client = Client()
    await client.query("opening")

    await asyncio.wait_for(runner._converse(client), timeout=5)

    review = client.sent[-1]
    assert review.startswith("# Pre-finish check")
    assert "and push it to TestFlight when done" in review


@pytest.mark.parametrize("scope", ["survey", "todos", "ideation", "power"])
async def test_the_scopes_that_start_nothing_get_no_review(config, db, scope):
    bus = EventBus(db)
    task = Task(problem="x", title="x", slug="x", scope=scope)
    runner = TaskRunner(task, config, bus, TaskManager(config, bus, db).tasks, None)
    runner.graph = SimpleGraph()
    assert not runner._finish_review_applies()
    assert await runner._finish_review() is None


async def test_a_power_todo_gets_the_review_and_a_failed_run_does_not(config, db):
    bus = EventBus(db)
    runner = TaskRunner(Task(problem="x", title="x", slug="x", scope="power",
                             options={"todo": {"title": "x"}}),
                        config, bus, TaskManager(config, bus, db).tasks, None)
    runner.graph = SimpleGraph()
    # A power task that is itself a todo carries the task tools: it gets one.
    assert runner._finish_review_applies()
    review = await runner._finish_review()
    assert review and review.startswith("# Pre-finish check")
    # A failed run closes without one.
    runner._finish_checked = False
    runner.task.state = TaskState.FAILED
    assert await runner._finish_review() is None


async def test_a_runner_without_a_graph_gets_no_review(manager, db, config):
    """No task graph, no task tools: nothing to delegate the missed work to."""
    task = await manager.submit("tell a story", title="Story", slug="story-x")
    runner = TaskRunner(task, config, manager.bus, manager.tasks, SettingsStore(db))
    assert runner.graph is None
    assert await runner._finish_review() is None


async def test_the_reviews_turn_emits_no_result_of_its_own(config, db):
    """The run's result is the turn before the review: the review's own result
    event would read as a second ending in the panel, and post a second reply
    in a thread."""
    bus = EventBus(db)
    task = Task(problem="x", title="x", slug="x")
    runner = TaskRunner(task, config, bus, TaskManager(config, bus, db).tasks, None)
    emitted: list[str] = []
    runner.emit = lambda type_, **_data: emitted.append(type_)

    runner._review_result = True
    runner._observe(result())
    assert "result" not in emitted
    assert not runner._review_result  # consumed, whatever the turn did

    runner._observe(result())
    assert "result" in emitted
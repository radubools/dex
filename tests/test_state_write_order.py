"""State writes land in the order the runner made them.

`set_state` persists in the background. The writes used to run side by side, so
a slow first write ("running") could land after a quick second one
("awaiting_input"): the row stayed "running" while the events and the screen
said the task was waiting on the operator. The QA suite caught it in 1-5 of 8
parallel tasks.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from dex.bus import EventBus
from dex.fake_agent import FakeTaskRunner
from dex.models import Task, TaskState
from dex.runner import TaskRunner
from dex.store import SettingsStore, TaskStore


@pytest.fixture
async def runner(config, db):
    bus = EventBus(db)
    await bus.start()
    tasks = TaskStore(db)
    task = Task(problem="p", title="t", slug="t")
    await tasks.create(task)
    try:
        yield TaskRunner(task, config, bus, tasks, SettingsStore(db)), tasks
    finally:
        await bus.stop()


async def test_a_slow_write_does_not_overtake_a_later_one(runner, monkeypatch):
    run, tasks = runner
    real = tasks.set_state
    landed: list[tuple[str, str | None]] = []

    async def set_state(task_id, state, **fields):
        # The first write is the slow one.
        if state is TaskState.RUNNING and not landed:
            await asyncio.sleep(0.2)
        landed.append((state.value, fields.get("activity")))
        return await real(task_id, state, **fields)

    monkeypatch.setattr(tasks, "set_state", set_state)

    run.set_state(TaskState.RUNNING)
    run.task.activity = "waiting for your answer"
    run.set_state(TaskState.AWAITING_INPUT)
    await run.settled()

    # Each write carries the activity it was made with, in the order made.
    assert landed == [("running", None), ("awaiting_input", "waiting for your answer")]
    stored = await tasks.get(run.task.id)
    assert stored.state is TaskState.AWAITING_INPUT
    assert stored.activity == "waiting for your answer"


async def test_a_failed_write_does_not_hold_up_the_next(runner, monkeypatch):
    run, tasks = runner
    real = tasks.set_state

    async def set_state(task_id, state, **fields):
        if state is TaskState.RUNNING:
            raise RuntimeError("database went away")
        return await real(task_id, state, **fields)

    monkeypatch.setattr(tasks, "set_state", set_state)

    run.set_state(TaskState.RUNNING)
    run.set_state(TaskState.AWAITING_INPUT)
    await run.settled()

    assert (await tasks.get(run.task.id)).state is TaskState.AWAITING_INPUT


async def test_the_fake_agents_wait_settles_before_it_parks(config, db, monkeypatch):
    """The fake runner's `wait` step takes the real runner's route to blocked:
    the state writes still in flight (the run's opening "running") land before
    `graph.park` writes "blocked", or one of them puts the row back to running
    after the park. Without the wait the row is left stale -- the task shows as
    running while the graph holds it blocked."""
    bus = EventBus(db)
    await bus.start()
    tasks = TaskStore(db)
    task = Task(problem='Scripted.\n\n```dex-fake\n[{"wait": true}]\n```\n', title="t", slug="t")
    await tasks.create(task)
    run = FakeTaskRunner(task, config, bus, tasks, SettingsStore(db))

    real = tasks.set_state
    landed: list[str] = []

    async def set_state(task_id, state, **fields):
        if state is TaskState.RUNNING:
            await asyncio.sleep(0.2)  # The first write is the slow one.
        result = await real(task_id, state, **fields)
        landed.append(state.value)
        return result

    monkeypatch.setattr(tasks, "set_state", set_state)

    async def park(t, ids):
        # As the real graph.park: its own direct, awaited write of blocked.
        await tasks.set_state(t.id, TaskState.BLOCKED)

    async def unfinished():
        return ["dep-1"]

    monkeypatch.setattr(run, "_unfinished_dependencies", unfinished)
    run.graph = SimpleNamespace(park=park)

    try:
        await run.run()
        await run.settled()  # As the queue does: the state is written in the background.
    finally:
        await bus.stop()

    # Each write lands in the order it was made, so the last one is the park's.
    assert landed == ["running", "blocked"]
    assert (await tasks.get(task.id)).state is TaskState.BLOCKED

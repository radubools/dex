"""State writes land in the order the runner made them.

`set_state` persists in the background. The writes used to run side by side, so
a slow first write ("running") could land after a quick second one
("awaiting_input"): the row stayed "running" while the events and the screen
said the task was waiting on the operator. The QA suite caught it in 1-5 of 8
parallel tasks.
"""

from __future__ import annotations

import asyncio

import pytest

from dex.bus import EventBus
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

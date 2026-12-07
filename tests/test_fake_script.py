"""The fake agent's scripted runs (`dex-fake` blocks): what the QA skill drives dex with,
without spending a token. A parent starts two children, waits blocked, and is woken."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from dex.bus import EventBus
from dex.fake_agent import scripted_steps
from dex.models import TaskState
from dex.queue import TaskManager
from dex.store import SettingsStore, ThreadStore


def script(*steps: dict) -> str:
    return "Scripted.\n\n```dex-fake\n" + json.dumps(list(steps)) + "\n```\n"


@pytest.fixture
async def manager(config, db):
    bus = EventBus(db)
    await bus.start()
    m = TaskManager(replace(config, fake_agent=True), bus, db)

    async def post(thread_id, message):
        pass

    m.post = post
    try:
        yield m
    finally:
        await m.stop()
        await m.graph.stop()
        await bus.stop()


async def until(manager, task_id, *states, timeout=30):
    for _ in range(int(timeout * 10)):
        t = await manager.tasks.get(task_id)
        if t.state in states:
            return t
        await asyncio.sleep(0.1)
    raise AssertionError(f"{task_id} stayed {t.state}, wanted {states}")


def test_a_brief_without_a_block_runs_the_default_script() -> None:
    assert scripted_steps("Make two sum.") is None
    assert scripted_steps(script({"say": "hi"})) == [{"say": "hi"}]
    with pytest.raises(ValueError):
        scripted_steps("```dex-fake\n{\"say\": 1}\n```")


async def test_a_scripted_parent_waits_blocked_for_its_children_and_is_woken(manager, db):
    await ThreadStore(db).create("QA children", "algorithms")
    await manager.set_concurrency(SettingsStore.TASK_CONCURRENCY, 3)
    await manager.start()
    child = script({"write": "out.md", "body": "# child"}, {"sleep": 0.3})
    parent = await manager.submit(script(
        {"say": "starting children"},
        {"start_task": {"title": "Child A", "slug": "qa-child-a", "thread": "QA children", "brief": child}},
        {"start_task": {"title": "Child B", "slug": "qa-child-b", "thread": "QA children", "brief": child}},
        {"wait": True},
        {"write": "summary.md", "body": "# both done"},
    ), title="Parent", slug="qa-parent")
    await until(manager, parent.id, TaskState.BLOCKED)
    await until(manager, parent.id, TaskState.SUCCEEDED, timeout=60)
    assert (manager.config.project_dir("algorithms") / "qa-parent" / "summary.md").read_text() == "# both done"
    kids = [t for t in await manager.tasks.list() if t.slug.startswith("qa-child")]
    assert sorted(t.state.value for t in kids) == ["succeeded", "succeeded"]
    types = [r["type"] for r in await db.pool.fetch(
        "SELECT type FROM events WHERE task_id = $1 ORDER BY seq", parent.id)]
    assert types.count("task_dependency") == 2 and "result" in types


async def test_a_question_parks_and_an_answer_resumes(manager):
    await manager.start()
    t = await manager.submit(script({"ask": "Which?", "options": ["A", "B"]}, {"say": "ok"}), title="Q", slug="qa-q")
    await until(manager, t.id, TaskState.AWAITING_INPUT)
    key = next(iter(manager.live[t.id].pending))
    assert manager.answer(t.id, key, "B")
    await until(manager, t.id, TaskState.SUCCEEDED)


async def test_a_fail_step_fails_the_task(manager):
    await manager.start()
    t = await manager.submit(script({"say": "x"}, {"fail": "on purpose"}), title="F", slug="qa-f")
    done = await until(manager, t.id, TaskState.FAILED)
    assert "on purpose" in (done.error or "")

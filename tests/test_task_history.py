"""A task's whole history, the graph's day window, and a task's subtasks."""

from __future__ import annotations

import json
import time

import pytest

from dex.bus import EventBus
from dex.models import TaskState
from dex.queue import TaskManager
from dex.store import ThreadStore


@pytest.fixture
async def manager(config, db):
    bus = EventBus(db)
    await bus.start()
    m = TaskManager(config, bus, db)

    async def post(thread_id, message):
        pass

    m.post = post
    try:
        yield m
    finally:
        await m.graph.stop()
        await bus.stop()


async def threads(db, project="algorithms"):
    store = ThreadStore(db)
    return {t: (await store.create(t, project)).id for t in ("Story — lessons", "Backgrounds and scenery")}


async def test_history_pages_back_to_the_first_event_and_keeps_only_the_latest_ticks(manager, db):
    task = await manager.submit("long", title="Long")
    bus = manager.bus
    # Written straight to the record: what a long run leaves behind.
    rows = [("text", {"text": f"line {i}"}) for i in range(30)]
    rows += [("cost", {"costUsd": i / 100}) for i in range(50)]
    rows += [("asset", {"path": "p/a.md", "change": "modified"}) for _ in range(5)]
    rows += [("asset", {"path": "p/b.md", "change": "created"})]
    await db.pool.execute("DELETE FROM events WHERE task_id = $1", task.id)
    for kind, data in rows:
        await db.pool.execute(
            "INSERT INTO events (task_id, type, data, project) VALUES ($1, $2, $3, 'algorithms')",
            task.id, kind, json.dumps(data))

    seen, before, pages = [], None, 0
    while True:
        page, more = await bus.task_history(task.id, before_seq=before, limit=7)
        pages += 1
        seen = page + seen
        if not more:
            break
        before = page[0].seq
    assert pages > 1
    assert [e.seq for e in seen] == sorted(e.seq for e in seen)
    texts = [e.data["text"] for e in seen if e.type == "text"]
    assert texts == [f"line {i}" for i in range(30)]
    costs = [e for e in seen if e.type == "cost"]
    assert len(costs) == 1 and costs[0].data["costUsd"] == pytest.approx(0.49)
    assert sorted(e.data["path"] for e in seen if e.type == "asset") == ["p/a.md", "p/b.md"]


async def test_the_graph_window_holds_the_tasks_created_in_it_whatever_their_state(manager, db):
    await threads(db)
    now = time.time()
    old = await manager.submit("old", title="Yesterday")
    new = await manager.submit("new", title="Today")
    done = await manager.submit("done", title="Today, done")
    await manager.tasks.set_state(done.id, TaskState.SUCCEEDED, finished_at=now)
    await db.pool.execute("UPDATE tasks SET created_at = to_timestamp($2) WHERE id = $1", old.id, now - 30 * 3600)

    today = await manager.graph.store.graph("algorithms", since=now - 24 * 3600, until=now + 60)
    assert {n["title"] for n in today["nodes"]} == {"Today", "Today, done"}
    yesterday = await manager.graph.store.graph("algorithms", since=now - 48 * 3600, until=now - 24 * 3600)
    assert {n["title"] for n in yesterday["nodes"]} == {"Yesterday"}
    # Without a window it is still the active graph: the finished one alone is not in it.
    assert "Today, done" not in {n["title"] for n in (await manager.graph.store.graph("algorithms"))["nodes"]}


async def test_the_family_is_every_task_joined_by_attempts_or_starts_at_any_depth(manager, db):
    await threads(db)
    parent = await manager.submit("story", title="Story")
    a = await manager.graph.spawn(parent, thread="Backgrounds", title="Prop A", brief="a")
    b = await manager.graph.spawn(parent, thread="Backgrounds", title="Prop B", brief="b")
    grandchild = await manager.graph.spawn(a, thread="Backgrounds", title="Deeper", brief="c")
    await manager.tasks.set_state(a.id, TaskState.SUCCEEDED, finished_at=1.0)
    await manager.graph.follow_up(parent, a.slug, "bigger")
    a2 = next(t for t in await manager.tasks.list() if t.parent_id == a.id)
    stranger = await manager.submit("other", title="Not family")

    for start in (parent.id, grandchild.id, a2.id, b.id):
        g = await manager.graph.store.family(start)
        assert {n["title"] for n in g["nodes"]} == {"Story", "Prop A", "Prop B", "Deeper"}
        assert len(g["nodes"]) == 5  # Prop A twice: each attempt is its own node
        edges = {(e["from"], e["to"], e["kind"]) for e in g["edges"]}
        assert edges == {
            (parent.id, a.id, "started"), (parent.id, b.id, "started"),
            (a.id, grandchild.id, "started"), (a.id, a2.id, "attempt"),
        }
    assert [n["title"] for n in (await manager.graph.store.family(stranger.id))["nodes"]] == ["Not family"]

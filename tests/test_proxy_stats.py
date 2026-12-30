"""A local model's token stats are read from the model router, not the agent: while a
local task runs, the runner reads what the router counted for its own requests (its
/api/tasks, summed by the X-Task-Id every local request carries) and records it as a
`proxy_stats` event, only when it has moved."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from dex import opencode
from dex import runner as runner_mod
from dex.bus import EventBus
from dex.models import Task
from dex.runner import TaskRunner
from dex.store import SettingsStore, TaskStore

ENTRY = {"id": "splash-qwen4-35b-a3b-q8", "served": "Qwen4-35B-A3B-Q8_0", "url": "http://127.0.0.1:8300/v1"}

ROW = {"model": "Qwen4-35B-A3B-Q8_0", "requests": 2, "errors": 0,
       "tokens_in": 308868, "tokens_cached": 290000, "tokens_out": 900, "tokens_reasoning": 400,
       "prefill_tokens": 10000, "cost_total": 0.0, "total_ms": 0.0, "network_ms": 0.0, "wait_ms": 0.0,
       "load_ms": 0.0, "prefill_ms": 20000.0, "decode_ms": 5000.0,
       "first_at": None, "last_at": None, "context_tokens": 154434}


class Reply:
    """A canned httpx response: a status and a JSON body."""

    def __init__(self, status: int = 200, payload: dict | None = None) -> None:
        self.status_code, self._payload = status, payload or {}

    def json(self) -> dict:
        return self._payload


class Client:
    """Stands in for httpx.AsyncClient: the replies in order, the last one as long as
    it lasts. Records every URL it was asked."""

    def __init__(self, replies: list) -> None:
        self.replies, self.urls = list(replies), []

    async def __aenter__(self) -> "Client":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def get(self, url: str, params: dict | None = None) -> Reply:
        self.urls.append((url, params))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
async def run(config, db):
    bus = EventBus(db)
    await bus.start()
    tasks = TaskStore(db)
    task = Task(problem="p", title="t", slug="t")
    task.model = "oc:local/splash-qwen4-35b-a3b-q8"
    await tasks.create(task)
    runner = TaskRunner(task, config, bus, tasks, SettingsStore(db))
    try:
        yield runner
    finally:
        await bus.stop()


def fake(run, monkeypatch, replies: list) -> Client:
    """The loop's httpx and clock stood in for: fast polls, the entry above, and a
    `client` whose every call is recorded."""
    client = Client(replies)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: client)
    monkeypatch.setattr(runner_mod, "PROXY_STATS_EVERY_S", 0.01)
    monkeypatch.setattr(opencode, "_local", lambda _id: ENTRY)
    return client


async def poll(run, monkeypatch, replies: list, want: int = 1):
    """Run the loop until it has emitted `want` events or it ends: the events, the
    client that answered, and the task (still running unless the loop ended it)."""
    client = fake(run, monkeypatch, replies)
    sent: list = []
    monkeypatch.setattr(run, "emit", lambda kind, **data: sent.append((kind, data)))
    task = asyncio.create_task(run._proxy_stats_loop())
    for _ in range(100):
        if len(sent) >= want or task.done():
            break
        await asyncio.sleep(0.01)
    return sent, client, task


async def test_a_local_tasks_token_stats_come_from_the_router(run, monkeypatch):
    sent, client, task = await poll(run, monkeypatch, [Reply(payload={"tasks": {run.task.id: [ROW]}})])
    try:
        assert [kind for kind, _ in sent] == ["proxy_stats"]
        data = sent[0][1]
        assert data["contextTokens"] == 154434          # the latest request's prompt, the router's count
        assert (data["inTokens"], data["cachedTokens"], data["outTokens"]) == (308868, 290000, 900)
        assert (data["prefillTokens"], data["prefillMs"], data["decodeMs"]) == (10000, 20000.0, 5000.0)
        assert data["requests"] == 2
        assert client.urls[0] == (f"http://127.0.0.1:8300/api/tasks", {"ids": run.task.id})
    finally:
        task.cancel()


async def test_only_a_reading_that_moved_is_recorded(run, monkeypatch):
    # The same reply as long as it lasts: one event, however many polls come after it.
    sent, _client, task = await poll(run, monkeypatch, [Reply(payload={"tasks": {run.task.id: [ROW]}})])
    try:
        await asyncio.sleep(0.1)
        assert len(sent) == 1
    finally:
        task.cancel()


async def test_a_task_with_no_requests_yet_records_nothing(run, monkeypatch):
    empty = {**ROW, "requests": 0}
    sent, _client, task = await poll(run, monkeypatch, [Reply(payload={"tasks": {run.task.id: [empty]}})],
                                     want=2)
    try:
        assert sent == []
    finally:
        task.cancel()


async def test_an_old_router_without_the_endpoint_ends_the_poll(run, monkeypatch):
    sent, client, task = await poll(run, monkeypatch, [Reply(status=404)], want=2)
    try:
        assert sent == []
        assert task.done() and len(client.urls) == 1  # it asked once and stopped
    finally:
        task.cancel()


async def test_a_router_that_does_not_answer_is_asked_again(run, monkeypatch):
    sent, _client, task = await poll(run, monkeypatch, [httpx.ConnectError("down"),
                                                        Reply(payload={"tasks": {run.task.id: [ROW]}})])
    try:
        assert [kind for kind, _ in sent] == ["proxy_stats"]
    finally:
        task.cancel()


async def test_a_cloud_tasks_stats_stay_the_agents(run, monkeypatch):
    # No poll for a model the Mac does not serve: the agent's reports are the only ones.
    run.task.model = "claude-sonnet-5"
    sent = []
    monkeypatch.setattr(run, "emit", lambda kind, **data: sent.append(kind))
    run._start_proxy_stats()
    assert run._proxy_stats is None
    await asyncio.sleep(0.05)
    assert sent == []


async def test_the_router_s_spend_lands_in_the_dashboard_rollup(run, db, monkeypatch):
    """The dashboard sums `task_usage`; a local model's spend reaches it from
    the router's readings: what they count, filed by hour and skill, as the
    boxes count it -- input minus cached."""
    row = {**ROW, "cost_total": 0.02}
    sent, _client, task = await poll(run, monkeypatch, [Reply(payload={"tasks": {run.task.id: [row]}})])
    try:
        # The reading moves the task panel's figures, and the rollup gets the spend.
        assert "proxy_stats" in [kind for kind, _ in sent]
        await asyncio.sleep(0.05)   # the filing is a task of its own
        rows = await db.pool.fetch("SELECT * FROM task_usage WHERE task_id = $1", run.task.id)
        assert len(rows) == 1
        r = rows[0]
        assert r["cost_usd"] == pytest.approx(0.02)
        assert r["input_tokens"] == 308868 - 290000
        assert r["cache_read_tokens"] == 290000
        assert r["output_tokens"] == 900
        assert r["thinking_tokens"] == 400
        assert r["inferred"] is False
    finally:
        task.cancel()


async def test_each_reading_files_only_what_it_added(run, db, monkeypatch):
    first = {**ROW, "cost_total": 0.02}
    second = {**ROW, "cost_total": 0.05, "tokens_out": 1500}
    sent, _client, task = await poll(
        run, monkeypatch,
        [Reply(payload={"tasks": {run.task.id: [first]}}),
         Reply(payload={"tasks": {run.task.id: [second]}})], want=4)
    try:
        assert len([k for k, _ in sent if k == "proxy_stats"]) == 2
        await asyncio.sleep(0.05)
        rows = await db.pool.fetch("SELECT * FROM task_usage WHERE task_id = $1", run.task.id)
        # However the hours fall, the sums are the router's own counts.
        assert sum(r["cost_usd"] for r in rows) == pytest.approx(0.05)
        assert sum(r["output_tokens"] for r in rows) == 1500
        assert sum(r["input_tokens"] for r in rows) == 308868 - 290000  # the second read added none
    finally:
        task.cancel()


async def test_a_resumed_task_files_only_what_it_adds(run, db, monkeypatch):
    """The spend before a resume is in the rollup already: the baseline starts
    there, so the rows this run files are only what it adds."""
    row = {**ROW, "cost_total": 0.05}
    await db.pool.execute(
        """INSERT INTO task_usage (task_id, hour, skill, cost_usd, input_tokens, cache_read_tokens,
               cache_write_tokens, output_tokens, thinking_tokens)
           VALUES ($1, now(), '', 0.02, 100, 50, 0, 20, 10)""", run.task.id)
    sent, _client, task = await poll(run, monkeypatch, [Reply(payload={"tasks": {run.task.id: [row]}})])
    try:
        await asyncio.sleep(0.05)
        rows = await db.pool.fetch("SELECT * FROM task_usage WHERE task_id = $1", run.task.id)
        assert sum(r["cost_usd"] for r in rows) == pytest.approx(0.05)   # 0.02 before, 0.03 added
        assert sum(r["output_tokens"] for r in rows) == 900              # 20 before, 880 added
    finally:
        task.cancel()
"""Follow-up notes queued against a task."""

from __future__ import annotations

import asyncio

import pytest

from dex.bus import EventBus
from dex.models import Task, TaskState
from dex.queue import TaskManager
from dex.store import TaskMessageStore


@pytest.fixture
async def manager(config, db):
    bus = EventBus(db)
    await bus.start()
    manager = TaskManager(config, bus, db)
    try:
        yield manager
    finally:
        await bus.stop()


async def test_a_note_is_held_while_the_task_runs(manager, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    await manager.tasks.create(task)
    await manager.tasks.set_state(task.id, TaskState.RUNNING)

    queued = await manager.queue_message(task.id, "also handle duplicates")
    assert queued is not None

    # Nothing starts while the task is still going.
    assert await manager.tasks.list() == [await manager.tasks.get(task.id)]
    assert [m["body"] for m in await TaskMessageStore(db).pending(task.id)] == [
        "also handle duplicates"
    ]


async def test_send_hands_a_message_to_any_running_task_at_once(manager, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    await manager.tasks.create(task)
    task.inbox = asyncio.Queue()
    manager.live[task.id] = task

    message = await manager.send(task.id, "also handle duplicates")

    assert message["delivered"] is True
    assert task.inbox.get_nowait() == "also handle duplicates"
    assert await TaskMessageStore(db).pending(task.id) == []


async def test_send_to_a_paused_task_continues_it_now(manager, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    await manager.tasks.create(task)
    await manager.tasks.set_state(task.id, TaskState.PAUSED)

    await manager.send(task.id, "also handle duplicates")

    assert (await manager.tasks.get(task.id)).state is TaskState.CANCELLED
    follow_up = next(t for t in await manager.tasks.list() if t.parent_id == task.id)
    assert "also handle duplicates" in follow_up.problem


async def test_send_holds_a_message_for_a_task_with_no_run_yet(manager, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    await manager.tasks.create(task)

    await manager.send(task.id, "also handle duplicates")

    assert [m["body"] for m in await TaskMessageStore(db).pending(task.id)] == ["also handle duplicates"]


async def test_a_run_takes_what_was_held_for_it_when_it_starts(config, db):
    from claude_agent_sdk import ResultMessage

    from dex.runner import TaskRunner, chat_interjection

    class Client:
        def __init__(self):
            self.sent = []
            self.results = asyncio.Queue()

        def finish_turn(self):
            self.results.put_nowait(ResultMessage(subtype="result", duration_ms=1, duration_api_ms=1,
                                                  is_error=False, num_turns=1, session_id="s"))

        async def interrupt(self):
            self.finish_turn()

        async def query(self, text):
            self.sent.append(text)
            if len(self.sent) > 1:  # the opening turn is under way until it is interrupted
                self.finish_turn()

        async def receive_messages(self):
            while True:
                yield await self.results.get()

    bus = EventBus(db)
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = TaskRunner(task, config, bus, TaskManager(config, bus, db).tasks, None)
    await runner.store.create(task)
    await TaskMessageStore(db).add(task.id, "one", {"e2e": False})
    await TaskMessageStore(db).add(task.id, "two")
    runner._observe = lambda message: None
    client = Client()
    await client.query("opening")

    await asyncio.wait_for(runner._converse(client), timeout=3)

    assert client.sent == ["opening", chat_interjection("one\n\ntwo", chat=False)]
    assert task.options["e2e"] is False
    assert await TaskMessageStore(db).pending(task.id) == []


async def test_delivery_starts_a_follow_up_attempt_when_the_task_stops(manager, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    await manager.tasks.create(task)
    await manager.tasks.set_state(task.id, TaskState.RUNNING)
    await manager.queue_message(task.id, "also handle duplicates")
    await manager.queue_message(task.id, "and add a benchmark")

    await manager.tasks.set_state(task.id, TaskState.SUCCEEDED)
    started = await manager.deliver_messages(task.id)

    assert started is not None
    assert started.attempt == 2
    assert started.parent_id == task.id
    # The follow-up continues the same package.
    assert started.output_slug == "two-sum"
    assert "also handle duplicates" in started.problem
    assert "and add a benchmark" in started.problem
    # Delivered notes are not delivered twice.
    assert await TaskMessageStore(db).pending(task.id) == []
    assert await manager.deliver_messages(task.id) is None


async def test_a_note_on_an_already_finished_task_is_delivered_at_once(manager, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    await manager.tasks.create(task)
    await manager.tasks.set_state(task.id, TaskState.SUCCEEDED)

    await manager.queue_message(task.id, "add an animation")
    await asyncio.sleep(0)

    follow_ups = [t for t in await manager.tasks.list() if t.attempt == 2]
    assert len(follow_ups) == 1
    assert "add an animation" in follow_ups[0].problem


async def test_messages_for_an_unknown_task_are_refused(manager):
    assert await manager.queue_message("nope", "hello") is None


async def test_a_note_for_a_live_run_is_flagged_for_its_next_step_not_a_new_attempt(manager, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    await manager.tasks.create(task)
    await manager.tasks.set_state(task.id, TaskState.RUNNING)
    task.inbox = asyncio.Queue()
    manager.live[task.id] = task

    await manager.queue_message(task.id, "also handle duplicates")

    # Not into the inbox, which would cut the turn under way short: the run
    # takes it at its next step.
    assert task.notes_waiting and task.inbox.empty()
    assert [m["body"] for m in await TaskMessageStore(db).pending(task.id)] == ["also handle duplicates"]
    assert [t.id for t in await manager.tasks.list()] == [task.id]


def _runner(config, db, task):
    from dex.runner import TaskRunner

    runner = TaskRunner(task, config, EventBus(db), TaskManager(config, EventBus(db), db).tasks, None)
    runner._observe = lambda message: None
    return runner


async def test_the_next_tool_call_gives_way_to_a_note_queued_while_it_works(config, db):
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    from dex.runner import note_between_steps

    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    await runner.store.create(task)
    task.inbox = asyncio.Queue()

    async def allow(*_args):
        return PermissionResultAllow()

    decide = runner._with_diffs(allow)
    ctx = type("Ctx", (), {"tool_use_id": "t1"})()
    assert isinstance(await decide("Read", {"file_path": "x"}, ctx), PermissionResultAllow)

    await TaskMessageStore(db).add(task.id, "make it blue", {"e2e": False})
    task.notes_waiting = True
    refused = await decide("Read", {"file_path": "x"}, ctx)
    assert isinstance(refused, PermissionResultDeny)
    assert refused.message == note_between_steps(["make it blue"], call=True)
    assert task.options["e2e"] is False and await TaskMessageStore(db).pending(task.id) == []
    # Taken once: the call after it runs.
    assert isinstance(await decide("Read", {"file_path": "x"}, ctx), PermissionResultAllow)


async def test_a_note_that_misses_every_call_is_the_runs_next_turn(config, db):
    from claude_agent_sdk import ResultMessage

    from dex.runner import note_between_steps

    class Client:
        def __init__(self):
            self.sent, self.interrupts = [], 0
            self.results = asyncio.Queue()

        async def query(self, text):
            self.sent.append(text)
            asyncio.get_running_loop().call_later(0.05, self.results.put_nowait, ResultMessage(
                subtype="result", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s"))

        async def interrupt(self):
            self.interrupts += 1

        async def receive_messages(self):
            while True:
                yield await self.results.get()

    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    await runner.store.create(task)
    client = Client()
    await client.query("opening")
    run = asyncio.create_task(runner._converse(client))
    await asyncio.sleep(0.01)
    await TaskMessageStore(db).add(task.id, "make it blue")
    task.notes_waiting = True

    await asyncio.wait_for(run, timeout=3)

    # The opening turn was not cut short; the note followed it in the same run.
    assert client.interrupts == 0
    assert client.sent == ["opening", note_between_steps(["make it blue"], call=False)]
    assert await TaskMessageStore(db).pending(task.id) == [] and not task.notes_waiting


async def test_on_claude_a_note_follows_the_call_that_ran_instead_of_refusing_the_next(config, db):
    """Claude runs hooks: a note is added after a call as `additionalContext`,
    and the permission gate lets every call through."""
    from claude_agent_sdk import PermissionResultAllow

    from dex.runner import note_between_steps

    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    await runner.store.create(task)
    task.inbox = asyncio.Queue()
    runner._native_hooks = True

    async def allow(*_args):
        return PermissionResultAllow()

    decide = runner._with_diffs(allow)
    ctx = type("Ctx", (), {"tool_use_id": "t1"})()
    after = runner._hooks()["PostToolUse"][0].hooks[0]

    await TaskMessageStore(db).add(task.id, "make it blue", {"e2e": False})
    task.notes_waiting = True
    # The call is not refused for it...
    assert isinstance(await decide("Read", {"file_path": "x"}, ctx), PermissionResultAllow)
    # ...the note comes with what the call returned.
    out = await after({}, "t1", None)
    assert out["hookSpecificOutput"]["additionalContext"] == note_between_steps(["make it blue"], call=False)
    assert task.options["e2e"] is False and await TaskMessageStore(db).pending(task.id) == []
    assert await after({}, "t2", None) == {}


async def test_on_claude_a_parked_task_has_its_next_call_denied_and_its_turn_ended(config, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    await runner.store.create(task)
    runner._native_hooks = True
    before = runner._hooks()["PreToolUse"][0].hooks[0]

    assert await before({}, "t1", None) == {}
    runner._park_on = ["other"]
    out = await before({}, "t2", None)
    assert out["continue_"] is False
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert runner._park_cut  # `_converse` ends the run as blocked on its result


def test_only_claude_runs_get_hooks(config, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    assert runner._on_claude("claude-opus-5-5")
    assert not runner._on_claude("oc:qwen3.8-flash")
    assert not runner._on_claude("codex:gpt-5.6-sol#medium")


def _result():
    from claude_agent_sdk import ResultMessage
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="s")


def _started(task_id, task_type="local_bash"):
    from claude_agent_sdk import TaskStartedMessage
    return TaskStartedMessage(subtype="task_started", data={}, task_id=task_id, description="sleep 1",
                              uuid="u", session_id="s", task_type=task_type)


def _notified(task_id):
    from claude_agent_sdk import TaskNotificationMessage
    return TaskNotificationMessage(subtype="task_notification", data={}, task_id=task_id, status="completed",
                                   output_file="", summary="sleep 1 finished", uuid="u", session_id="s")


class _Scripted:
    """Hands out messages from a queue the test fills, as the CLI's stream."""

    def __init__(self):
        self.messages, self.sent, self.interrupts, self.closed = asyncio.Queue(), [], 0, False

    async def query(self, text):
        self.sent.append(text)

    async def interrupt(self):
        self.interrupts += 1

    async def receive_messages(self):
        try:
            while True:
                yield await self.messages.get()
        finally:
            self.closed = True


async def test_a_run_stays_open_for_background_work_and_its_wake_up_turn(config, db):
    """A turn that ends with a background job running does not end the run: the
    harness's own turn when the job finishes is read, then the run ends."""
    from claude_agent_sdk import AssistantMessage, TextBlock

    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    await runner.store.create(task)
    client = _Scripted()
    run = asyncio.create_task(runner._converse(client))
    client.messages.put_nowait(_started("b1"))
    client.messages.put_nowait(_result())  # the turn ends; the job runs on
    await asyncio.sleep(0.05)
    assert not run.done() and "waiting on background work" in (task.activity or "")
    assert runner._background == {"b1": "sleep 1"}
    # The job ends and the harness starts a turn of its own.
    client.messages.put_nowait(_notified("b1"))
    client.messages.put_nowait(AssistantMessage(content=[TextBlock(text="It printed done.")], model="m"))
    await asyncio.sleep(0.05)
    assert not run.done()  # the woken turn is under way
    client.messages.put_nowait(_result())
    await asyncio.wait_for(run, timeout=3)
    assert runner._background == {} and client.closed and client.interrupts == 0


async def test_a_message_while_waiting_on_background_work_does_not_interrupt(config, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    await runner.store.create(task)
    client = _Scripted()
    run = asyncio.create_task(runner._converse(client))
    client.messages.put_nowait(_started("b1"))
    client.messages.put_nowait(_result())
    await asyncio.sleep(0.05)
    task.inbox.put_nowait("make it blue")
    await asyncio.sleep(0.05)
    assert client.interrupts == 0 and len(client.sent) == 1  # no turn to stop: the message is the next turn
    client.messages.put_nowait(_notified("b1"))
    client.messages.put_nowait(_result())  # the message's turn
    await asyncio.wait_for(run, timeout=3)


async def test_waiting_on_background_work_gives_up_at_the_cap(config, db, monkeypatch):
    import dex.runner as runner_module

    monkeypatch.setattr(runner_module, "BACKGROUND_SHELL_WAIT_S", 0.1)
    monkeypatch.setattr(runner_module, "BACKGROUND_WAIT_S", 60)
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    await runner.store.create(task)
    said = []
    runner.emit = lambda kind, **data: said.append(data.get("text") or "")
    client = _Scripted()
    run = asyncio.create_task(runner._converse(client))
    client.messages.put_nowait(_started("b1"))  # a command, not an agent: the short cap
    client.messages.put_nowait(_result())
    await asyncio.wait_for(run, timeout=3)
    assert any("Stopped waiting for background work" in s for s in said)


def test_the_client_count_of_background_work_wins(config, db):
    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    runner = _runner(config, db, task)
    runner._background = {"x": "stale"}

    class OC:
        def pending_background(self):
            return {"sh1": "npm run build"}

        def background_agents(self):
            return False

    import dex.runner as runner_module

    assert runner._background_jobs(OC()) == {"sh1": "npm run build"}
    assert runner._background_cap(OC()) == runner_module.BACKGROUND_SHELL_WAIT_S

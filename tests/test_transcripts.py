"""A task's context size from its session transcript (`dex.transcripts`).

Tasks from before `tasks.context_tokens` existed showed turns and no context
size; the startup backfill gives them their last main-agent call's figure.
"""

from __future__ import annotations

import json

from dex import transcripts
from dex.models import Task, TaskState
from dex.store import TaskStore


def call(input_tokens=0, cache_read=0, cache_write=0, output=0, **record):
    return {
        "type": "assistant",
        "message": {"usage": {
            "input_tokens": input_tokens, "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write, "output_tokens": output,
        }},
        **record,
    }


def write(path, *records, raw=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw + b"".join(json.dumps(r).encode() + b"\n" for r in records))
    return path


def test_the_last_main_agent_call_is_the_context_size(tmp_path):
    path = write(
        tmp_path / "p" / "s.jsonl",
        call(input_tokens=10, cache_read=500),
        {"type": "user", "message": {"content": "a tool result"}},
        call(input_tokens=2, cache_read=99_790, cache_write=710, output=166),
        # A subagent's call has a window of its own.
        call(input_tokens=50_000, isSidechain=True),
        # A synthetic message the CLI records for an API error reports zeros.
        call(),
        raw=b'{"type": "assist',  # a torn line
    )
    assert transcripts.last_context_tokens(path) == 100_668


def test_a_call_before_a_large_tail_is_still_found(tmp_path, monkeypatch):
    monkeypatch.setattr(transcripts, "TAIL_BYTES", 64)
    path = write(tmp_path / "p" / "s.jsonl", call(input_tokens=1001),
                 {"type": "user", "message": {"content": "x" * 500}})
    assert transcripts.last_context_tokens(path) == 1001


def test_no_transcript_or_no_call_is_zero(tmp_path):
    assert transcripts.last_context_tokens(tmp_path / "missing.jsonl") == 0
    assert transcripts.last_context_tokens(write(tmp_path / "p" / "e.jsonl", {"type": "user"})) == 0
    assert transcripts.context_for(["s"], tmp_path / "nowhere") == {}


async def test_the_backfill_fills_only_tasks_without_a_figure(db, tmp_path):
    store = TaskStore(db)
    root = tmp_path / "projects"
    tasks = {}
    for name in ("old", "measured", "running", "no-transcript"):
        task = Task(problem="p", title=name, slug=name)
        await store.create(task)
        await store.set_session(task.id, f"session-{name}")
        write(root / "-some-cwd" / f"session-{name}.jsonl", call(input_tokens=1000))
        tasks[name] = task
    (root / "-some-cwd" / "session-no-transcript.jsonl").unlink()
    await store.set_state(tasks["old"].id, TaskState.SUCCEEDED)
    await store.set_state(tasks["measured"].id, TaskState.SUCCEEDED)
    await store.set_context_tokens(tasks["measured"].id, 42)
    # A running task writes its own on its next call.
    await store.set_state(tasks["running"].id, TaskState.RUNNING)
    await store.set_state(tasks["no-transcript"].id, TaskState.FAILED)

    assert await transcripts.backfill(store, root) == 1

    sizes = {name: (await store.get(t.id)).context_tokens for name, t in tasks.items()}
    # `no-transcript` is marked zero: the walk found nothing and will not be
    # paid for again. The panel shows nothing for a zero, as for a null.
    assert sizes == {"old": 1000, "measured": 42, "running": None, "no-transcript": 0}
    # Once filled or marked, there is nothing left to do.
    assert await transcripts.backfill(store, root) == 0


async def test_a_missed_transcript_is_not_walked_for_again(db, tmp_path, monkeypatch):
    """A finished task's transcript is written during its session: once the
    walk has looked and found nothing, later startups skip the walk entirely."""
    store = TaskStore(db)
    root = tmp_path / "projects"
    task = Task(problem="p", title="gone", slug="gone", model="claude-sonnet-4-5")
    await store.create(task)
    await store.set_session(task.id, "session-gone")
    await store.set_state(task.id, TaskState.FAILED)
    # No transcript anywhere for it.

    walks: list[list[str]] = []
    real = transcripts.context_for

    def counting_context_for(sessions, root):
        walks.append(sessions)
        return real(sessions, root)

    monkeypatch.setattr(transcripts, "context_for", counting_context_for)

    assert await transcripts.backfill(store, root) == 0
    assert walks == [["session-gone"]]
    assert (await store.get(task.id)).context_tokens == 0

    # The mark keeps the task out of the next pass: no second walk at all.
    assert await transcripts.backfill(store, root) == 0
    assert len(walks) == 1


async def test_a_marked_task_resumed_gets_its_real_figure(db, tmp_path):
    """The zero is only the backfill giving up: a resumed run's own first call
    writes over it, as the runner always does."""
    store = TaskStore(db)
    root = tmp_path / "projects"
    task = Task(problem="p", title="resumed", slug="resumed", model="claude-sonnet-4-5")
    await store.create(task)
    await store.set_session(task.id, "session-resumed")
    await store.set_state(task.id, TaskState.FAILED)
    assert await transcripts.backfill(store, root) == 0
    assert (await store.get(task.id)).context_tokens == 0

    await store.set_context_tokens(task.id, 55_000)
    assert (await store.get(task.id)).context_tokens == 55_000


async def test_the_backfill_skips_providers_that_write_no_transcript(db, tmp_path):
    """OpenCode, Antigravity and Codex sessions have no Claude transcript, so
    their tasks are never looked up -- even where a file with the session's id
    happens to be there, the walk of the projects tree is not paid for them."""
    store = TaskStore(db)
    root = tmp_path / "projects"
    tasks = {}
    for name, model in (("opencode", "oc:grok-code"), ("antigravity", "agy:gemini-3-pro"),
                        ("codex", "codex:gpt-5-codex"), ("local", "oc:local/llama"),
                        ("claude", "claude-sonnet-4-5")):
        task = Task(problem="p", title=name, slug=name, model=model)
        await store.create(task)
        await store.set_session(task.id, f"session-{name}")
        # A transcript for every one of them: only the provider decides.
        write(root / "-some-cwd" / f"session-{name}.jsonl", call(input_tokens=1000))
        tasks[name] = task
        await store.set_state(task.id, TaskState.FAILED)

    assert await transcripts.backfill(store, root) == 1

    sizes = {name: (await store.get(t.id)).context_tokens for name, t in tasks.items()}
    assert sizes == {"opencode": None, "antigravity": None, "codex": None,
                     "local": None, "claude": 1000}

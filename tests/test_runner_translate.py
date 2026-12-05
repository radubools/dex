"""The runner's message translation.

These paths only ever ran against a live agent, so a missing import or a bad
attribute stayed invisible until a real task hit it. The fake agent emits
events directly and never produces an AssistantMessage, so it does not cover
them either — hence this.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)

from dex import pricing, skills
from dex.bus import EventBus
from dex.models import Task
from dex.runner import TaskRunner
from dex.store import SettingsStore, TaskStore


@pytest.fixture
async def runner(config, db):
    bus = EventBus(db)
    await bus.start()
    tasks = TaskStore(db)
    task = Task(problem="p", title="t", slug="t")
    task.model = "claude-opus-5"
    await tasks.create(task)
    runner = TaskRunner(task, config, bus, tasks, SettingsStore(db))
    try:
        yield runner, bus
    finally:
        await bus.stop()


def usage(**fields):
    return {"input_tokens": 0, "output_tokens": 0, **fields}


async def test_assistant_usage_accrues_a_cost_estimate(runner, db):
    run, bus = runner
    message = AssistantMessage(
        content=[TextBlock(text="hello")],
        model="claude-opus-5",
        usage=usage(output_tokens=1_000_000),
    )
    run._translate(message)
    await asyncio.sleep(0.3)

    # 1M output tokens on Opus 5 is $25 at list price.
    assert run.task.cost_usd == pytest.approx(25.0)
    assert run.task.cost_is_estimate is True

    events = [e for e in await bus.history() if e.type == "cost"]
    assert events and events[-1].data["estimate"] is True


async def test_usage_accumulates_across_messages(runner):
    run, _ = runner
    for _ in range(3):
        run._translate(
            AssistantMessage(content=[], model="claude-opus-5", usage=usage(output_tokens=100_000))
        )
    await asyncio.sleep(0.2)
    assert run.task.cost_usd == pytest.approx(7.5)


async def test_a_result_replaces_the_estimate_with_the_reported_total(runner, db):
    run, bus = runner
    run._translate(
        AssistantMessage(content=[], model="claude-opus-5", usage=usage(output_tokens=1_000_000))
    )
    run._translate(
        ResultMessage(
            subtype="success", duration_ms=1000, duration_api_ms=900, is_error=False,
            num_turns=4, session_id="s", total_cost_usd=1.25, result="done",
        )
    )
    await asyncio.sleep(0.3)

    assert run.task.cost_usd == pytest.approx(1.25)
    assert run.task.cost_is_estimate is False
    stored = await TaskStore(db).get(run.task.id)
    assert stored.cost_usd == pytest.approx(1.25)


async def test_messages_without_usage_are_harmless(runner):
    run, _ = runner
    run._translate(AssistantMessage(content=[], model="claude-opus-5", usage=None))
    await asyncio.sleep(0.1)
    assert run.task.cost_usd in (None, 0.0)
    assert run.task.context_tokens is None


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, 0),
        ({"input_tokens": 1000}, 1000),
        ({"input_tokens": 1, "cache_read_input_tokens": 600, "cache_creation_input_tokens": 300,
          "output_tokens": 100}, 1001),
        # Thinking is part of the output, not added to it.
        ({"input_tokens": 10, "output_tokens": 100, "output_tokens_details": {"thinking_tokens": 80}}, 110),
    ],
)
def test_the_context_size_adds_input_both_caches_and_output(fields, expected):
    assert pricing.context_tokens(pricing.tokens(usage(**fields))) == expected
    assert pricing.context_tokens(None) == 0


async def test_the_context_size_is_the_latest_call_not_a_total(runner, db):
    run, bus = runner
    run._translate(AssistantMessage(
        content=[], model="claude-opus-5", message_id="m1",
        usage=usage(input_tokens=5, cache_read_input_tokens=9_000, output_tokens=200)))
    # The SDK repeats a message once per content block; that is the same call.
    run._translate(AssistantMessage(
        content=[], model="claude-opus-5", message_id="m1",
        usage=usage(input_tokens=5, cache_read_input_tokens=9_000, output_tokens=200)))
    await asyncio.sleep(0.2)
    assert run.task.context_tokens == 9_205

    run._translate(AssistantMessage(
        content=[], model="claude-opus-5", message_id="m2",
        usage=usage(input_tokens=3, cache_read_input_tokens=9_205, cache_creation_input_tokens=1_000,
                    output_tokens=50)))
    await asyncio.sleep(0.3)
    assert run.task.context_tokens == 10_258

    events = [e for e in await bus.history() if e.type == "cost"]
    assert [e.data["contextTokens"] for e in events] == [9_205, 10_258]
    # Kept with the task, so a finished one still shows its last call.
    assert (await TaskStore(db).get(run.task.id)).context_tokens == 10_258
    assert run.task.to_json(run.config.assets_dir)["contextTokens"] == 10_258


async def test_a_subagent_call_does_not_move_the_context_size(runner):
    run, _ = runner
    run._translate(AssistantMessage(content=[], model="claude-opus-5", message_id="m1",
                                    usage=usage(input_tokens=4_000)))
    run._translate(AssistantMessage(content=[], model="claude-opus-5", message_id="s1",
                                    parent_tool_use_id="tool-1", usage=usage(input_tokens=90_000)))
    await asyncio.sleep(0.2)
    assert run.task.context_tokens == 4_000


async def test_the_result_leaves_the_context_size_alone(runner):
    run, _ = runner
    run._translate(AssistantMessage(content=[], model="claude-opus-5", message_id="m1",
                                    usage=usage(input_tokens=4_000)))
    # The result's usage is the whole run's, summed over every call.
    run._translate(ResultMessage(
        subtype="success", duration_ms=1000, duration_api_ms=900, is_error=False, num_turns=4,
        session_id="s", total_cost_usd=1.25, result="done", usage=usage(input_tokens=50_000)))
    await asyncio.sleep(0.2)
    assert run.task.context_tokens == 4_000


async def test_tool_use_emits_a_tool_event_carrying_the_activity(runner):
    run, bus = runner
    run._translate(
        AssistantMessage(
            content=[ToolUseBlock(id="t1", name="Bash", input={"description": "run tests"})],
            model="claude-opus-5",
            usage=None,
        )
    )
    await asyncio.sleep(0.2)

    tools = [e for e in await bus.history() if e.type == "tool"]
    assert tools[-1].data["activity"] == "run tests"
    assert run.task.activity == "run tests"


def stream(run, uuid, event):
    run._translate(StreamEvent(uuid=uuid, session_id="s", event=event))


async def test_thinking_that_never_streamed_is_still_shown(runner):
    """A high-effort run spends minutes here, and it was all being dropped.

    The CLI omits thinking from the stream unless a display is asked for, so
    `_translate_delta` saw no deltas and the AssistantMessage handler skipped
    the finished block as a duplicate. The result was a task that looked idle
    for two minutes with nothing in the panel.
    """
    run, bus = runner
    run._translate(
        AssistantMessage(
            content=[ThinkingBlock(thinking="weighing the approach", signature="x")],
            model="claude-opus-5",
            usage=None,
        )
    )
    await asyncio.sleep(0.2)

    thinking = [e for e in await bus.history()
                if e.type == "thinking" and e.task_id == run.task.id]
    assert [e.data["text"] for e in thinking] == ["weighing the approach"]


async def test_streamed_thinking_is_not_repeated_as_a_whole_block(runner):
    """When deltas do arrive, the finished block must not double them up."""
    run, bus = runner
    stream(run, "u1", {"type": "content_block_start", "index": 0,
                       "content_block": {"type": "thinking"}})
    for piece in ("weighing ", "the ", "approach"):
        stream(run, "u1", {"type": "content_block_delta", "index": 0,
                           "delta": {"type": "thinking_delta", "thinking": piece}})
    stream(run, "u1", {"type": "content_block_stop", "index": 0})
    run._translate(
        AssistantMessage(
            content=[ThinkingBlock(thinking="weighing the approach", signature="x")],
            model="claude-opus-5",
            usage=None,
        )
    )
    await asyncio.sleep(0.2)

    history = [e for e in await bus.history() if e.task_id == run.task.id]
    deltas = [e for e in history if e.type == "thinking_delta"]
    assert "".join(e.data["delta"] for e in deltas) == "weighing the approach"
    # The completed block adds nothing: the UI already has every word.
    assert [e for e in history if e.type == "thinking"] == []


async def test_a_block_that_has_not_closed_yet_is_still_not_repeated(runner):
    """The duplicate every task showed in the panel.

    The SDK yields the AssistantMessage before the block's trailing
    `content_block_stop`. The first version banked the streamed text at the
    stop and compared against it here, so the comparison ran against a set that
    did not have the text yet and every thinking block was rendered twice —
    once streamed, once whole, with identical content.
    """
    run, bus = runner
    stream(run, "u1", {"type": "content_block_start", "index": 0,
                       "content_block": {"type": "thinking"}})
    for piece in ("weighing ", "the ", "approach"):
        stream(run, "u1", {"type": "content_block_delta", "index": 0,
                           "delta": {"type": "thinking_delta", "thinking": piece}})
    # No content_block_stop: the message lands first, exactly as it does live.
    run._translate(
        AssistantMessage(
            content=[ThinkingBlock(thinking="weighing the approach", signature="x")],
            model="claude-opus-5",
            usage=None,
        )
    )
    stream(run, "u1", {"type": "content_block_stop", "index": 0})
    await asyncio.sleep(0.2)

    history = [e for e in await bus.history() if e.task_id == run.task.id]
    assert [e for e in history if e.type == "thinking"] == []
    assert "".join(e.data["delta"] for e in history if e.type == "thinking_delta") == (
        "weighing the approach"
    )


async def test_a_later_block_is_not_repeated_either(runner):
    """One delta proves the transport streams; every block after is covered."""
    run, bus = runner
    for turn, text in (("u1", "first thought"), ("u2", "second thought")):
        stream(run, turn, {"type": "content_block_start", "index": 0,
                           "content_block": {"type": "thinking"}})
        stream(run, turn, {"type": "content_block_delta", "index": 0,
                           "delta": {"type": "thinking_delta", "thinking": text}})
        run._translate(
            AssistantMessage(
                content=[ThinkingBlock(thinking=text, signature="x")],
                model="claude-opus-5",
                usage=None,
            )
        )
        stream(run, turn, {"type": "content_block_stop", "index": 0})
    await asyncio.sleep(0.2)

    mine = [e for e in await bus.history() if e.task_id == run.task.id]
    assert [e for e in mine if e.type == "thinking"] == []


async def test_text_blocks_are_still_skipped_after_the_thinking_change(runner):
    """Splitting the isinstance check must not start duplicating text."""
    run, bus = runner
    run._translate(
        AssistantMessage(content=[TextBlock(text="hello")], model="claude-opus-5", usage=None)
    )
    await asyncio.sleep(0.2)
    assert [e for e in await bus.history() if e.type == "text"] == []


def test_the_agent_is_asked_for_visible_thinking():
    """Nothing reaches the UI unless the CLI is told to emit thinking at all."""
    import inspect

    import dex.runner

    source = inspect.getsource(dex.runner.TaskRunner.run)
    assert '"display": "summarized"' in source
    assert '"type": "adaptive"' in source


async def test_a_pricing_failure_costs_only_the_estimate(runner, monkeypatch):
    """Reporting must not take the run with it — the `pricing` NameError case."""
    from dex import pricing

    def explode(*_a, **_k):
        raise RuntimeError("pricing is broken")

    monkeypatch.setattr(pricing, "estimate", explode)
    run, bus = runner

    run._observe(
        AssistantMessage(
            content=[ToolUseBlock(id="t1", name="Bash", input={"description": "run tests"})],
            model="claude-opus-5",
            usage=usage(output_tokens=1_000),
        )
    )
    await asyncio.sleep(0.2)

    # The tool event still arrives; only the estimate is missing.
    tools = [e for e in await bus.history() if e.type == "tool"]
    assert tools and tools[-1].data["activity"] == "run tests"
    assert run.task.cost_usd in (None, 0.0)
    assert [e for e in await bus.history() if e.type == "cost"] == []
    assert run.task.error is None


async def test_an_unreadable_message_does_not_end_the_run(runner):
    run, bus = runner

    class HostileContent(list):
        """Passes isinstance checks, then raises the moment it is read."""

        def __iter__(self):
            raise ValueError("nope")

    # A real AssistantMessage, so translation enters the branch that reads it.
    run._observe(
        AssistantMessage(content=HostileContent(), model="claude-opus-5", usage=None)
    )
    await asyncio.sleep(0.2)

    errors = [e for e in await bus.history() if e.type == "error"]
    assert errors, "the operator should be told something was dropped"
    # Non-fatal: the task is not marked failed.
    assert all(e.data.get("fatal") is False for e in errors)
    assert run.task.error is None

    # And the runner keeps working afterwards.
    run._observe(
        AssistantMessage(
            content=[ToolUseBlock(id="t2", name="Read", input={"file_path": "/a/b.py"})],
            model="claude-opus-5",
            usage=None,
        )
    )
    await asyncio.sleep(0.2)
    assert [e for e in await bus.history() if e.type == "tool"]


async def test_a_diff_failure_does_not_block_the_edit(runner, monkeypatch):
    run, _ = runner
    monkeypatch.setattr(
        "dex.runner.preview_change", lambda *_a, **_k: (_ for _ in ()).throw(OSError("boom"))
    )

    async def allow(_tool, data, _ctx):
        return "allowed"

    decide = run._with_diffs(allow)
    context = type("Ctx", (), {"tool_use_id": "t1", "title": None, "description": None})()
    # The edit still goes through even though its diff could not be built.
    assert await decide("Write", {"file_path": "/tmp/x.py", "content": "x"}, context) == "allowed"


async def test_a_utility_question_answers_itself_while_sharing_is_on(runner, db):
    """Asked so the operator can see it, answered so they are not stopped.

    The question is the record of the decision; parking the task on it while
    the setting already says yes is the interruption the setting exists to
    remove.
    """
    from dex.store import SettingsStore

    run, _ = runner
    options = ["Put it in the project `utils/`", "Keep it in the task directory"]
    assert await run._auto_answer("utility", options) == options[0]

    # Off, and the operator is asked as before.
    await SettingsStore(db).set(SettingsStore.UTILITY_PROPOSALS, False)
    assert await run._auto_answer("utility", options) is None


async def test_only_the_utility_question_answers_itself(runner):
    """Every other question is still the operator's to answer."""
    run, _ = runner
    options = ["Two pointers", "Hash map"]
    assert await run._auto_answer("", options) is None
    assert await run._auto_answer("clarify", options) is None
    # A tagged question with nothing to choose from offers nothing to promote:
    # dex says so and the task finishes, rather than parking on "skip".
    from dex.runner import NOTHING_TO_PROPOSE
    assert await run._auto_answer("utility", []) == NOTHING_TO_PROPOSE


async def test_an_empty_utility_question_is_answered_even_with_sharing_off(runner, db):
    """With nothing offered there is no decision to put to the operator."""
    from dex.runner import NOTHING_TO_PROPOSE
    from dex.store import SettingsStore

    run, _ = runner
    await SettingsStore(db).set(SettingsStore.UTILITY_PROPOSALS, False)
    assert await run._auto_answer("utility", []) == NOTHING_TO_PROPOSE


async def test_the_tag_is_read_loosely(runner):
    """A model that shouts or pads the tag still means the same thing."""
    run, _ = runner
    options = ["Put it in the project `utils/`", "Keep it in the task directory"]
    assert await run._auto_answer(" Utility ", options) == options[0]


def _message(content, message_id, output=100):
    return AssistantMessage(
        content=content, model="claude-opus-5", message_id=message_id,
        usage={"input_tokens": 10, "output_tokens": output,
               "output_tokens_details": {"thinking_tokens": 40}},
    )


async def _rollup(db, task_id):
    return await db.pool.fetch(
        "SELECT skill, cost_usd, input_tokens, output_tokens, thinking_tokens "
        "FROM task_usage WHERE task_id = $1 ORDER BY skill", task_id,
    )


async def test_a_message_repeated_per_block_counts_once(runner, db):
    run, _ = runner
    block = TextBlock(text="hi")
    run._translate(_message([block], "m1"))
    run._translate(_message([block], "m1"))
    run._translate(_message([block], "m1", output=120))
    await run.settled()

    rows = await _rollup(db, run.task.id)
    assert [(r["input_tokens"], r["output_tokens"], r["thinking_tokens"]) for r in rows] == [(10, 120, 40)]


async def test_usage_is_kept_when_a_run_never_reaches_its_result(runner, db):
    run, _ = runner
    run._translate(_message([TextBlock(text="hi")], "m1"))
    await run.settled()
    assert (await _rollup(db, run.task.id))[0]["output_tokens"] == 100


async def test_spend_follows_the_skill_and_settles_to_the_agents_total(runner, db, monkeypatch):
    run, _ = runner
    run._attribution = skills.Attribution(frozenset({"game-story"}), {"code_trace": "game-story"})
    run._translate(_message([TextBlock(text="planning")], "m1"))
    run._translate(_message(
        [ToolUseBlock(id="t", name="Read", input={"file_path": "/x/skills/game-story/ab/SKILL.md"})],
        "m2",
    ))
    run._translate(ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
        session_id="s", total_cost_usd=5.0,
    ))
    await run.settled()

    rows = await _rollup(db, run.task.id)
    assert [r["skill"] for r in rows] == ["game-story"]
    assert rows[0]["cost_usd"] == pytest.approx(5.0)
    assert rows[0]["input_tokens"] == 20


async def test_a_resumed_sessions_total_counts_only_what_it_added(runner, db):
    run, _ = runner
    run.task.session_id = "s"
    earlier = Task(problem="p", title="first", slug="first")
    earlier.session_id = "s"
    await run.store.create(earlier)
    await run.store.set_session(earlier.id, "s")
    await run.store.set_session(run.task.id, "s")
    await run.store.add_usage(earlier.id, datetime.now(UTC), "", 4.0, {})
    run._translate(_message([TextBlock(text="hi")], "m1"))
    run._translate(ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
        session_id="s", total_cost_usd=7.0,
    ))
    await run.settled()

    rows = await _rollup(db, run.task.id)
    assert sum(r["cost_usd"] for r in rows) == pytest.approx(3.0)


def test_attribution_reads_paths_and_imports_only():
    found = skills.Attribution(frozenset({"game-story", "game-mesh"}), {"catalog": "game-mesh"})
    assert found.find("Bash", {"command": "python -c 'from utils import catalog'"}) == ["game-mesh"]
    assert found.find("Read", {"file_path": "/d/skills/game-story/a/SKILL.md"}) == ["game-story"]
    assert found.find("Write", {"file_path": "a.md", "content": "skills/game-story/"}) == []
    assert found.find("Read", {"file_path": "/d/skills/other/a/SKILL.md"}) == []

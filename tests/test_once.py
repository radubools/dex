"""`once.py`: the one tool-less completion the planner and the router run on.

They used to make their own Claude SDK calls — which is why they could not run
on the models these machines are configured with. The call now goes through
whichever harness the model lives on; these tests hold the part the call sites
used to assert at their own seam: the Claude path has no tools and asks for the
schema's structured output.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from dex import once


def test_the_claude_call_is_tool_less_and_asks_for_the_schema(monkeypatch, tmp_path):
    seen = {}

    async def fake_query(prompt, options):
        seen["options"] = options
        yield AssistantMessage(content=[TextBlock(text="hi")], model="m")
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                            num_turns=1, session_id="s", structured_output={"a": 1})

    monkeypatch.setattr(once, "query", fake_query)
    config = SimpleNamespace(workspace=tmp_path, planner_model="m")

    text, structured = asyncio.run(once.one_shot("m", "sys", "prompt", {"type": "object"}, config))

    assert text == "hi" and structured == {"a": 1}
    options = seen["options"]
    assert options.tools == [] and options.max_turns == 1
    assert options.output_format == {"type": "json_schema", "schema": {"type": "object"}}


def test_the_schema_is_asked_for_only_when_there_is_one(monkeypatch, tmp_path):
    seen = {}

    async def fake_query(prompt, options):
        seen["options"] = options
        yield AssistantMessage(content=[TextBlock(text="plain words")], model="m")
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                            num_turns=1, session_id="s")

    monkeypatch.setattr(once, "query", fake_query)
    config = SimpleNamespace(workspace=tmp_path, planner_model="m")

    text, structured = asyncio.run(once.one_shot("m", "sys", "prompt", None, config))

    assert text == "plain words" and structured is None
    assert getattr(seen["options"], "output_format", None) is None
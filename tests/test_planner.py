from dex.planner import parse_plan


def test_extracts_fenced_json():
    plan = parse_plan(
        'Here is the split:\n```json\n{"tasks": [{"title": "Two Sum", '
        '"problem": "Given nums and target...", "slug": "two-sum"}], '
        '"notes": "one problem", "needs_clarification": ""}\n```\nDone.',
        existing=[],
    )
    assert [t.slug for t in plan.tasks] == ["two-sum"]
    assert plan.notes == "one problem"


def test_extracts_bare_json_without_fence():
    plan = parse_plan(
        '{"tasks": [{"title": "LRU Cache", "problem": "Design an LRU cache.", "slug": "lru-cache"}]}',
        existing=[],
    )
    assert plan.tasks[0].title == "LRU Cache"


def test_slug_collisions_get_suffixed():
    plan = parse_plan(
        '{"tasks": ['
        '{"title": "Two Sum", "problem": "a", "slug": "two-sum"},'
        '{"title": "Two Sum", "problem": "b", "slug": "two-sum"}]}',
        existing=["two-sum"],
    )
    assert [t.slug for t in plan.tasks] == ["two-sum-2", "two-sum-3"]


def test_tasks_without_a_problem_are_dropped():
    plan = parse_plan('{"tasks": [{"title": "Empty", "problem": "   ", "slug": "x"}]}', existing=[])
    assert plan.tasks == []


def test_unparseable_output_asks_for_clarification():
    plan = parse_plan("I could not do that", existing=[])
    assert plan.tasks == []
    assert plan.needs_clarification


def test_missing_slug_is_derived_from_title():
    plan = parse_plan('{"tasks": [{"title": "Merge K Sorted Lists!", "problem": "p"}]}', existing=[])
    assert plan.tasks[0].slug == "merge-k-sorted-lists"


def test_a_run_that_claims_to_be_tool_less_has_no_tools():
    """A one-shot call (planner, router, designer, usage probe) has no tools.

    `allowed_tools=[]` does not mean "no tools": the SDK writes
    `--allowedTools` only when the list is non-empty, so the CLI kept its whole
    default toolset, and a tool call consumed the single turn ("Reached maximum
    number of turns (1)"). A hand-kept `disallowed_tools` list fixed it until
    the CLI gained tools the list did not name. `tools=[]` is the SDK's own
    "no built-ins": it writes `--tools ""`.

    Checked two ways: no call builds options with an empty `allowed_tools` and
    no `tools`, and the SDK still turns `tools=[]` into `--tools ""`.
    """
    import ast
    from pathlib import Path

    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    offenders: list[str] = []
    for source in sorted((Path(__file__).resolve().parent.parent / "src" / "dex").rglob("*.py")):
        tree = ast.parse(source.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if getattr(node.func, "id", getattr(node.func, "attr", "")) != "ClaudeAgentOptions":
                continue
            given = {kw.arg: kw.value for kw in node.keywords}
            allowed = given.get("allowed_tools")
            # An empty list literal is the shape that silently means "all".
            empty = isinstance(allowed, ast.List) and not allowed.elts
            if empty and "tools" not in given:
                offenders.append(f"{source.name}:{node.lineno}")
    assert not offenders, (
        "these build ClaudeAgentOptions with allowed_tools=[] and no tools=[], "
        "so the run has every built-in tool: " + ", ".join(offenders)
    )

    transport = SubprocessCLITransport(prompt="x", options=ClaudeAgentOptions(tools=[], cli_path="/bin/true"))
    command = transport._build_command()
    at = command.index("--tools")
    assert command[at + 1] == "", command


def test_the_planner_asks_for_structured_output_and_uses_it(monkeypatch):
    """The plan comes back as `structured_output`, parsed by the CLI against
    PLAN_SCHEMA; the reply's prose is not scraped when it is there."""
    import asyncio
    from types import SimpleNamespace

    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

    from dex import planner

    seen = {}

    async def fake_query(prompt, options):
        seen["options"] = options
        yield AssistantMessage(content=[TextBlock(text="not json at all")], model="m")
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
            session_id="s", structured_output={
                "tasks": [{"title": "Sword", "problem": "Make a sword.", "slug": "sword"}],
                "notes": "one task"},
        )

    monkeypatch.setattr(planner, "query", fake_query)
    config = SimpleNamespace(fake_agent=False, planner_model="m", workspace="/tmp")
    plan = asyncio.run(planner.plan_from_message("make a sword", config, existing=[]))
    assert [t.slug for t in plan.tasks] == ["sword"] and plan.notes == "one task"
    assert seen["options"].output_format == {"type": "json_schema", "schema": planner.PLAN_SCHEMA}
    assert seen["options"].tools == []


def test_a_reply_without_structured_output_is_still_parsed(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

    from dex import planner

    async def fake_query(prompt, options):
        yield AssistantMessage(content=[TextBlock(
            text='```json\n{"tasks": [{"title": "Shield", "problem": "Make a shield."}]}\n```')], model="m")
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                            num_turns=1, session_id="s")

    monkeypatch.setattr(planner, "query", fake_query)
    config = SimpleNamespace(fake_agent=False, planner_model="m", workspace="/tmp")
    plan = asyncio.run(planner.plan_from_message("make a shield", config, existing=[]))
    assert [t.title for t in plan.tasks] == ["Shield"]

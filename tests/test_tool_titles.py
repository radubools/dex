"""A step's one line in the task panel (dex.steps.step_title): words, not tool names."""

from dex.steps import step_title


def test_a_summary_the_agent_wrote_comes_first() -> None:
    assert step_title("Bash", {"command": "ls -la", "description": "List the package"}) == "List the package"
    assert step_title("Write", {"file_path": "/a/b.md"}) == "Write /a/b.md"


def test_dex_tools_say_what_they_do() -> None:
    assert step_title("mcp__dex__ask_user", {"question": "Which level?\nMore"}) == "Ask: Which level? More"
    assert step_title("mcp__dex__log_idea", {"text": "tested: the bench"}) == "Note an idea: tested: the bench"
    assert step_title("mcp__dex__query_database", {"sql": "select  1\nfrom t"}) == "Query the database: select 1 from t"
    assert step_title("mcp__dex__add_todos", {"todos": [{"title": "a"}, {"title": "b"}]}) == "Add 2 todos"
    assert step_title("mcp__dex__add_todos", {"todos": "[{'title': 'a'}]"}) == "Add 1 todo"
    assert step_title("mcp__dex__wait_for_tasks", {"tasks": "['x', 'y']"}) == "Wait for 2 tasks"
    assert step_title("mcp__dex__start_task", {"slug": "story-algo-x", "brief": "…"}) == "Start a task: story-algo-x"
    assert step_title("mcp__dex__continue_task", {"task": "cat", "message": "Fix it"}) == "Message cat: Fix it"
    assert step_title("mcp__dex__utility_proposals_enabled", {}) == "Check whether utility proposals are on"


def test_web_steps_name_their_target() -> None:
    assert step_title("WebFetch", {"url": "https://huggingface.co/datasets/x"}) == "Read the page huggingface.co/datasets/x"
    assert step_title("WebSearch", {"query": "EnronQA columns"}) == "Search the web for EnronQA columns"
    assert step_title("Grep", {"pattern": "bench", "path": "/g/engine/src"}) == "Search for bench in /g/engine/src"


def test_long_titles_are_cut() -> None:
    assert len(step_title("Bash", {"command": "x" * 300})) <= 80
    title = step_title("Bash", {"command": "ls", "description": "y" * 400})
    assert len(title) == 200 and title.endswith("…")

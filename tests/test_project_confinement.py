"""A project's work stays inside that project, and an edit rewrites in place.

Asking to regenerate every algorithm produced a plan that included yoga poses:
the planner was shown every slug in the database as "packages that already
exist in this project". And a regeneration built `word-rectangle-2` beside
`word-rectangle` rather than rewriting it, which is how one problem ended up
with three directories.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dex.api import create_app
from dex.models import Task
from dex.planner import Plan, PlannedTask, parse_plan
from dex.prompts import generation_prompt, planner_prompt
from dex.store import TaskStore


@pytest.fixture
def client(config, db, monkeypatch):
    monkeypatch.setattr("dex.queue.TaskRunner", __import__(
        "tests.conftest", fromlist=["InstantRunner"]).InstantRunner)
    with TestClient(create_app(config)) as c:
        yield c


async def test_slugs_are_listed_per_project_but_unique_globally(db):
    tasks = TaskStore(db)
    # Tasks reference their project, so it has to exist first.
    await db.pool.execute(
        "INSERT INTO projects (slug, name) VALUES ('yoga', 'Yoga') ON CONFLICT DO NOTHING"
    )
    for slug, project in (("two-sum", "algorithms"), ("malasana", "yoga")):
        task = Task(problem="p", title=slug, slug=slug)
        task.project = project
        await tasks.create(task)

    # What the planner is shown: this project only.
    assert await tasks.taken_slugs("algorithms") == {"two-sum"}
    assert await tasks.taken_slugs("yoga") == {"malasana"}
    # What a new slug must avoid: everything, because slug is unique in the table.
    assert {"two-sum", "malasana"} <= await tasks.taken_slugs()


def test_the_planner_is_told_the_list_is_the_whole_world():
    prompt = planner_prompt("regenerate everything", ["two-sum"], "algorithms", "# guide")
    assert "this project is all there is" in prompt
    assert "`updates` names an existing package" in prompt


def test_a_plan_can_say_it_rewrites_an_existing_package():
    raw = """```json
    {"tasks": [
      {"title": "Two Sum", "slug": "two-sum-again", "problem": "redo it",
       "updates": "two-sum"}
    ], "notes": "", "needs_clarification": "", "remaining": ""}
    ```"""
    plan = parse_plan(raw, ["two-sum"])
    assert plan.tasks[0].updates == "two-sum"


def test_an_invented_target_is_ignored():
    """`updates` must name something real, or the task writes to a made-up dir."""
    raw = """```json
    {"tasks": [
      {"title": "X", "slug": "x", "problem": "do x", "updates": "not-a-package"}
    ], "notes": "", "needs_clarification": "", "remaining": ""}
    ```"""
    plan = parse_plan(raw, ["two-sum"])
    assert plan.tasks[0].updates == ""


def test_a_sibling_cannot_claim_the_same_updates_target():
    """`updates` is one task's exclusive in-place rewrite: a plan runs its tasks
    at the same time, so two claiming the same package would race and clobber
    each other. The later one loses `updates` and writes to its own directory."""
    raw = """```json
    {"tasks": [
      {"title": "Add intro narration", "slug": "two-sum-intro", "problem": "add narration to the intro",
       "updates": "two-sum"},
      {"title": "Fix ending formatting", "slug": "two-sum-end", "problem": "fix the ending",
       "updates": "two-sum"}
    ], "notes": "", "needs_clarification": "", "remaining": ""}
    ```"""
    plan = parse_plan(raw, ["two-sum"])
    assert plan.tasks[0].updates == "two-sum"
    assert plan.tasks[1].updates == ""


def test_a_project_task_does_not_claim_its_dropped_updates_target():
    """A sweep drops `updates` (test_project_scope), so it must not claim the
    package for itself: a package task later in the same plan still gets it."""
    raw = """```json
    {"tasks": [
      {"title": "Tag everything", "slug": "tag", "problem": "tag them",
       "scope": "project", "updates": "two-sum"},
      {"title": "Fix two-sum", "slug": "two-sum-fix", "problem": "fix it",
       "updates": "two-sum"}
    ], "notes": "", "needs_clarification": "", "remaining": ""}
    ```"""
    plan = parse_plan(raw, ["two-sum"])
    assert plan.tasks[0].updates == ""
    assert plan.tasks[1].updates == "two-sum"


async def test_confirming_an_edit_writes_into_the_existing_directory(client, config):
    thread = client.post("/api/threads", json={}).json()["thread"]
    body = client.post(
        "/api/chat/confirm",
        json={
            "thread_id": thread["id"],
            "tasks": [{"problem": "regenerate it", "title": "Two Sum",
                       "slug": "two-sum-again", "updates": "two-sum"}],
        },
    ).json()

    task = body["tasks"][0]
    # A slug of its own, but the parent's directory.
    assert task["slug"] != "two-sum"
    assert task["outputSlug"] == "two-sum"
    assert Path(task["outputDir"]).name == "two-sum"


def test_the_brief_says_when_it_is_an_edit(tmp_path: Path):
    package = tmp_path / "algorithms" / "two-sum"
    package.mkdir(parents=True)
    (package / "solutions.py").write_text("# already here")

    edit = generation_prompt(
        problem="add narration", task_dir=package,
        python=Path("/usr/bin/python3"), manim_available=True,
    )
    assert "already exists" in edit
    assert "solutions.py" in edit

    fresh = generation_prompt(
        problem="build it", task_dir=tmp_path / "algorithms" / "brand-new",
        python=Path("/usr/bin/python3"), manim_available=True,
    )
    assert "already exists" not in fresh


def test_the_brief_confines_the_agent_to_its_own_directory(tmp_path: Path):
    """Writing, that is. Reading the rest of the project is a separate rule."""
    prompt = generation_prompt(
        problem="x", task_dir=tmp_path / "algorithms" / "thing",
        python=Path("/usr/bin/python3"), manim_available=True,
    )
    assert "is the only thing you may change" in prompt
    assert "Other projects" in prompt and "stay off-limits" in prompt


def test_the_brief_lets_a_task_read_its_neighbours(tmp_path: Path):
    """A task matching a project's conventions has to be able to see them.

    The rule used to be "do not read, write, or reason about other packages",
    which left the guide as the only source of a convention it does not always
    spell out.
    """
    project = tmp_path / "algorithms"
    prompt = generation_prompt(
        problem="x", task_dir=project / "thing",
        python=Path("/usr/bin/python3"), manim_available=True,
    )
    assert "You may read the rest of this project" in prompt
    # Named, not described: a task left to work out where the project is goes
    # looking, and looking costs turns.
    assert str(project) in prompt
    # And the two things that make reading safe: it cannot become a write, and
    # what it finds may be half-built.
    assert "refused outright" in prompt
    assert "may be half-written" in prompt


def test_a_project_wide_brief_still_owns_the_whole_project(tmp_path: Path):
    """The neighbour rule is about packages beside yours. A sweep has none."""
    project = tmp_path / "algorithms"
    prompt = generation_prompt(
        problem="x", task_dir=project, project_wide=True,
        python=Path("/usr/bin/python3"), manim_available=True,
    )
    assert "You may read the rest of this project" not in prompt
    assert f"Nothing outside `{project}` is yours" in prompt


async def test_a_task_runs_from_its_own_directory(config, db, monkeypatch):
    """A relative path must land in the package, not in the repository.

    The agent used to start at the repo root, so anything it ran directly wrote
    where it stood — a stray `manim` left a 15 MB `media/` beside dex's source.
    """
    import asyncio
    import contextlib

    from dex.bus import EventBus
    from dex.runner import TaskRunner
    from dex.store import SettingsStore, TaskStore

    seen: dict[str, str] = {}

    class CapturingClient:
        def __init__(self, options):
            seen["cwd"] = options.cwd

        async def __aenter__(self):
            raise asyncio.CancelledError  # far enough: the options are built

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr("dex.runner.ClaudeSDKClient", CapturingClient, raising=False)

    task = Task(problem="Two Sum", title="Two Sum", slug="two-sum")
    task.project = "algorithms"
    bus = EventBus(db)
    runner = TaskRunner(task, config, bus, TaskStore(db), SettingsStore(db))
    with contextlib.suppress(BaseException):
        await runner.run()

    assert seen.get("cwd") == str(config.assets_dir / "algorithms" / "two-sum")
    assert seen["cwd"] != str(config.workspace)


def test_the_planner_is_shown_packages_not_task_names(client, config):
    """`updates` must name a directory the agent can write into.

    Task slugs were included in the list of "packages that already exist", so
    a narration task called `bit-insertion-narrate` looked like a package. The
    planner then wrote briefs to edit it, and thirty tasks were queued against
    directories that had never existed.
    """
    project = config.assets_dir / "algorithms"
    (project / "bit-insertion").mkdir(parents=True, exist_ok=True)
    # A task whose slug is not a package, exactly as a narration pass leaves.
    client.post(
        "/api/tasks",
        json={"problem": "Narrate bit insertion", "slug": "bit-insertion-narrate",
              "updates": "bit-insertion", "project": "algorithms"},
    )

    captured: dict[str, list[str]] = {}

    async def capture(message, cfg, existing, model=None, project=None, guide="", survey="", project_files=None, skills=None):
        captured["existing"] = list(existing)
        return Plan(tasks=[])

    import dex.api

    original = dex.api.plan_from_message
    dex.api.plan_from_message = capture
    try:
        client.post("/api/chat/plan", json={"message": "anything", "project": "algorithms"})
    finally:
        dex.api.plan_from_message = original

    assert "bit-insertion" in captured["existing"]
    assert "bit-insertion-narrate" not in captured["existing"]


def test_the_guide_says_what_to_do_with_narration_that_is_already_there(tmp_path: Path):
    """Every narration instruction described building from nothing.

    Asked to prepend an intro to a package whose scenes already spoke, two
    agents read a guide that only ever described writing the whole script, and
    stopped to ask whether they were meant to discard six existing cues.
    """
    guide = (Path("assets") / "algorithms" / "AGENTS.md").read_text(encoding="utf-8")

    assert "Revising a package that is already narrated" in guide
    assert "existing narration is part of the deliverable" in guide
    # The specific misreading that stopped both tasks.
    assert "only spoken audio" in guide
    # And the reason a re-synthesis has to cover every cue, not just the new one.
    assert "slightly different length each time" in guide


# ------------------------------------------ a project that is brand new


def _seed(tmp_path: Path) -> Path:
    """A workspace with the real template and common guide, and one project."""
    import shutil

    from dex import projects

    repo = Path(__file__).resolve().parent.parent
    shutil.copy(repo / "AGENTS.template", tmp_path / "AGENTS.template")
    shutil.copy(repo / "AGENTS.common.md", tmp_path / "AGENTS.common.md")
    project = tmp_path / "assets" / "recipes"
    project.mkdir(parents=True)
    (project / "AGENTS.md").write_text(
        projects.starter_guide(tmp_path, "Recipes", "Cooking cards.", "recipes")
    )
    return project


def test_a_brief_never_sends_a_helper_to_the_project_s_own_utils(tmp_path: Path):
    """That directory is materialised from the skills, so a write there is lost.

    The brief said "write the module into the project's `utils/`" long after
    the common guide had been changed to say the opposite, so one brief
    carried both instructions.
    """
    project = _seed(tmp_path)
    prompt = generation_prompt(
        problem="x", task_dir=project / "carbonara",
        python=Path("/usr/bin/python3"), manim_available=False, workspace=tmp_path,
        skills=[("cards", "recipe cards", str(tmp_path / "skills/cards/ab12cd"), True)],
    )
    assert "write the module into the project's `utils/`" not in prompt
    assert "To promote, write into the skill" in prompt
    # dex regenerates the index; a task told to do it itself does it wrong.
    assert "regenerate the index with" not in prompt


def test_a_project_with_no_skills_is_told_there_is_nowhere_to_share(tmp_path: Path):
    """Which is every project until somebody enables one for it."""
    project = _seed(tmp_path)
    prompt = generation_prompt(
        problem="x", task_dir=project / "carbonara",
        python=Path("/usr/bin/python3"), manim_available=False, workspace=tmp_path,
        skills=[],
    )
    assert "No skill is enabled here" in prompt
    # And the index it is otherwise sent to read does not exist yet.
    assert "has neither\n  the file nor the directory" in prompt


def test_an_unwritten_project_guide_is_called_out(tmp_path: Path):
    """A seeded guide is addressed to the operator, not to the task.

    Worse than no guide, because it looks like one: "Describe the deliverable
    for a task in this project here" reads as a specification until you notice
    who it is talking to.
    """
    project = _seed(tmp_path)
    prompt = generation_prompt(
        problem="x", task_dir=project / "carbonara",
        python=Path("/usr/bin/python3"), manim_available=False, workspace=tmp_path,
    )
    assert "That guide has not been written yet" in prompt
    assert "mcp__dex__ask_user" in prompt

    # Once it says something, it is left alone.
    (project / "AGENTS.md").write_text(
        "# Project: Recipes\n\n## What to produce\n\nOne `recipe.md` per dish.\n"
    )
    written = generation_prompt(
        problem="x", task_dir=project / "carbonara",
        python=Path("/usr/bin/python3"), manim_available=False, workspace=tmp_path,
    )
    assert "That guide has not been written yet" not in written


def test_the_unwritten_check_follows_the_template(tmp_path: Path):
    """Derived from the template, not from a phrase copied out of it.

    A check keyed to one sentence stops working the moment somebody edits the
    template, and stops silently.
    """
    from dex.prompts import untouched_template

    (tmp_path / "AGENTS.template").write_text(
        "# Project: {project_name}\n\n## Output\n\nSay what comes out.\n"
    )
    assert untouched_template("# Project: Recipes\n\n## Output\n\nSay what comes out.\n", tmp_path)
    assert not untouched_template("# Project: Recipes\n\n## Output\n\nOne card.\n", tmp_path)
    # No template to compare against is not a claim that the guide is empty.
    assert not untouched_template("anything", tmp_path / "nowhere")

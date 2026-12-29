"""Ideas mirrored to Linear, and Linear driving them (dex/linear.py, dex/ship.py)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from dex import linear, ship, upstream
from dex.bus import EventBus
from dex.linear import (from_dex, linear_context, reply_target, IN_REVIEW, BACKLOG, CANCELED, DONE, IN_PROGRESS, TODO, LinearStore, LinearSync, Mapping,
                        desired_state, strip_footer)
from dex.models import Task, TaskState
from dex.prompts import power_prompt
from dex.queue import TaskManager

STATES = {name: f"st-{name}" for name in (BACKLOG, TODO, IN_PROGRESS, IN_REVIEW, DONE, CANCELED, "Duplicate")}
USERS = {"Radu": "u-radu", "dex": "u-dex"}


class FakeLinear:
    """Just enough of Linear's GraphQL API: one team, its projects, labels and issues."""

    def __init__(self) -> None:
        self.labels: dict[str, dict] = {}
        self.issues: dict[str, dict] = {}
        self.comments: list[tuple[str, str]] = []
        #: Every comment on an issue, as `issue(id:)` returns them: (issue, body, createdAt, author).
        self.thread: list[tuple[str, str, str, str]] = []
        #: The comment each of `comments` replies to, if any.
        self.replies: list[str | None] = []
        self.links: list[tuple[str, str]] = []
        self.limit_links: int | None = None
        self.clock = 0
        self.calls: list[str] = []
        self.tokens = 0
        self.auth: list[str] = []

    def tick(self) -> str:
        self.clock += 1
        return f"2026-12-13T00:00:{self.clock:02d}.000Z"

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            self.tokens += 1
            assert b"grant_type=client_credentials" in request.content
            return httpx.Response(200, json={"access_token": f"app-token-{self.tokens}", "expires_in": 2592000})
        app = request.headers.get("Authorization", "").startswith("Bearer ")
        self.auth.append(request.headers.get("Authorization", ""))
        body = json.loads(request.content)
        q, v = body["query"], body.get("variables") or {}
        self.calls.append(q.split("(")[0].split()[-1] if q.split() else q)
        if "teams(filter" in q:
            return self.ok({"teams": {"nodes": [{"id": "team-1", "states": {"nodes": [
                {"id": sid, "name": name, "type": linear.STATE_TYPES[name]} for name, sid in STATES.items()]}}]}})
        if "projects(first" in q:
            return self.ok({"projects": {"nodes": [{"id": "p-dex", "name": "dex"}, {"id": "p-games", "name": "games"},
                                                              {"id": "p-ml", "name": "ml-workshop"}]}})
        if "labels(first" in q:
            return self.ok({"team": {"labels": {"nodes": [
                {"id": lid, "name": lab["name"],
                 "parent": {"name": self.labels[lab["parentId"]]["name"]} if lab.get("parentId") else None}
                for lid, lab in self.labels.items()], "pageInfo": {"hasNextPage": False, "endCursor": None}}}})
        if "issueLabelCreate" in q:
            lid = f"lab-{len(self.labels)}"
            self.labels[lid] = v["input"]
            return self.ok({"issueLabelCreate": {"issueLabel": {"id": lid}}})
        if "issueBatchCreate" in q:
            made = []
            for spec in v["input"]["issues"]:
                n = len(self.issues) + 1
                issue = {**spec, "id": f"iss-{n}", "identifier": f"DEX-{n}", "url": f"https://linear.app/x/DEX-{n}",
                         "updatedAt": self.tick()}
                self.issues[issue["id"]] = issue
                made.append({k: issue[k] for k in ("id", "identifier", "url")})
            return self.ok({"issueBatchCreate": {"issues": made}})
        if "issueBatchUpdate" in q:
            for issue_id in v["ids"]:
                self.issues[issue_id].update(v["input"], updatedAt=self.tick())
            return self.ok({"issueBatchUpdate": {"success": True}})
        if "issueUpdate" in q:
            self.issues[v["id"]].update(v["input"], updatedAt=self.tick())
            return self.ok({"issueUpdate": {"success": True}})
        if "viewer" in q:
            return self.ok({"viewer": {"id": USERS["dex" if app else "Radu"]}})
        if "comments(filter" in q:
            since = v["filter"]["createdAt"]["gt"]
            return self.ok({"comments": {"nodes": [
                {"id": f"c-{n}", "body": body, "createdAt": at, "user": {"id": USERS[who]},
                 "issue": {"id": iid, "state": {"name": self.node(self.issues[iid])["state"]["name"]}}}
                for n, (iid, body, at, who) in enumerate(self.thread) if at > since]}})
        if "issue(id:" in q:
            issue = self.issues[v["id"]]
            return self.ok({"issue": {"description": issue.get("description") or "", "comments": {"nodes": [
                {"id": f"c-{n}", "body": body, "createdAt": at, "user": {"id": USERS[who], "name": who}, "parent": None}
                for n, (iid, body, at, who) in enumerate(self.thread) if iid == v["id"]]}}})
        if "commentCreate" in q:
            made_id = f"c-{len(self.thread)}"
            self.comments.append((v["input"]["issueId"], v["input"]["body"]))
            self.replies.append(v["input"].get("parentId"))
            self.thread.append((v["input"]["issueId"], v["input"]["body"], "2026-12-13T00:00:00.000Z",
                                "dex" if app else "Radu"))
            return self.ok({"commentCreate": {"success": True, "comment": {"id": made_id}}})
        if "attachmentLinkURL" in q:
            if self.limit_links is not None and len(self.links) >= self.limit_links:
                return httpx.Response(200, json={"errors": [{"message": "ratelimit exceeded"}]})
            self.links.append((v["issueId"], v["url"]))
            return self.ok({"attachmentLinkURL": {"success": True}})
        if "issues(filter" in q:
            since = (v["filter"].get("updatedAt") or {}).get("gt") or ""
            nodes = [self.node(i) for i in self.issues.values() if i["updatedAt"] > since]
            return self.ok({"issues": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}})
        raise AssertionError(f"unexpected query: {q[:80]}")

    def node(self, issue: dict) -> dict:
        state = next(name for name, sid in STATES.items() if sid == issue["stateId"])
        project = {"p-dex": "dex", "p-games": "games", "p-ml": "ml-workshop"}.get(issue.get("projectId") or "")
        labels = [{"name": self.labels[lid]["name"],
                   "parent": {"name": self.labels[self.labels[lid]["parentId"]]["name"]} if self.labels[lid].get("parentId") else None}
                  for lid in issue.get("labelIds") or [] if lid in self.labels]
        return {"id": issue["id"], "identifier": issue["identifier"], "url": issue["url"], "title": issue["title"],
                "description": issue.get("description") or "", "priority": issue.get("priority", 0),
                "updatedAt": issue["updatedAt"], "state": {"name": state},
                "project": {"name": project} if project else None, "labels": {"nodes": labels}}

    def move(self, issue_id: str, state: str, **fields) -> None:
        """What the operator does in Linear."""
        self.issues[issue_id].update(stateId=STATES[state], updatedAt=self.tick(), **fields)

    def add(self, title: str, state: str, project: str = "p-dex", description: str = "") -> str:
        n = len(self.issues) + 1
        issue = {"id": f"iss-{n}", "identifier": f"DEX-{n}", "url": f"https://linear.app/x/DEX-{n}", "title": title,
                 "description": description, "stateId": STATES[state], "projectId": project, "priority": 0,
                 "labelIds": [], "updatedAt": self.tick()}
        self.issues[issue["id"]] = issue
        return issue["id"]

    @staticmethod
    def ok(data: dict) -> httpx.Response:
        return httpx.Response(200, json={"data": data})


@pytest.fixture
async def setup(config, db, monkeypatch):
    # The operator's key, and nothing else: a machine's own environment may
    # carry the app credentials (its .zshrc exports them), and credentials()
    # puts the app over the key — which would sign dex in as its app and make
    # the "with the operator's key" tests below run as the app instead.
    monkeypatch.delenv("LINEAR_CLIENT_ID", raising=False)
    monkeypatch.delenv("LINEAR_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("LINEAR_API_KEY", "lin_test")
    monkeypatch.setattr(TaskManager, "starting_up", property(lambda self: False))
    bus = EventBus(db)
    await bus.start()
    m = TaskManager(config, bus, db)

    async def post(thread_id, message):
        pass

    m.post = post
    fake = FakeLinear()
    project = config.default_project
    directory = config.project_dir(project)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "skills.json").write_text(json.dumps({"skills": {"power": "abc"}}))
    mapping = Mapping(projects={project: "dex"}, homes={"dex": project}, repos={})
    sync = LinearSync(m, transport=httpx.MockTransport(fake.handler), mapping=mapping)
    m.linear = sync
    try:
        yield m, sync, fake
    finally:
        await m.todos.stop()
        await m.graph.stop()
        await bus.stop()


async def propose(m, *titles, severity="high"):
    ideation = await m.submit("look", title="Ideation", scope="ideation", options={"todo": True})
    return await m.todos.add(ideation, [{"title": t, "spec": f"Do {t}.", "tldr": "In short.", "code_lines": 40, "asset_lines": 0,
                                         "severity": severity, "sampled": "1 of 8"} for t in titles])


async def row(sync, task):
    return await LinearStore(sync.m.tasks.db).get(task.id)


async def test_an_idea_becomes_a_backlog_issue_with_priority_sizes_and_project(setup, config):
    m, sync, fake = setup
    (idea,) = await propose(m, "Fix the parser")
    counts = await sync.sync()
    assert counts["created"] == 1
    (issue,) = fake.issues.values()
    assert issue["stateId"] == STATES[BACKLOG] and issue["projectId"] == "p-dex"
    assert issue["priority"] == 2  # high severity
    assert (await row(sync, idea)).project == "dex"
    names = {fake.labels[lid]["name"] for lid in issue["labelIds"]}
    assert names == {config.default_project, "code ≤100", "assets ≤1"}
    assert issue["description"].startswith("**TL;DR:** In short.\n\n**Estimated change:** up to 40 lines of code")
    assert strip_footer(issue["description"])[1] == idea.id
    manifest = json.loads((idea.output_dir(config.assets_dir, config.default_project) / "manifest.json").read_text())
    assert "linear:DEX-1" in manifest["tags"]
    # Rerunning creates nothing more.
    assert (await sync.sync())["created"] == 0 and len(fake.issues) == 1


async def test_dex_decisions_and_runs_move_the_issue(setup):
    m, sync, fake = setup
    (idea,) = await propose(m, "Fix it")
    await sync.sync()
    (issue,) = fake.issues.values()
    await m.todos.decide(idea.id, "approved")
    await sync.sync()
    assert issue["stateId"] == STATES[TODO]
    await m.tasks.set_state(idea.id, TaskState.RUNNING, started_at=1.0)
    await sync.sync()
    assert issue["stateId"] == STATES[IN_PROGRESS]
    await m.tasks.set_state(idea.id, TaskState.FAILED, finished_at=2.0, error="tests failed")
    await sync.sync()
    assert issue["stateId"] == STATES[IN_PROGRESS]
    assert any("tests failed" in body for _, body in fake.comments)
    await sync.sync()
    assert sum("tests failed" in body for _, body in fake.comments) == 1  # said once


async def test_linear_todo_approves_backlog_takes_it_back_and_canceled_rejects(setup):
    m, sync, fake = setup
    (idea,) = await propose(m, "Fix it")
    await sync.sync()
    (issue_id,) = fake.issues
    fake.move(issue_id, TODO)
    await sync.sync()
    assert (await m.tasks.get(idea.id)).approval == "approved"
    fake.move(issue_id, BACKLOG)
    await sync.sync()
    assert (await m.tasks.get(idea.id)).approval == "pending"
    fake.move(issue_id, CANCELED)
    await sync.sync()
    assert (await m.tasks.get(idea.id)).approval == "rejected"
    assert fake.issues[issue_id]["stateId"] == STATES[CANCELED]


async def test_todo_after_a_failed_run_runs_it_again(setup):
    m, sync, fake = setup
    (idea,) = await propose(m, "Fix it")
    await m.todos.decide(idea.id, "approved")
    await sync.sync()
    await m.tasks.set_state(idea.id, TaskState.FAILED, finished_at=2.0, error="boom")
    await sync.sync()
    (issue_id,) = fake.issues
    fake.move(issue_id, TODO)
    await sync.sync()
    fresh = await m.tasks.get(idea.id)
    assert fresh.state is TaskState.TODO and fresh.attempt == 2 and fresh.approval == "approved"
    assert fresh.options["follow_up"] == "2"


async def test_todo_after_done_runs_a_follow_up_on_the_new_comment(setup, config):
    m, sync, fake = setup
    (idea,) = await propose(m, "Add tiles")
    await m.todos.decide(idea.id, "approved")
    await sync.sync()
    (issue_id,) = fake.issues
    directory = idea.output_dir(config.assets_dir, config.default_project)
    fake.thread.append((issue_id, "Old remark", "2025-12-01T00:00:00.000Z", "Radu"))
    # The first run is shown the comment, so it is not news to the follow-up.
    assert await linear_context(m.tasks, await m.tasks.get(idea.id), directory, sync.client())
    (directory / "PR.md").write_text("## Summary\nAdded tiles.\n")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=1765584000.0)
    await sync.store.update(idea.id, ship={"done": True, "pr": "https://github.com/o/r/pull/1"})
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[DONE]
    fake.thread += [(issue_id, "**Pull request:** https://github.com/o/r/pull/1", "2026-01-01T00:00:00.000Z", "Radu"),
                    (issue_id, "Make the tiles blue too", "2026-12-13T09:00:00.000Z", "Radu")]
    fake.move(issue_id, TODO)
    await sync.sync()

    fresh = await m.tasks.get(idea.id)
    assert fresh.state is TaskState.TODO and fresh.attempt == 2 and fresh.approval == "approved"
    assert fresh.options["follow_up"] == "2"
    assert (await row(sync, idea)).ship == {}  # it ships again when it finishes
    assert not (directory / "PR.md").exists()
    assert (directory / "previous" / "attempt-1" / "PR.md").read_text().startswith("## Summary")
    assert any("dex is running a follow-up, attempt 2" in body for _, body in fake.comments)
    assert fake.issues[issue_id]["stateId"] == STATES[TODO]

    # The run, as it starts, reads the issue.
    path = await linear_context(m.tasks, fresh, directory, sync.client())
    text = path.read_text()
    assert text.startswith("# Follow-up: attempt 2")
    assert "### Radu · 2026-12-13T09:00:00.000Z · NEW\n\nMake the tiles blue too" in text
    assert "### Radu · 2025-12-01T00:00:00.000Z\n" in text  # the first run saw it: not new
    assert "### dex · 2026-01-01" in text  # dex's own comment is not a request
    assert "previous/attempt-1" in text
    from dex.prompts import power_prompt
    assert "FOLLOWUP.md" in power_prompt("Do it.", directory, config.workspace, follow_up=path)


async def test_a_question_asked_before_the_first_run_is_answered_by_it(setup, config):
    m, sync, fake = setup
    (idea,) = await propose(m, "Narrow the allowlist")
    await sync.sync()
    (issue_id,) = fake.issues
    directory = idea.output_dir(config.assets_dir, config.default_project)
    assert await linear_context(m.tasks, await m.tasks.get(idea.id), directory, sync.client()) is None
    fake.thread.append((issue_id, "Will these still be auto-approved?", "2026-12-13T18:54:55.000Z", "Radu"))
    question = f"c-{len(fake.thread) - 1}"
    await m.todos.decide(idea.id, "approved")  # in dex: Linear never shows Todo
    task = await m.tasks.get(idea.id)
    path = await linear_context(m.tasks, task, directory, sync.client())
    text = path.read_text()
    assert text.startswith("# Comments on DEX-1")
    assert "· NEW\n\nWill these still be auto-approved?" in text
    assert "ANSWER.md" in text
    task = await m.tasks.get(idea.id)
    assert reply_target(task) == question
    # Shown once: the next run is not told again.
    assert await linear_context(m.tasks, task, directory, sync.client()) is None and not path.exists()

    (directory / "ANSWER.md").write_text("Yes: they ask, unless auto-approve is on.")
    (directory / "PR.md").write_text("## Summary\nRemoved find, sed, awk.\n")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    assert ((issue_id, "**dex's answer:**\n\nYes: they ask, unless auto-approve is on."), question) in \
        list(zip(fake.comments, fake.replies))
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[IN_REVIEW]


async def test_todo_while_a_finished_run_still_ships_is_left_alone(setup):
    m, sync, fake = setup
    (idea,) = await propose(m, "Ship me")
    await m.todos.decide(idea.id, "approved")
    await sync.sync()
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    (issue_id,) = fake.issues
    fake.move(issue_id, TODO)
    await sync.sync()
    fresh = await m.tasks.get(idea.id)
    assert fresh.state is TaskState.SUCCEEDED and fresh.attempt == 1


async def test_an_issue_made_in_linear_becomes_an_idea(setup, config):
    m, sync, fake = setup
    fake.add("Speed up the queue", TODO, description="Make claims faster.")
    fake.add("Elsewhere", TODO, project="")  # no mapped project: left alone
    counts = await sync.sync()
    assert counts["imported"] == 1
    (task,) = [t for t in await sync.ideas()]
    assert task.title == "Speed up the queue" and task.approval == "approved" and task.state is TaskState.TODO
    assert task.is_power and task.proposed
    spec = (task.output_dir(config.assets_dir, config.default_project) / "SPEC.md").read_text()
    assert spec == "Make claims faster.\n"
    assert (await row(sync, task)).identifier == "DEX-1"


async def test_linear_priority_orders_what_runs_next(setup):
    m, sync, fake = setup
    old, new = await propose(m, "Old", "New", severity="low")
    await sync.sync()
    await LinearStore(m.tasks.db).update(new.id, priority=1)  # urgent in Linear
    ranked = await sync.ranked([await m.tasks.get(old.id), await m.tasks.get(new.id)])
    assert [t.id for t in ranked] == [new.id, old.id]


def test_desired_states():
    t = Task(problem="p", title="t", slug="t", scope="power", state=TaskState.TODO)
    t.options = {"approval": "pending"}
    assert desired_state(t, False) == BACKLOG
    t.options = {"approval": "approved"}
    assert desired_state(t, False) == TODO
    t.started_at = 1.0  # sent back for regular work: still under way
    assert desired_state(t, False) == IN_PROGRESS
    t.state = TaskState.SUCCEEDED
    assert desired_state(t, False) == IN_PROGRESS and desired_state(t, True) == DONE
    t.state = TaskState.CANCELLED
    assert desired_state(t, False) == CANCELED


def test_the_key_comes_from_zshrc_when_the_environment_has_none(tmp_path, monkeypatch):
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    rc = tmp_path / ".zshrc"
    rc.write_text("export LINEAR_API_KEY=old\nexport LINEAR_API_KEY='lin_api_new'\n")
    assert linear.api_key(rc) == "lin_api_new"


def test_a_mirrored_idea_is_told_to_ship_as_a_pull_request(tmp_path):
    plain = power_prompt("Fix it", tmp_path / "todo-fix", tmp_path)
    assert "pull request" not in plain
    brief = power_prompt("Fix it", tmp_path / "todo-fix", tmp_path,
                         ship={"identifier": "DEX-7", "url": "u", "repo": "/r", "branch": "dex/dex-7"})
    assert "do not merge into any checkout, and do not push" in brief
    assert "worktree add ~/.dex-power/todo-fix -b dex/dex-7 origin/main" in brief
    # The worktree is told how to get the checkout's symlinks (assets/, datasets/).
    assert f"{tmp_path}/.venv/bin/python {tmp_path}/scripts/link_worktree.py ~/.dex-power/todo-fix" in brief
    for section in ("## Summary", "## Findings", "## Reasoning", "## Changes", "## Testing"):
        assert section in brief
    assert "**do not edit it**" in brief and "skills\n   (`skills/`)" in brief
    assert "write no PR.md" in brief and "posts report.md to DEX-7" in brief


def test_ssh_remotes_are_pushed_over_https():
    assert ship.https_remote("git@github.com:radubools/dex.git") == "https://github.com/radubools/dex.git"
    assert ship.https_remote("/tmp/origin.git") == "/tmp/origin.git"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A checkout on `develop` with an `origin` (a bare repo), and a fake `gh`."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    for args in (("config", "user.email", "t@t"), ("config", "user.name", "t"), ("checkout", "-q", "-b", "main")):
        _git(work, *args)
    (work / "a.txt").write_text("a\n")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-qm", "a")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", "develop")
    _git(work, "checkout", "-q", "-b", "dex/dex-1", "origin/main")
    (work / "b.txt").write_text("b\n")
    _git(work, "add", "b.txt")
    _git(work, "commit", "-qm", "b")
    _git(work, "checkout", "-q", "develop")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\nif [ "$2" = list ]; then exit 0; fi\necho https://github.com/o/r/pull/9\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return work


async def test_a_finished_idea_ships_a_pull_request_comments_and_merges_into_develop(setup, config, repo):
    m, sync, fake = setup
    sync.mapping.repos = {"dex": str(repo)}
    (idea,) = await propose(m, "Add b")
    await sync.sync()
    directory = idea.output_dir(config.assets_dir, config.default_project)
    (directory / "report.md").write_text("## Summary\nAdds b.\n\n## Changes\n- `b.txt` — new file\n")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    r = await row(sync, idea)
    await ship.ship(sync, await m.tasks.get(idea.id), r)
    r = await row(sync, idea)
    assert r.ship["pr"] == "https://github.com/o/r/pull/9" and r.ship["develop"] == "merged"
    assert (r.issue_id, "https://github.com/o/r/pull/9") in fake.links
    assert any("Adds b." in body and "pull/9" in body for _, body in fake.comments)
    assert (repo / "b.txt").exists()  # merged into develop
    assert _git(repo, "branch", "--show-current") == "develop"
    assert "dex/dex-1" in _git(repo, "ls-remote", "--heads", "origin")
    await sync.sync()
    (issue,) = fake.issues.values()
    assert issue["stateId"] == STATES[DONE]


async def test_a_dirty_checkout_skips_the_merge_and_says_why(setup, config, repo):
    m, sync, fake = setup
    sync.mapping.repos = {"dex": str(repo)}
    (repo / "a.txt").write_text("dirty\n")  # someone's uncommitted edit in the checkout
    (idea,) = await propose(m, "Add b")
    await sync.sync()
    directory = idea.output_dir(config.assets_dir, config.default_project)
    (directory / "report.md").write_text("## Summary\nAdds b.\n")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    r = await row(sync, idea)
    assert r.ship["pr"] == "https://github.com/o/r/pull/9"  # the pull request stands
    assert r.ship["develop"] == "skipped"
    assert not (repo / "b.txt").exists()  # the merge was never attempted
    assert (repo / "a.txt").read_text() == "dirty\n"  # the local edit is untouched
    assert any("uncommitted changes" in body and "pull request stands" in body for _, body in fake.comments)


async def test_a_run_with_no_branch_reports_and_is_done(setup, config):
    m, sync, fake = setup
    (idea,) = await propose(m, "Nothing to do")
    await sync.sync()
    (idea.output_dir(config.assets_dir, config.default_project) / "report.md").write_text("Not needed.")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    assert (await row(sync, idea)).ship["done"] is True
    assert any("no pull request" in body and "Not needed." in body for _, body in fake.comments)


async def test_the_mirror_is_off_without_the_setting(setup):
    m, sync, fake = setup
    assert not await sync.enabled()
    await m.settings.set(linear.ENABLED, True)
    assert await sync.enabled()


async def test_an_idea_without_its_spec_is_not_mirrored(setup, config):
    m, sync, fake = setup
    (idea,) = await propose(m, "Lost")
    (idea.output_dir(config.assets_dir, config.default_project) / "SPEC.md").unlink()
    counts = await sync.sync()
    assert counts["created"] == 0 and counts["skipped, no spec"] == 1 and not fake.issues


def test_an_idea_about_dex_goes_to_dex_whatever_project_proposed_it():
    mapping = Mapping()
    t = Task(problem="p", title="t", slug="t", scope="power")
    t.project = "ml"
    assert linear.linear_project_for(t, "Change `src/dex/runner.py` so the queue ...", mapping) == "dex"
    assert linear.linear_project_for(t, "Fix `engine/stage.js` in ~/games", mapping) == "ml-workshop"
    assert linear.linear_project_for(t, "`~/dex/assets/romans` has no readings; `~/dex/assets/ml` has", mapping) == "ml-workshop"
    assert linear.linear_project_for(t, "dex's watcher misses events", mapping) == "dex"
    assert linear.linear_project_for(t, "dex's todos list has no filter", mapping) == "dex"
    assert linear.linear_project_for(t, "the dex planner never runs", mapping) == "dex"
    assert linear.linear_project_for(t, "`~/dex/ideas/ml/x` is empty", mapping) == "ml-workshop"
    assert linear.linear_project_for(t, "the indexer misses files in ~/games/public/assets", mapping) == "ml-workshop"
    t.project = "power"
    assert linear.linear_project_for(t, "anything", mapping) == "dex"
    t.project = "yoga"
    assert linear.linear_project_for(t, "src/dex/x.py", mapping) is None


async def test_each_issue_links_back_to_its_idea_in_dex(setup, config):
    m, sync, fake = setup
    sync.mapping.dex_url = "http://studio.ts.net:4318/"
    (idea,) = await propose(m, "Fix the parser")
    counts = await sync.sync()
    want = (f"http://studio.ts.net:4318/?project={config.default_project}&view=ideas"
            f"&package=ideas/{config.default_project}/{idea.slug}")
    (issue_id,) = fake.issues
    assert counts["linked"] == 1 and fake.links == [(issue_id, want)]
    assert f"[open in dex]({want})" in fake.issues[issue_id]["description"]
    assert strip_footer(fake.issues[issue_id]["description"])[1] == idea.id
    await sync.sync()
    assert len(fake.links) == 1  # linked once
    sync.mapping.dex_url = "http://elsewhere:4318"
    await sync.sync()
    assert fake.links[-1][1].startswith("http://elsewhere:4318/?project=")  # a new address is linked again


async def test_the_ideas_view_gets_each_ideas_issue(setup):
    m, sync, fake = setup
    a, b = await propose(m, "One", "Two")
    await sync.sync()
    issues = await LinearStore(m.tasks.db).issues_for([a.id, b.id, "nope"])
    assert set(issues) == {a.id, b.id}
    assert issues[a.id]["identifier"].startswith("DEX-") and issues[a.id]["url"].startswith("https://linear.app/")


def test_each_game_has_its_own_linear_project_and_ships_to_games():
    mapping = Mapping()
    assert {mapping.projects[p] for p in ("ml", "romans", "chinese", "games")} == {
        "ml-workshop", "romans", "chinese", "many-builders"}
    for project in ("ml-workshop", "romans", "chinese", "many-builders"):
        assert mapping.repo(project).name == "games"
        assert mapping.projects[mapping.homes[project]] == project


async def test_issues_move_to_the_project_their_dex_project_maps_to(setup):
    m, sync, fake = setup
    a, b = await propose(m, "Stays put", "About dex")
    sync.mapping.projects = {a.project: "games"}
    await sync.sync()
    store = LinearStore(m.tasks.db)
    await store.update(b.id, project="dex")  # routed to dex for its spec
    sync.mapping.projects = {a.project: "ml-workshop"}
    assert await sync.move_projects(dry_run=True) == [((await store.get(a.id)).identifier, "games", "ml-workshop")]
    assert (await store.get(a.id)).project == "games"
    moved = await sync.move_projects()
    assert [t for _, _, t in moved] == ["ml-workshop"]
    row = await store.get(a.id)
    assert row.project == "ml-workshop" and fake.issues[row.issue_id]["projectId"] == "p-ml"
    assert (await store.get(b.id)).project == "dex"
    assert await sync.move_projects() == []  # nothing left to move
    back = await sync.move_projects(to="games")  # the undo
    assert back and (await store.get(a.id)).project == "games"


async def test_a_rate_limit_on_links_pauses_linking_not_the_sync(setup):
    m, sync, fake = setup
    a, b = await propose(m, "One", "Two")
    fake.limit_links = 1
    counts = await sync.sync()
    assert counts["created"] == 2 and counts["linked"] == 1  # the second was refused; no error
    assert sync._links_paused_until > 0
    assert (await sync.sync())["linked"] == 0  # still waiting
    sync._links_paused_until = 0
    fake.limit_links = None
    assert (await sync.sync())["linked"] == 1


def test_the_dex_project_mirrors_to_linears_dex_and_issues_there_come_back_to_it():
    mapping = Mapping()
    assert mapping.projects["dex"] == "dex" == mapping.projects["power"]
    assert mapping.homes["dex"] == "dex"
    t = Task(problem="p", title="t", slug="t", scope="power")
    t.project = "romans"
    assert linear.linear_project_for(t, "Change `src/dex/runner.py`", mapping) == "dex"


async def test_each_idea_carries_its_issues_address(setup):
    m, sync, fake = setup
    (idea,) = await propose(m, "Named")
    await sync.sync()
    row = await LinearStore(m.tasks.db).get(idea.id)
    task = await m.tasks.get(idea.id)
    assert task.options["linear"] == row.url
    assert task.options["approval"] == "pending" and task.options["proposed"]  # the rest kept


LINEAR_FOOTER = ("\n\n---\n\n*Mirrored from dex: task* `{id}` *in project* `p` *· "
                 "[open in dex](<http://x:4318/?project=p&view=ideas&package=ideas/p/s>)*")


def test_the_footer_is_found_as_linear_gives_it_back():
    assert strip_footer("Body\n\nmore" + LINEAR_FOOTER.format(id="ab12cd")) == ("Body\n\nmore", "ab12cd")
    assert strip_footer("Body" + linear.footer(Task(problem="p", title="t", slug="s", id="ab12cd"))) == ("Body", "ab12cd")
    assert strip_footer("No footer --- here")[1] is None


async def test_linears_rewrite_of_a_spec_leaves_spec_md_alone_but_an_edit_lands(setup, config):
    m, sync, fake = setup
    (idea,) = await propose(m, "Format me")
    await sync.sync()
    spec_file = idea.output_dir(config.assets_dir, config.default_project) / "SPEC.md"
    before = spec_file.read_text(encoding="utf-8")
    (issue,) = fake.issues.values()
    body = strip_footer(issue["description"])[0]
    rewritten = body.replace("\n", " ").replace("- ", "* ") + LINEAR_FOOTER.format(id=idea.id)
    issue.update(description=rewritten, updatedAt=fake.tick())
    await sync.sync()
    assert spec_file.read_text(encoding="utf-8") == before  # formatting only: untouched
    issue.update(description="A new plan." + LINEAR_FOOTER.format(id=idea.id), updatedAt=fake.tick())
    await sync.sync()
    assert spec_file.read_text(encoding="utf-8") == "A new plan.\n"  # no footer in it


async def test_a_follow_up_that_answers_a_question_replies_to_it_and_is_done(setup, config):
    m, sync, fake = setup
    (idea,) = await propose(m, "Add tiles")
    await m.todos.decide(idea.id, "approved")
    await sync.sync()
    directory = idea.output_dir(config.assets_dir, config.default_project)
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=1765584000.0)
    await sync.store.update(idea.id, ship={"done": True, "pr": None})
    await sync.sync()
    (issue_id,) = fake.issues
    fake.thread.append((issue_id, "Why are the tiles still grey?", "2026-12-13T09:00:00.000Z", "Radu"))
    question = f"c-{len(fake.thread) - 1}"
    fake.move(issue_id, TODO)
    await sync.sync()
    fresh = await m.tasks.get(idea.id)
    assert "ANSWER.md" in (await linear_context(m.tasks, fresh, directory, sync.client())).read_text()
    assert reply_target(await m.tasks.get(idea.id)) == question

    # The run investigates and answers; it changes nothing.
    (directory / "ANSWER.md").write_text("They are grey until the story is installed.")
    (directory / "report.md").write_text("Answered the question.")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=1797000000.0)
    before = len(fake.comments)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    posted = list(zip(fake.comments[before:], fake.replies[before:]))
    assert posted == [((issue_id, "**dex's answer:**\n\nThey are grey until the story is installed."), question)]
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[IN_REVIEW]  # answered: waits for the operator
    # Its answer is dex's own, not a new request, next time round.
    assert from_dex({"body": posted[0][0][1]})


@pytest.fixture
def as_app(setup, monkeypatch, tmp_path):
    """dex signed in as its own Linear app, not with the operator's key."""
    monkeypatch.delenv("LINEAR_API_KEY")
    monkeypatch.setenv("LINEAR_CLIENT_ID", "cid")
    monkeypatch.setenv("LINEAR_CLIENT_SECRET", "secret")
    monkeypatch.setattr(linear, "TOKEN_FILE", tmp_path / "linear-token.json")
    monkeypatch.setattr(linear, "_ME", {})
    return setup


def test_the_environment_wins_over_zshrc_and_the_app_over_the_key(tmp_path, monkeypatch):
    zshrc = tmp_path / ".zshrc"
    zshrc.write_text("export LINEAR_API_KEY=lin_zsh\nexport LINEAR_CLIENT_ID=cid\nexport LINEAR_CLIENT_SECRET='s'\n")
    for name in ("LINEAR_API_KEY", "LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert linear.credentials(zshrc) == linear.AppCredentials("cid", "s")
    monkeypatch.setenv("LINEAR_API_KEY", "lin_env")
    assert linear.credentials(zshrc) == "lin_env"  # a test's key is never swapped for the app


async def test_dex_signs_in_as_its_app_with_one_token_kept(as_app):
    m, sync, fake = as_app
    (idea,) = await propose(m, "Fix it")
    await sync.sync()
    await sync.sync()
    assert fake.tokens == 1 and set(fake.auth) == {"Bearer app-token-1"}
    assert json.loads(linear.TOKEN_FILE.read_text())["access_token"] == "app-token-1"
    assert linear.TOKEN_FILE.stat().st_mode & 0o777 == 0o600


async def test_a_comment_of_the_operators_moves_the_issue_to_todo_and_dexs_do_not(as_app, config):
    m, sync, fake = as_app
    (idea,) = await propose(m, "Narrow the allowlist")
    await sync.sync()  # the first sync starts reading comments from now
    (issue_id,) = fake.issues
    fake.thread.append((issue_id, "**dex's answer:** looks like it", "2099-01-01T00:00:00.000Z", "dex"))
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[BACKLOG]
    assert (await m.tasks.get(idea.id)).approval != "approved"

    fake.thread.append((issue_id, "Will these still be auto-approved?", "2099-01-01T00:00:01.000Z", "Radu"))
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[TODO]
    assert (await m.tasks.get(idea.id)).approval == "approved"

    # Answered, it waits In Review; the operator's reply runs it again.
    directory = idea.output_dir(config.assets_dir, config.default_project)
    task = await m.tasks.get(idea.id)
    assert "Questions come first" in (await linear_context(m.tasks, task, directory, sync.client())).read_text()
    (directory / "ANSWER.md").write_text("They ask first, unless auto-approve is on.")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[IN_REVIEW]
    assert fake.thread[-1][3] == "dex"  # posted as dex's app user, not the operator
    await sync.sync()
    assert (await m.tasks.get(idea.id)).attempt == 1  # dex's own reply woke nothing

    fake.thread.append((issue_id, "Thanks, go ahead.", "2099-01-01T00:00:02.000Z", "Radu"))
    await sync.sync()
    fresh = await m.tasks.get(idea.id)
    assert fresh.state is TaskState.TODO and fresh.attempt == 2 and fresh.options["follow_up"] == "2"
    assert fake.issues[issue_id]["stateId"] == STATES[TODO]


async def test_with_the_operators_key_comments_move_nothing(setup):
    m, sync, fake = setup
    (idea,) = await propose(m, "Fix it")
    await sync.sync()
    (issue_id,) = fake.issues
    fake.thread.append((issue_id, "Hm?", "2099-01-01T00:00:00.000Z", "Radu"))
    await sync.sync()
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[BACKLOG]


async def test_a_comment_on_a_canceled_idea_brings_it_back_and_none_moves_one_in_progress(as_app):
    m, sync, fake = as_app
    rejected, running = await propose(m, "Rejected one", "Running one")
    await m.todos.decide(rejected.id, "rejected")
    await m.todos.decide(running.id, "approved")
    await sync.sync()
    await m.tasks.set_state(running.id, TaskState.RUNNING, started_at=2.0)
    await sync.sync()
    by_task = {r.task_id: r.issue_id for r in (await sync.store.rows()).values()}
    assert fake.issues[by_task[rejected.id]]["stateId"] == STATES[CANCELED]
    assert fake.issues[by_task[running.id]]["stateId"] == STATES[IN_PROGRESS]
    fake.thread += [(by_task[rejected.id], "Actually, do it.", "2099-01-01T00:00:00.000Z", "Radu"),
                    (by_task[running.id], "Also this.", "2099-01-01T00:00:01.000Z", "Radu")]
    await sync.sync()
    assert fake.issues[by_task[rejected.id]]["stateId"] == STATES[TODO]
    assert (await m.tasks.get(rejected.id)).approval == "approved"
    assert fake.issues[by_task[running.id]]["stateId"] == STATES[IN_PROGRESS]  # left to its run


async def test_a_comment_rejecting_the_task_cancels_it_with_a_reply(as_app, config):
    m, sync, fake = as_app
    (idea,) = await propose(m, "Rewrite the engine")
    await sync.sync()
    (issue_id,) = fake.issues
    fake.thread.append((issue_id, "No, we are not doing this. Rejected.", "2099-01-01T00:00:00.000Z", "Radu"))
    no = f"c-{len(fake.thread) - 1}"
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[TODO]  # the run reads it and decides

    directory = idea.output_dir(config.assets_dir, config.default_project)
    text = (await linear_context(m.tasks, await m.tasks.get(idea.id), directory, sync.client())).read_text()
    assert "REJECTED.md" in text and "A rejection ends it" in text
    (directory / "REJECTED.md").write_text("The operator rejected it outright.")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    assert (fake.comments[-1], fake.replies[-1]) == \
        ((issue_id, "**dex canceled this:** The operator rejected it outright."), no)
    assert fake.thread[-1][3] == "dex"
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[CANCELED]
    assert (await m.tasks.get(idea.id)).approval == "rejected"
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[CANCELED]  # dex's reply woke nothing

    # Changed their mind: a comment brings it back as a follow-up.
    fake.thread.append((issue_id, "On second thought, do it.", "2099-01-01T00:00:01.000Z", "Radu"))
    await sync.sync()
    fresh = await m.tasks.get(idea.id)
    assert fresh.attempt == 2 and fresh.approval == "approved"
    assert fake.issues[issue_id]["stateId"] == STATES[TODO]
    assert (directory / "previous" / "attempt-1" / "REJECTED.md").exists()


async def test_a_follow_up_that_only_answers_on_an_unmerged_branch_replies_not_ships(setup, config, repo):
    m, sync, fake = setup
    sync.mapping.repos = {"dex": str(repo)}
    (idea,) = await propose(m, "Add b")
    await m.todos.decide(idea.id, "approved")
    await sync.sync()
    (issue_id,) = fake.issues
    directory = idea.output_dir(config.assets_dir, config.default_project)
    (directory / "report.md").write_text("## Summary\nAdds b.\n")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    fake.limit_links = len(fake.links)  # Linear refuses the pull request's link: shipping goes on
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    r = await row(sync, idea)
    assert r.ship["done"] and r.ship["pr"] == "https://github.com/o/r/pull/9" and "tries" not in r.ship
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[DONE]

    # Its pull request is not merged; a question is asked, and the issue moved to Todo.
    fake.thread.append((issue_id, "Does b break a?", "2026-12-13T09:00:00.000Z", "Radu"))
    question = f"c-{len(fake.thread) - 1}"
    fake.move(issue_id, TODO)
    await sync.sync()
    fresh = await m.tasks.get(idea.id)
    assert fresh.attempt == 2
    assert (await row(sync, idea)).ship == {"since": _git(repo, "rev-parse", "dex/dex-1")}
    await linear_context(m.tasks, fresh, directory, sync.client())
    (directory / "ANSWER.md").write_text("No: b is a new file.")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=4.0)
    before = len(fake.comments)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    assert list(zip(fake.comments[before:], fake.replies[before:])) == \
        [((issue_id, "**dex's answer:**\n\nNo: b is a new file."), question)]  # no second pull request comment
    await sync.sync()
    assert fake.issues[issue_id]["stateId"] == STATES[IN_REVIEW]


def test_a_reply_names_an_option_by_number_or_says_its_own():
    from dex.linear import reply_answer
    options = ["Keep the allowlist", "Drop find too"]
    assert reply_answer("2", options) == "Drop find too"
    assert reply_answer(" option 1. ", options) == "Keep the allowlist"
    assert reply_answer("3", options) == "3"
    assert reply_answer("Neither: ask me first.", options) == "Neither: ask me first."


async def test_a_question_goes_to_the_issue_and_the_operators_reply_answers_it(as_app):
    from dex.linear import relay_question
    m, sync, fake = as_app
    (idea,) = await propose(m, "Narrow the allowlist")
    await m.todos.decide(idea.id, "approved")
    await sync.sync()
    (issue_id,) = fake.issues
    task = await m.tasks.get(idea.id)
    got: list[str] = []
    posted: dict = {}
    relay = asyncio.create_task(relay_question(m.tasks, task, "Which way?", ["Keep it", "Drop it"],
                                               got.append, posted, client=sync.client(), poll_s=0.01))
    for _ in range(100):
        if posted.get("id"):
            break
        await asyncio.sleep(0.01)
    body = fake.comments[-1][1]
    assert body.startswith("**dex has a question:**\n\nWhich way?\n\n1. Keep it\n2. Drop it")
    assert "view=ideas" in body and fake.thread[-1][3] == "dex"
    await asyncio.sleep(0.05)
    assert not got  # dex's own comment is not an answer
    fake.thread.append((issue_id, "2", "2099-01-01T00:00:00.000Z", "Radu"))
    await asyncio.wait_for(relay, 2)
    assert got == ["Drop it"] and posted["answered_by_linear"]
    assert f"c-{len(fake.thread) - 1}" in (await row(sync, idea)).seen_comments  # not news to a follow-up


async def test_a_question_answered_in_dex_says_so_on_the_issue(as_app, monkeypatch):
    from dex.linear import answered_in_dex
    m, sync, fake = as_app
    (idea,) = await propose(m, "Narrow the allowlist")
    await sync.sync()
    (issue_id,) = fake.issues
    real, transport = linear.Client, sync._transport
    monkeypatch.setattr(linear, "Client", lambda auth, *a, **k: real(auth, transport=transport))
    await answered_in_dex({"id": "c-7", "issue_id": issue_id}, "Keep it")
    assert (fake.comments[-1], fake.replies[-1]) == ((issue_id, "**Answered in dex:** Keep it"), "c-7")
    before = len(fake.comments)
    await answered_in_dex({"id": "c-7", "issue_id": issue_id, "answered_by_linear": True}, "Keep it")
    assert len(fake.comments) == before


# ------------------------------------------------- CHANGELOG.md, following main

async def test_a_branch_edit_to_the_changelog_is_taken_off_before_the_push(repo):
    _git(repo, "checkout", "-q", "dex/dex-1")
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n- b\n")
    _git(repo, "add", "CHANGELOG.md")
    _git(repo, "commit", "-qm", "changelog")
    _git(repo, "checkout", "-q", "develop")
    _git(repo, "fetch", "-q", "origin")
    assert await ship.keep_changelog_out(repo, "dex/dex-1")
    assert _git(repo, "diff", "--name-only", "origin/main", "dex/dex-1") == "b.txt"
    assert not await ship.keep_changelog_out(repo, "dex/dex-1")


def _merge_on_github(tmp_path, branch):
    """What the merge button does: a merge commit of `branch` on origin's main."""
    other = tmp_path / "github"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(other)], check=True, capture_output=True)
    for args in (("config", "user.email", "g@g"), ("config", "user.name", "g"), ("fetch", "-q", "origin", branch),
                 ("merge", "-q", "--no-ff", "-m", f"Merge {branch}", "FETCH_HEAD"), ("push", "-q", "origin", "main")):
        _git(other, *args)


async def test_a_merged_pull_request_reaches_main_and_develop(setup, config, repo, tmp_path):
    m, sync, fake = setup
    sync.mapping.repos = {"dex": str(repo)}
    (idea,) = await propose(m, "Add b")
    await sync.sync()
    directory = idea.output_dir(config.assets_dir, config.default_project)
    (directory / "report.md").write_text("## Summary\nAdds b.\n")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    follow = upstream.Upstream(sync)
    await follow.follow(repo)
    assert not (await row(sync, idea)).ship.get("landed")  # not merged on GitHub yet

    _merge_on_github(tmp_path, "dex/dex-1")
    await follow.follow(repo)
    assert (await row(sync, idea)).ship["landed"]
    assert _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "origin/main")
    assert "CHANGELOG.md" not in _git(repo, "ls-tree", "--name-only", "origin/main")
    assert subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", "main", "develop"]).returncode == 0
    assert _git(repo, "branch", "--show-current") == "develop"


async def test_a_main_that_would_conflict_leaves_develop_alone(setup, repo, tmp_path):
    m, sync, fake = setup
    sync.mapping.repos = {"dex": str(repo)}
    (repo / "a.txt").write_text("develop's a\n")
    _git(repo, "commit", "-qam", "develop edits a")
    other = tmp_path / "github"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(other)], check=True, capture_output=True)
    (other / "a.txt").write_text("main's a\n")
    for args in (("config", "user.email", "g@g"), ("config", "user.name", "g"), ("commit", "-qam", "main edits a"),
                 ("push", "-q", "origin", "main")):
        _git(other, *args)
    before = _git(repo, "rev-parse", "develop")
    await upstream.Upstream(sync).follow(repo)
    assert _git(repo, "rev-parse", "develop") == before and _git(repo, "status", "--porcelain") == ""
    assert _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "origin/main")  # main still follows
    assert (await m.settings.get(upstream.BLOCKED))[str(repo)] == _git(repo, "rev-parse", "main")


async def _shipped(m, sync, config, repo):
    sync.mapping.repos = {"dex": str(repo)}
    (idea,) = await propose(m, "Add b")
    await sync.sync()
    directory = idea.output_dir(config.assets_dir, config.default_project)
    (directory / "report.md").write_text("## Summary\nAdds b.\n")
    await m.tasks.set_state(idea.id, TaskState.SUCCEEDED, finished_at=3.0)
    await ship.ship(sync, await m.tasks.get(idea.id), await row(sync, idea))
    return idea


def _on_github_main(tmp_path, name, text, message):
    other = tmp_path / f"github-{message.replace(' ', '-')}"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(other)], check=True, capture_output=True)
    (other / name).write_text(text)
    for args in (("config", "user.email", "g@g"), ("config", "user.name", "g"), ("add", name),
                 ("commit", "-qm", message), ("push", "-q", "origin", "main")):
        _git(other, *args)


def _on_branch(repo, name, text):
    _git(repo, "checkout", "-q", "dex/dex-1")
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"branch edits {name}")
    _git(repo, "push", "-q", "origin", "dex/dex-1")
    _git(repo, "checkout", "-q", "develop")


def _contains(repo, ancestor, ref):
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, ref]).returncode == 0


async def test_an_open_pull_request_is_brought_up_to_main(setup, config, repo, tmp_path):
    m, sync, fake = setup
    await _shipped(m, sync, config, repo)
    _on_github_main(tmp_path, "c.txt", "c\n", "main adds c")
    await upstream.Upstream(sync).follow(repo)
    _git(repo, "fetch", "-q", "origin")
    assert _contains(repo, "origin/main", "origin/dex/dex-1")


async def test_a_changelog_only_conflict_takes_mains_copy(setup, config, repo, tmp_path):
    m, sync, fake = setup
    await _shipped(m, sync, config, repo)
    _on_branch(repo, "CHANGELOG.md", "# Changelog\n\n- branch\n")
    _on_github_main(tmp_path, "CHANGELOG.md", "# Changelog\n\n- main\n", "main changelog")
    await upstream.Upstream(sync).follow(repo)
    _git(repo, "fetch", "-q", "origin")
    assert _contains(repo, "origin/main", "origin/dex/dex-1")
    assert _git(repo, "show", "origin/dex/dex-1:CHANGELOG.md") == "# Changelog\n\n- main"


async def test_a_real_conflict_starts_one_follow_up_to_resolve_it(setup, config, repo, tmp_path):
    m, sync, fake = setup
    idea = await _shipped(m, sync, config, repo)
    _on_branch(repo, "a.txt", "branch's a\n")
    _on_github_main(tmp_path, "a.txt", "main's a\n", "main edits a")
    before = _git(repo, "rev-parse", "origin/dex/dex-1")
    follow = upstream.Upstream(sync)
    await follow.follow(repo)
    task = await m.tasks.get(idea.id)
    assert task.state is TaskState.TODO and task.attempt == 2 and task.approval == "approved"
    assert "conflicts in `a.txt`" in task.options["follow_up_request"]
    assert (await row(sync, idea)).ship["conflict_main"] == _git(repo, "rev-parse", "origin/main")
    assert _git(repo, "rev-parse", "origin/dex/dex-1") == before  # nothing pushed
    assert any("conflicts in `a.txt`" in body for _, body in fake.comments)
    text = linear.followup_text(task, await row(sync, idea), {"comments": [], "description": ""}, "", None, set(),
                                True, task.options["follow_up_request"])
    assert "dex started this attempt itself" in text and "conflicts in `a.txt`" in text


def test_a_pull_request_carries_the_issue_and_the_report(tmp_path):
    task = Task(problem="", id="abc123", title="Add b", slug="todo-add-b", project="dex")
    r = linear.Row("t1", "i1", "DEX-1", "https://linear.app/x/issue/DEX-1", "dex", None, None, 0, None, 0, {})
    (tmp_path / "SPEC.md").write_text("**TL;DR:** b is missing.\n\n**Severity:** low.\n\nDetails." + linear.footer(task))
    body = ship.pr_body(task, r, tmp_path, "## Summary\nAdds b.")
    assert body.startswith("# The issue\n\n**TL;DR:** b is missing.")
    assert "Details.\n\n# What was done\n\n## Summary\nAdds b." in body and "Mirrored from dex" not in body
    assert "Linear: [DEX-1](https://linear.app/x/issue/DEX-1)" in body


async def test_an_open_pull_requests_text_is_rewritten_when_it_ships_again(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin2"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/sh\nif [ "$2" = list ]; then echo https://github.com/o/r/pull/9; exit 0; fi\n'
                  f'if [ "$2" = edit ]; then cp "$5" {tmp_path}/edited.md; fi\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    task = Task(problem="", id="abc123", title="Add b", slug="todo-add-b", project="dex")
    r = linear.Row("t1", "i1", "DEX-1", "u", "dex", None, None, 0, None, 0, {})
    assert await ship._pull_request(tmp_path, task, r, "dex/dex-1", "new text") == "https://github.com/o/r/pull/9"
    assert (tmp_path / "edited.md").read_text() == "new text"

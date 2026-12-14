"""Shipping a finished idea: a pull request, a note on its Linear issue, and
the repository's local `develop` (design/32_linear.md).

The run (a power task, told so by prompts.power_prompt) leaves its work
committed on `dex/<issue>` in a worktree cut from `origin/main`, and the pull
request's text in `report.md` in its directory. Then, in this order:

1. the branch is pushed (over HTTPS with `gh`'s credentials: dex-api's
   environment has no SSH agent) and a pull request opened against `main`, or
   the open one found;
2. the pull request is linked on the issue and its text posted there as a
   comment, and the issue is marked shipped, which moves it to Done;
3. the branch is merged into the checkout's `develop`, last, because in dex's
   own repository that reloads this server. The merge runs in its own session
   so a reload cannot cut it short; `settle_merges` reads its outcome after.

A run that changed nothing, or a project with no repository, ships its report
as the comment and goes to Done with no pull request. A run that answered
a question asked on the issue (`ANSWER.md`) and changed nothing posts the answer as a reply
to that question, in place of that comment, and the issue waits In Review; a run that
found a comment rejecting the task (`REJECTED.md`) replies with that and the issue goes to
Canceled, with nothing pushed; beside a pull
request (a change was made too), the answer is posted and the issue goes to Done.
"""

from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .linear import (ANSWERED, CANCELED_NOTE, REJECTED, Client, LinearError, Row, answer_text, branch_name, comment,
                     reply_target, strip_footer)

if TYPE_CHECKING:
    from .linear import LinearSync
    from .models import Task

log = logging.getLogger("dex.ship")

DEVELOP = "develop"
BASE = "main"
CHANGELOG = "CHANGELOG.md"
#: A push or a pull request that keeps failing is given up on after this many ticks.
MAX_TRIES = 3


async def run(*args: str, cwd: Path | None = None, new_session: bool = False) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=new_session)
    out, _ = await proc.communicate()
    return proc.returncode or 0, out.decode(errors="replace").strip()


async def git(repo: Path, *args: str) -> tuple[int, str]:
    return await run("git", "-C", str(repo), *args)


def https_remote(url: str) -> str:
    """git@github.com:owner/repo.git -> https://github.com/owner/repo.git."""
    m = re.match(r"^(?:ssh://)?git@github\.com[:/](.+?)(?:\.git)?$", url.strip())
    return f"https://github.com/{m.group(1)}.git" if m else url.strip()


async def push(repo: Path, refspec: str) -> tuple[int, str]:
    """Push to origin over HTTPS with `gh`'s credentials (dex-api has no SSH agent)."""
    _, origin = await git(repo, "remote", "get-url", "origin")
    return await run("git", "-C", str(repo), "-c", "credential.helper=",
                     "-c", "credential.helper=!gh auth git-credential", "push", https_remote(origin), refspec)


async def keep_changelog_out(repo: Path, branch: str) -> bool:
    """Take an edit to CHANGELOG.md off `branch`, in a commit of its own.

    Every branch that adds to the changelog conflicts with every other one; the
    Linear issue is the change's record. True when there was one to take off.
    """
    _, base = await git(repo, "merge-base", f"origin/{BASE}", branch)
    code, _ = await git(repo, "diff", "--quiet", base.strip(), branch, "--", CHANGELOG)
    if code == 0:
        return False
    with tempfile.TemporaryDirectory(prefix="dex-changelog-") as tmp:
        work = Path(tmp) / "w"
        _, listed = await git(repo, "worktree", "list", "--porcelain")
        held = _worktree_of(listed, branch)
        if held is None:
            code, out = await git(repo, "worktree", "add", "--quiet", str(work), branch)
            if code != 0:
                raise RuntimeError(f"could not check out {branch}: {out[-300:]}")
        here = held or work
        try:
            code, _ = await git(here, "cat-file", "-e", f"{base.strip()}:{CHANGELOG}")
            if code == 0:
                await git(here, "checkout", base.strip(), "--", CHANGELOG)
                await git(here, "add", CHANGELOG)
            else:
                await git(here, "rm", "--quiet", "--cached", "--ignore-unmatch", CHANGELOG)
                (here / CHANGELOG).unlink(missing_ok=True)
            code, out = await git(here, "-c", "user.name=dex", "-c", "user.email=dex@localhost", "commit",
                                  "--quiet", "--no-verify", "-m",
                                  f"Leave {CHANGELOG} to main: dex writes the entry when this lands",
                                  "--", CHANGELOG)
            if code != 0:
                raise RuntimeError(f"could not take {CHANGELOG} off {branch}: {out[-300:]}")
        finally:
            if held is None:
                await git(repo, "worktree", "remove", "--force", str(work))
    log.info("took %s off %s", CHANGELOG, branch)
    return True


def _worktree_of(porcelain: str, branch: str) -> Path | None:
    path = None
    for line in porcelain.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{branch}" and path is not None:
            return path
    return None


def pr_text(task: Task, directory: Path) -> str:
    # report.md is the pull request's text; PR.md, from runs before 2026-12-13.
    for name in ("report.md", "PR.md"):
        try:
            text = (directory / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    return (task.error or "").strip() or "The run left no report.md."


async def ship(sync: LinearSync, task: Task, row: Row) -> None:
    client = sync.client()
    try:
        await _ship(sync, client, task, row)
    except Exception:
        log.exception("could not ship %s", task.slug)
        state = dict(row.ship)
        state["tries"] = int(state.get("tries", 0)) + 1
        if state["tries"] >= MAX_TRIES:
            state["done"] = True
            state["error"] = "shipping failed; see dex's log"
            await comment(client, row.issue_id, "dex could not ship this run after "
                          f"{MAX_TRIES} tries; its branch, if any, is `{branch_name(row.identifier)}`.")
        await sync.store.update(task.id, ship=state)
    finally:
        await client.close()
        sync.wake()


async def _ship(sync: LinearSync, client: Client, task: Task, row: Row) -> None:
    cfg = sync.m.config
    directory = task.output_dir(cfg.assets_dir, cfg.default_project)
    text = pr_text(task, directory)
    repo = sync.mapping.repo(row.project or "")
    branch = branch_name(row.identifier)
    state: dict[str, Any] = dict(row.ship)

    rejected = answer_text(directory, REJECTED)
    if rejected:
        # The operator said not to do it: nothing is pushed, whatever the run left.
        await comment(client, row.issue_id, f"{CANCELED_NOTE} {rejected}", reply_to=reply_target(task))
        await sync.m.tasks.set_option(task.id, "approval", "rejected")
        state.update(done=True, pr=None, rejected=True)
        await sync.store.update(task.id, ship=state)
        return

    reason = None
    if repo is None:
        reason = "this project has no repository to open one in"
    else:
        code, _ = await git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        if code != 0:
            reason = f"the run left no branch `{branch}`"
        else:
            await git(repo, "fetch", "--quiet", "origin", BASE)
            _, ahead = await git(repo, "rev-list", "--count", f"origin/{BASE}..{branch}")
            if ahead.strip() in ("", "0"):
                reason = f"`{branch}` has no commits beyond `{BASE}`"
            elif state.get("since"):
                # A follow-up on a branch an earlier attempt left (its pull
                # request not merged yet): only commits of its own are a change.
                _, head = await git(repo, "rev-parse", f"refs/heads/{branch}")
                if head.strip() == state["since"]:
                    reason = f"no new commits on `{branch}` since the last attempt"
    if reason:
        answered = await _answer(client, task, row, directory)
        if not answered:
            await comment(client, row.issue_id, f"dex finished this, with no pull request: {reason}.\n\n{text}")
        # Answers and no change: In Review, until the operator says go (Todo).
        state.update(done=True, pr=None, review=answered)
        await sync.store.update(task.id, ship=state)
        return

    assert repo is not None
    await keep_changelog_out(repo, branch)
    code, out = await push(repo, f"{branch}:{branch}")
    if code != 0:
        raise RuntimeError(f"push failed: {out[-500:]}")

    url = await _pull_request(repo, task, row, branch, pr_body(task, row, directory, text))
    try:
        await client.gql("""mutation($issueId: String!, $url: String!, $title: String) {
          attachmentLinkURL(issueId: $issueId, url: $url, title: $title) { success } }""",
                         {"issueId": row.issue_id, "url": url, "title": "Pull request"})
    except LinearError as exc:
        # Linear's GitHub integration links the pull request by its branch on
        # its own, and Linear refuses a second link to it: the comment carries it.
        log.info("%s: Linear would not link %s (%s)", row.identifier, url, exc)
    await comment(client, row.issue_id, f"**Pull request:** {url}\n\n{text}")
    await _answer(client, task, row, directory)
    state.update(done=True, pr=url, branch=branch)
    await sync.store.update(task.id, ship=state)
    sync.wake()
    await merge_into_develop(sync, client, task, row, repo, branch, state)


async def _answer(client: Client, task: Task, row: Row, directory: Path) -> bool:
    """A follow-up's ANSWER.md, as a reply to the question it answers."""
    answer = answer_text(directory)
    if not answer:
        return False
    await comment(client, row.issue_id, f"{ANSWERED}\n\n{answer}", reply_to=reply_target(task))
    return True


def pr_body(task: Task, row: Row, directory: Path, report: str) -> str:
    """The pull request's text: the issue (its SPEC.md, which opens with the
    TL;DR, as on the Linear issue), then what the run did (report.md)."""
    try:
        spec = strip_footer((directory / "SPEC.md").read_text(encoding="utf-8"))[0].strip()
    except OSError:
        spec = ""
    issue = f"# The issue\n\n{spec}\n\n# What was done\n\n" if spec else ""
    return f"{issue}{report}\n\n---\nLinear: [{row.identifier}]({row.url}) · dex task `{task.id}`"


async def _pull_request(repo: Path, task: Task, row: Row, branch: str, body: str) -> str:
    """The open pull request for `branch`, its text brought up to date, or a new one."""
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as handle:
        handle.write(body)
    try:
        code, out = await run("gh", "pr", "list", "--head", branch, "--state", "open", "--json", "url",
                              "--jq", ".[0].url", cwd=repo)
        if code == 0 and out.startswith("http"):
            url = out.splitlines()[0]
            code, out = await run("gh", "pr", "edit", url, "--body-file", handle.name, cwd=repo)
            if code != 0:
                log.info("%s: could not update %s's text: %s", row.identifier, url, out[-300:])
            return url
        code, out = await run("gh", "pr", "create", "--base", BASE, "--head", branch,
                              "--title", f"{row.identifier}: {task.title}", "--body-file", handle.name, cwd=repo)
    finally:
        Path(handle.name).unlink(missing_ok=True)
    found = re.search(r"https://github\.com/\S+/pull/\d+", out)
    if code != 0 or not found:
        raise RuntimeError(f"gh pr create failed: {out[-500:]}")
    return found.group(0)


MERGE = (
    "git fetch --quiet origin {base} && (git merge --quiet --no-edit origin/{base} || git merge --abort); "
    "git merge --no-ff --no-edit -m 'Merge {branch} into {develop}' {branch} || {{ git merge --abort; exit 3; }}"
)


async def merge_into_develop(sync: LinearSync, client: Client, task: Task, row: Row, repo: Path,
                             branch: str, state: dict[str, Any]) -> None:
    """The branch into the checkout's `develop`: the local dex runs every
    shipped change before its pull request is reviewed."""
    _, current = await git(repo, "branch", "--show-current")
    if current != DEVELOP:
        state["develop"] = "skipped"
        await sync.store.update(task.id, ship=state)
        await comment(client, row.issue_id, f"Not merged locally: `{repo}` is on `{current or 'a detached HEAD'}`, "
                      f"not `{DEVELOP}`.")
        return
    # The checkout is a human's or another task's working tree: a merge landing
    # on uncommitted edits fails confusingly or rewrites history mid-edit.
    _, dirty = await git(repo, "status", "--porcelain")
    if dirty:
        state["develop"] = "skipped"
        await sync.store.update(task.id, ship=state)
        await comment(client, row.issue_id, f"Not merged locally: `{repo}` has uncommitted changes; "
                      f"the pull request stands, merge it yourself once they are committed or stashed.")
        return
    state["develop"] = "merging"
    await sync.store.update(task.id, ship=state)
    code, out = await run("sh", "-c", MERGE.format(base=BASE, branch=branch, develop=DEVELOP),
                          cwd=repo, new_session=True)
    await _merged(sync, client, task.id, row, code == 0, out)


async def _merged(sync: LinearSync, client: Client, task_id: str, row: Row, ok: bool, out: str = "") -> None:
    fresh = await sync.store.get(task_id)
    state = dict(fresh.ship if fresh else row.ship)
    state["develop"] = "merged" if ok else "conflict"
    await sync.store.update(task_id, ship=state)
    if not ok:
        await comment(client, row.issue_id, f"Could not merge `{state.get('branch')}` into the local `{DEVELOP}`; "
                      f"the pull request stands.\n\n```\n{out[-1500:]}\n```")


async def settle_merges(sync: LinearSync) -> None:
    """Merges a reload interrupted the wait for: read from git how they ended."""
    for task_id, row in (await sync.store.rows()).items():
        if row.ship.get("develop") != "merging":
            continue
        repo = sync.mapping.repo(row.project or "")
        if repo is None:
            continue
        if (repo / ".git" / "MERGE_HEAD").exists():
            continue  # still under way
        code, _ = await git(repo, "merge-base", "--is-ancestor", row.ship.get("branch") or branch_name(row.identifier),
                            DEVELOP)
        client = sync.client()
        try:
            await _merged(sync, client, task_id, row, code == 0, "the merge did not land")
        finally:
            await client.close()

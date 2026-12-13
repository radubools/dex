"""Following GitHub's `main` in the local checkouts (design/32_linear.md).

GitHub cannot reach this computer: when the operator merges a pull request
there, only GitHub's `main` moves. Each minute, from the Linear loop, for each
repository ideas ship to:

1. `origin/main` is fetched, and the local `main` fast-forwarded to it (never
   moved if it has commits of its own);
2. a shipped idea whose branch is now in `origin/main` has landed
   (`ship.landed`): it is no longer followed. Its record is the Linear issue;
   branches never touch CHANGELOG.md (ship.keep_changelog_out);
3. each open pull request's branch is brought up to `origin/main`: `main`
   merged into it and pushed (never forced). A conflict only in CHANGELOG.md
   takes main's copy; any other starts an approved follow-up attempt asked to
   resolve it (`LinearSync._follow_up` with a `request`), once for each `main`.
   A pull request merged by squashing or closed on GitHub is no longer followed;
4. `main` is merged into the checkout's `develop`, when git says beforehand
   that it merges cleanly; in its own session, since in dex's repository that
   reloads this server. One that would conflict is left alone, logged, and
   noted on the issues that just landed; it is not tried again until `main`
   moves.

Nothing runs while a ship is under way, or while a repository is mid-merge or
not on `develop`.
"""

from __future__ import annotations

import logging
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .linear import Client, comment
from .ship import BASE, CHANGELOG, DEVELOP, _worktree_of, git, push, run

if TYPE_CHECKING:
    from .linear import LinearSync, Row
    from .models import Task

log = logging.getLogger("dex.upstream")

EVERY_S = 60.0
#: The `origin/main` a repository's develop merge last refused, by repository.
BLOCKED = "upstream:blocked"

MERGE = f"git merge --no-ff --no-edit -m 'Merge {BASE} into {DEVELOP}' {BASE} || {{ git merge --abort; exit 3; }}"


class Upstream:
    def __init__(self, sync: LinearSync) -> None:
        self.sync = sync
        self._at = 0.0

    async def tick(self, *, force: bool = False) -> None:
        if not force and time.monotonic() - self._at < EVERY_S:
            return
        self._at = time.monotonic()
        repos = {Path(p).expanduser() for p in self.sync.mapping.repos.values() if p}
        for repo in sorted(repos):
            try:
                await self.follow(repo)
            except Exception:
                log.exception("could not follow %s's main", repo)

    async def follow(self, repo: Path) -> None:
        if not (repo / ".git").exists():
            return
        _, current = await git(repo, "branch", "--show-current")
        if current != DEVELOP or (repo / ".git" / "MERGE_HEAD").exists():
            return
        code, out = await git(repo, "fetch", "--quiet", "origin", BASE)
        if code != 0:
            log.info("%s: could not fetch %s: %s", repo, BASE, out[-200:])
            return
        landed = await self._landed(repo)
        for row in landed:
            await self.sync.store.update(row.task_id, ship={**row.ship, "landed": True})
        await self._fast_forward(repo)
        await self._update_pull_requests(repo)
        await self._merge_into_develop(repo, landed)

    async def _fast_forward(self, repo: Path) -> None:
        code, _ = await git(repo, "merge-base", "--is-ancestor", BASE, f"origin/{BASE}")
        if code != 0:
            log.info("%s: local %s has commits origin/%s lacks; left alone", repo, BASE, BASE)
            return
        _, old = await git(repo, "rev-parse", BASE)
        _, new = await git(repo, "rev-parse", f"origin/{BASE}")
        if old != new:
            await git(repo, "update-ref", "-m", f"dex: fast-forward to origin/{BASE}", f"refs/heads/{BASE}", new, old)
            log.info("%s: %s fast-forwarded to %s", repo, BASE, new[:8])

    async def _landed(self, repo: Path) -> list[Row]:
        """Shipped ideas of this repository whose branch is now in origin/main."""
        found = []
        for row in (await self.sync.store.rows()).values():
            state = row.ship
            if not state.get("pr") or state.get("landed") or not state.get("branch"):
                continue
            if self.sync.mapping.repo(row.project or "") != repo:
                continue
            code, _ = await git(repo, "merge-base", "--is-ancestor", f"refs/heads/{state['branch']}",
                                f"origin/{BASE}")
            if code == 0:
                found.append(row)
        return found

    async def _update_pull_requests(self, repo: Path) -> None:
        """Each open pull request's branch brought up to `origin/main`."""
        from .models import TaskState  # noqa: PLC0415

        for row in (await self.sync.store.rows()).values():
            state = row.ship
            if not state.get("pr") or state.get("landed") or state.get("closed") or not state.get("branch"):
                continue
            if self.sync.mapping.repo(row.project or "") != repo:
                continue
            task = await self.sync.m.tasks.get(row.task_id)
            if task is None or task.state is not TaskState.SUCCEEDED:
                continue  # a run is on it, or will be: it merges main itself
            try:
                await self._update_one(repo, row, task)
            except Exception:
                log.exception("%s: could not bring %s up to %s", repo, state["branch"], BASE)

    async def _update_one(self, repo: Path, row: Row, task: Task) -> None:
        branch, state = row.ship["branch"], dict(row.ship)
        code, out = await run("gh", "pr", "view", row.ship["pr"], "--json", "state", "--jq", ".state", cwd=repo)
        # gh may print a hint around the state (its stderr is in `out` too).
        found = {line.strip() for line in out.splitlines()} & {"MERGED", "CLOSED"}
        if code == 0 and found:
            # Merged here would have landed (_landed): this one was squashed, or closed.
            if "MERGED" in found:
                state["landed"] = True
            else:
                state["closed"] = True
            await self.sync.store.update(row.task_id, ship=state)
            return
        code, _ = await git(repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        if code != 0:
            return
        remote = f"origin/{branch}"
        code, _ = await git(repo, "merge-base", "--is-ancestor", f"origin/{BASE}", remote)
        if code == 0:
            return  # up to date
        _, main = await git(repo, "rev-parse", f"origin/{BASE}")
        if state.get("conflict_main") == main:
            return  # a follow-up was started for this main already
        _, listed = await git(repo, "worktree", "list", "--porcelain")
        held = _worktree_of(listed, branch)
        if held is not None:
            _, dirty = await git(held, "status", "--porcelain", "--untracked-files=no")
            if dirty.strip():
                log.info("%s: %s has uncommitted changes in %s; not updated", repo, branch, held)
                return
        with tempfile.TemporaryDirectory(prefix="dex-pr-") as tmp:
            work = held or Path(tmp) / "w"
            if held is None:
                code, out = await git(repo, "worktree", "add", "--quiet", str(work), branch)
                if code != 0:
                    log.info("%s: could not check out %s: %s", repo, branch, out[-200:])
                    return
            try:
                await self._merge_main_into(repo, row, task, work, branch, remote, main, state)
            finally:
                if held is None:
                    await git(repo, "worktree", "remove", "--force", str(work))

    async def _merge_main_into(self, repo: Path, row: Row, task: Task, work: Path, branch: str, remote: str,
                               main: str, state: dict) -> None:
        # The branch as GitHub has it: a local one behind it is moved up first.
        code, _ = await git(work, "merge-base", "--is-ancestor", "HEAD", remote)
        if code == 0:
            await git(work, "reset", "--quiet", "--hard", remote)
        else:
            code, _ = await git(work, "merge-base", "--is-ancestor", remote, "HEAD")
            if code != 0:
                log.info("%s: local %s and %s have parted; not updated", repo, branch, remote)
                return
        who = ("-c", "user.name=dex", "-c", "user.email=dex@localhost")
        code, out = await git(work, *who, "merge", "--no-edit", "-m", f"Merge {BASE} into {branch}", f"origin/{BASE}")
        if code != 0:
            _, unmerged = await git(work, "diff", "--name-only", "--diff-filter=U")
            conflicted = [f for f in unmerged.splitlines() if f]
            if conflicted and set(conflicted) <= {CHANGELOG}:
                # Branches leave the changelog to main: main's copy is the one.
                await git(work, "checkout", "--theirs", "--", CHANGELOG)
                await git(work, "add", CHANGELOG)
                code, out = await git(work, *who, "commit", "--quiet", "--no-verify", "--no-edit")
            if code != 0:
                await git(work, "merge", "--abort")
                await self._conflict(row, task, branch, conflicted, main, state)
                return
        code, out = await push(repo, f"{branch}:{branch}")
        if code != 0:
            log.info("%s: could not push %s: %s", repo, branch, out[-300:])
            return
        log.info("%s: %s brought up to %s %s", repo, branch, BASE, main[:8])

    async def _conflict(self, row: Row, task: Task, branch: str, files: list[str], main: str, state: dict) -> None:
        """Conflicts git can't settle: an approved follow-up attempt to resolve them."""
        listed = ", ".join(f"`{f}`" for f in files) or "some files"
        request = (f"Bring `{branch}` up to date with `{BASE}`: merging `origin/{BASE}` into it conflicts in "
                   f"{listed}. Resolve the conflicts keeping what both sides meant, run the tests, and commit the "
                   f"merge on `{branch}`. Change nothing else.")
        client = self.sync.client()
        try:
            await self.sync._follow_up(task, client, row, request=request, ship={"conflict_main": main})
        finally:
            await client.close()
        log.info("%s: %s conflicts with %s in %s; follow-up started", row.identifier, branch, BASE, listed)

    async def _merge_into_develop(self, repo: Path, landed: list[Row]) -> None:
        code, _ = await git(repo, "merge-base", "--is-ancestor", BASE, DEVELOP)
        if code == 0:
            return
        _, head = await git(repo, "rev-parse", BASE)
        blocked = dict(await self.sync.m.settings.get(BLOCKED, {}) or {})
        if blocked.get(str(repo)) == head:
            return
        code, out = await git(repo, "merge-tree", "--write-tree", "--name-only", DEVELOP, BASE)
        if code != 0:
            conflicted = [line for line in out.splitlines()[1:] if line and not line.startswith(("Auto-merging",
                                                                                                "CONFLICT"))]
            blocked[str(repo)] = head
            await self.sync.m.settings.set(BLOCKED, blocked)
            log.warning("%s: %s would not merge cleanly into %s (%s); left for the operator",
                        repo, BASE, DEVELOP, ", ".join(conflicted) or "conflict")
            await self._note(landed, f"`{BASE}` now has this, but merging it into the local `{DEVELOP}` of "
                             f"`{repo}` would conflict in {', '.join(f'`{c}`' for c in conflicted) or 'some files'}; "
                             "dex left it for you.")
            return
        code, out = await run("sh", "-c", MERGE, cwd=repo, new_session=True)
        if code != 0:
            blocked[str(repo)] = head
            await self.sync.m.settings.set(BLOCKED, blocked)
            log.warning("%s: merging %s into %s failed: %s", repo, BASE, DEVELOP, out[-300:])
            await self._note(landed, f"Merging `{BASE}` into the local `{DEVELOP}` of `{repo}` failed:\n\n"
                             f"```\n{out[-1000:]}\n```")
        else:
            log.info("%s: %s merged into %s", repo, BASE, DEVELOP)

    async def _note(self, rows: list[Row], text: str) -> None:
        if not rows:
            return
        client: Client = self.sync.client()
        try:
            for row in rows:
                await comment(client, row.issue_id, text)
        finally:
            await client.close()


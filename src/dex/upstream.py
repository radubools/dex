"""Following GitHub's `main` in the local checkouts (design/32_linear.md).

GitHub cannot reach this computer: when the operator merges a pull request
there, only GitHub's `main` moves. Each minute, from the Linear loop, for each
repository ideas ship to:

1. `origin/main` is fetched, and the local `main` fast-forwarded to it (never
   moved if it has commits of its own);
2. a shipped idea whose branch is now in `origin/main` has landed: its PR.md's
   `## Changelog` entry is written into CHANGELOG.md on `main` (if it keeps one), in one commit
   for all that landed together, and pushed (branches never touch the file:
   ship.keep_changelog_out);
3. `main` is merged into the checkout's `develop`, when git says beforehand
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
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from .linear import Client, comment
from .ship import BASE, CHANGELOG, DEVELOP, changelog_entry, git, pr_text, push, run

if TYPE_CHECKING:
    from .linear import LinearSync, Row

log = logging.getLogger("dex.upstream")

EVERY_S = 60.0
#: The `origin/main` a repository's develop merge last refused, by repository.
BLOCKED = "upstream:blocked"
#: Times a landed idea's changelog push is tried before it is given up on.
MAX_TRIES = 3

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
        if landed:
            await self._write_changelog(repo, landed)
            await git(repo, "fetch", "--quiet", "origin", BASE)
        await self._fast_forward(repo)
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

    async def _write_changelog(self, repo: Path, landed: list[Row]) -> None:
        cfg = self.sync.m.config
        entries: list[tuple[Row, str]] = []
        for row in landed:
            task = await self.sync.m.tasks.get(row.task_id)
            text = pr_text(task, task.output_dir(cfg.assets_dir, cfg.default_project)) if task else ""
            entries.append((row, changelog_entry(text)))
        code, _ = await git(repo, "cat-file", "-e", f"origin/{BASE}:{CHANGELOG}")
        if code != 0:  # a repository that keeps no changelog gets none
            entries = [(row, "") for row, _ in entries]
        written = [(row, entry) for row, entry in entries if entry]
        ok = True
        if written:
            ok = await self._commit_changelog(repo, [entry for _, entry in written],
                                              ", ".join(row.identifier for row, _ in written))
        for row, entry in entries:
            state = dict(row.ship)
            if ok:
                state.update(landed=True, changelog="written" if entry else "none")
            else:
                state["changelog_tries"] = int(state.get("changelog_tries", 0)) + 1
                if state["changelog_tries"] >= MAX_TRIES:
                    state.update(landed=True, changelog="failed")
            await self.sync.store.update(row.task_id, ship=state)

    async def _commit_changelog(self, repo: Path, entries: list[str], names: str) -> bool:
        with tempfile.TemporaryDirectory(prefix="dex-upstream-") as tmp:
            work = Path(tmp) / "w"
            code, out = await git(repo, "worktree", "add", "--quiet", "--detach", str(work), f"origin/{BASE}")
            if code != 0:
                log.warning("%s: no worktree for the changelog: %s", repo, out[-300:])
                return False
            try:
                path = work / CHANGELOG
                text = path.read_text(encoding="utf-8")
                path.write_text(add_entries(text, entries, date.today().isoformat()), encoding="utf-8")
                await git(work, "add", CHANGELOG)
                code, out = await git(work, "-c", "user.name=dex", "-c", "user.email=dex@localhost", "commit",
                                      "--quiet", "--no-verify", "-m", f"CHANGELOG: {names}")
                if code != 0:
                    log.warning("%s: changelog commit failed: %s", repo, out[-300:])
                    return False
                code, out = await push(work, f"HEAD:{BASE}")
                if code != 0:
                    log.info("%s: changelog push refused (main moved?), next tick: %s", repo, out[-300:])
                    return False
                log.info("%s: changelog for %s pushed to %s", repo, names, BASE)
                return True
            finally:
                await git(repo, "worktree", "remove", "--force", str(work))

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


def add_entries(text: str, entries: list[str], today: str) -> str:
    """CHANGELOG.md with `entries` first under today's `## YYYY-MM-DD` heading,
    which is added above the newest if it isn't there."""
    heading = f"## {today}"
    block = "\n\n".join(entries)
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == heading:
            rest = "\n".join(lines[i + 1:]).lstrip("\n")
            return "\n".join(lines[:i + 1]) + f"\n\n{block}\n\n" + rest + ("" if rest.endswith("\n") else "\n")
        if line.startswith("## "):
            before = "\n".join(lines[:i]).rstrip("\n")
            after = "\n".join(lines[i:])
            return f"{before}\n\n{heading}\n\n{block}\n\n{after}" + ("" if after.endswith("\n") else "\n")
    return text.rstrip("\n") + f"\n\n{heading}\n\n{block}\n"

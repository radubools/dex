"""Connect a git worktree to its main checkout's symlinks.

    .venv/bin/python scripts/link_worktree.py ~/.dex-power/<slug>     # link assets/, datasets/, …
    .venv/bin/python scripts/link_worktree.py <worktree> --dry-run    # what it would do
    .venv/bin/python scripts/link_worktree.py <worktree> --from ~/dex # another checkout

A worktree cut from `origin/main` carries only the placeholders git tracks —
`assets/README.md`, `datasets/README.md` — and none of the main checkout's
symlinks (`assets` -> /Volumes/external/dex-assets, `datasets` -> …), so a
test that reads the real data fails inside it (AGENTS.md: "Some tests need
`assets/`, which a worktree lacks"). This script gives the worktree what the
checkout has: every top-level symlink of the checkout, recreated in the
worktree.

- The checkout defaults to the worktree's own repository's main checkout
  (`git rev-parse --git-common-dir`); `--from` names another.
- A path already linked to the same target is left alone; one linked elsewhere
  is relinked; one absent is created.
- A real file or directory in the way is replaced only when git says it holds
  nothing of its own — no modification, no untracked file. The tracked
  placeholder (`assets/README.md`) counts as nothing of its own. The main
  checkout keeps the link out of git's way in two machine-local places —
  `--skip-worktree` on the placeholders and an `info/exclude` line for the
  link — and each worktree has its own copy of both, so the script sets them
  in the worktree too and the worktree reads as clean as the checkout.
- Only the top level of the checkout is linked; a symlink nested in a tracked
  directory is checked out as itself and needs no help.

Power and ideation tasks build and test in these worktrees (the power skill);
this is what lets their tests run as they do in the main checkout.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} in {repo} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def target_of(link: Path) -> Path:
    """Where a symlink points, absolute: a relative one against the link's directory."""
    raw = os.readlink(link)
    path = Path(raw)
    return path if path.is_absolute() else link.parent / path


def main_checkout(worktree: Path) -> Path:
    common = Path(git(worktree, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = worktree / common
    return common.resolve().parent


def holds_something_of_its_own(worktree: Path, name: str) -> bool:
    """Git has a change or an untracked file at `name`: not ours to replace."""
    return bool(git(worktree, "status", "--porcelain", "--", name))


def placeholders(worktree: Path, name: str) -> list[str]:
    """The tracked files git expects at `name` — `assets/README.md` and the like.

    The main checkout hides them with `--skip-worktree`, which is what keeps
    the symlinked directory reading as no change at all; the worktree gets
    the same bit, or its status would show the placeholder deleted.
    """
    out = git(worktree, "ls-files", "--", name)
    return out.splitlines() if out else []


def hide(worktree: Path, name: str) -> None:
    for tracked in placeholders(worktree, name):
        git(worktree, "update-index", "--skip-worktree", "--", tracked)
    # The link itself is untracked: the main checkout keeps it out of `git
    # status` with an `info/exclude` line, and that file is shared by every
    # worktree of the repository, so add it there when it is missing. Excluding
    # a path never hides tracked files, so this cannot cost the checkout anything.
    if _ignored(worktree, name):
        return
    path = Path(git(worktree, "rev-parse", "--git-path", "info/exclude"))
    if not path.is_absolute():
        path = worktree / path
    if path.exists() and f"/{name}" in path.read_text().splitlines():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"/{name}\n")


def _ignored(worktree: Path, name: str) -> bool:
    done = subprocess.run(["git", "-C", str(worktree), "check-ignore", "--quiet", "--", name])
    return done.returncode == 0


def link(checkout: Path, worktree: Path, dry_run: bool) -> list[str]:
    """One line per thing done (or, in a dry run, that would be done)."""
    lines: list[str] = []
    for entry in sorted(checkout.iterdir()):
        if not entry.is_symlink():
            continue
        name, target = entry.name, target_of(entry)
        dest = worktree / name
        if dest.is_symlink():
            if Path(os.path.realpath(dest)) == Path(os.path.realpath(entry)):
                continue
            verb = "relinked"
        elif dest.exists():
            if holds_something_of_its_own(worktree, name):
                lines.append(f"skipped {name}: {dest} has changes or files of its own")
                continue
            verb = "replaced"
        else:
            verb = "linked"
        if not dry_run:
            if dest.is_symlink():
                dest.unlink()
            elif dest.exists():
                shutil.rmtree(dest) if dest.is_dir() else dest.unlink()
            dest.symlink_to(target, target_is_directory=target.is_dir())
            hide(worktree, name)
        lines.append(f"{verb} {name} -> {target}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("worktree", type=Path, help="the linked worktree to connect")
    parser.add_argument("--from", dest="checkout", type=Path, default=None,
                        help="the checkout whose symlinks to copy (default: this worktree's own main checkout)")
    parser.add_argument("--dry-run", action="store_true", help="print what would be done, change nothing")
    args = parser.parse_args(argv)

    worktree = args.worktree.resolve()
    if git(worktree, "rev-parse", "--is-inside-work-tree") != "true":
        raise SystemExit(f"{worktree} is not a git work tree")
    checkout = (args.checkout or main_checkout(worktree)).resolve()
    if not checkout.is_dir():
        raise SystemExit(f"{checkout} is not a directory")

    lines = link(checkout, worktree, args.dry_run)
    for line in lines:
        print(line)
    if not lines:
        print("nothing to link: every symlink of the checkout is already here")
    return 0


if __name__ == "__main__":
    sys.exit(main())

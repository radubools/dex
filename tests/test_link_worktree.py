"""scripts/link_worktree.py: a worktree gets the checkout's symlinks, and reads as clean."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "link_worktree.py"
spec = importlib.util.spec_from_file_location("link_worktree", SCRIPT)
link_worktree = importlib.util.module_from_spec(spec)
spec.loader.exec_module(link_worktree)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo: Path, message: str = "init") -> None:
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message)


@pytest.fixture
def checkout(tmp_path):
    """A repository whose `assets` is a symlink to a directory of real data,
    with the tracked placeholder (`assets/README.md`) the symlink stands in for."""
    main = tmp_path / "main"
    (main / "assets").mkdir(parents=True)
    (main / "assets" / "README.md").write_text("# assets\n")
    (main / "src.py").write_text("print('hi')\n")
    git(main, "init", "-q", "-b", "main")
    commit(main)
    external = tmp_path / "external"
    external.mkdir()
    (external / "README.md").write_text("# assets\n")
    (external / "data.txt").write_text("real data\n")
    (main / "assets" / "README.md").unlink()
    (main / "assets").rmdir()
    (main / "assets").symlink_to(external)
    return main


@pytest.fixture
def worktree(checkout, tmp_path):
    wt = tmp_path / "wt"
    git(checkout, "worktree", "add", "-q", str(wt), "-b", "wt", "main")
    return wt


def test_the_checkout_symlink_is_connected_and_the_worktree_reads_clean(worktree, tmp_path):
    assert (worktree / "assets").is_dir() and not (worktree / "assets").is_symlink()
    assert link_worktree.main([str(worktree)]) == 0
    assert (worktree / "assets").is_symlink()
    assert (worktree / "assets" / "data.txt").read_text() == "real data\n"
    # The placeholder is hidden the way the main checkout hides it: skip-worktree
    # on the file, and the link itself out of `git status`.
    assert "S" in git(worktree, "ls-files", "-v", "--", "assets/README.md")
    assert git(worktree, "status", "--porcelain") == ""


def test_a_dry_run_changes_nothing(worktree, capsys):
    assert link_worktree.main([str(worktree), "--dry-run"]) == 0
    assert "replaced assets" in capsys.readouterr().out
    assert not (worktree / "assets").is_symlink()
    assert (worktree / "assets" / "README.md").is_file()


def test_running_it_again_has_nothing_to_do(worktree, capsys):
    link_worktree.main([str(worktree)])
    capsys.readouterr()
    assert link_worktree.main([str(worktree)]) == 0
    assert "nothing to link" in capsys.readouterr().out


def test_a_placeholder_with_changes_of_its_own_is_kept(worktree, tmp_path):
    (worktree / "assets" / "README.md").write_text("# edited in the worktree\n")
    (worktree / "assets" / "extra.txt").write_text("a note\n")
    assert link_worktree.main([str(worktree)]) == 0
    assert not (worktree / "assets").is_symlink()
    assert (worktree / "assets" / "README.md").read_text() == "# edited in the worktree\n"


def test_a_placeholder_with_an_untracked_file_is_kept(worktree):
    (worktree / "assets" / "note.txt").write_text("a note\n")
    link_worktree.main([str(worktree)])
    assert not (worktree / "assets").is_symlink()
    assert (worktree / "assets" / "note.txt").read_text() == "a note\n"


def test_a_link_pointing_elsewhere_is_relinked(checkout, tmp_path):
    wt = tmp_path / "wt"
    git(checkout, "worktree", "add", "-q", str(wt), "-b", "wt", "main")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (wt / "assets" / "README.md").unlink()
    (wt / "assets").rmdir()
    (wt / "assets").symlink_to(elsewhere)
    assert link_worktree.main([str(wt)]) == 0
    assert (wt / "assets" / "data.txt").read_text() == "real data\n"


def test_a_relative_link_is_connected_at_its_absolute_target(tmp_path):
    main = tmp_path / "main"
    (main / "data").mkdir(parents=True)
    (main / "data" / "README.md").write_text("# data\n")
    git(main, "init", "-q", "-b", "main")
    commit(main)
    external = tmp_path / "elsewhere" / "data"
    external.mkdir(parents=True)
    (external / "file.txt").write_text("x\n")
    (main / "data" / "README.md").unlink()
    (main / "data").rmdir()
    (main / "data").symlink_to("../elsewhere/data")  # relative, as `ln -s` spells it
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-q", str(wt), "-b", "wt", "main")
    assert link_worktree.main([str(wt)]) == 0
    assert (wt / "data").is_symlink()
    # The relative target is resolved against the checkout, so the worktree's
    # link does not depend on where the worktree sits.
    assert Path(link_worktree.os.readlink(wt / "data")).is_absolute()
    assert (wt / "data" / "file.txt").read_text() == "x\n"


def test_from_names_another_checkout(checkout, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "assets").symlink_to(tmp_path / "external")
    wt = tmp_path / "wt"
    git(checkout, "worktree", "add", "-q", str(wt), "-b", "wt", "main")
    assert link_worktree.main([str(wt), "--from", str(other)]) == 0
    assert (wt / "assets" / "data.txt").read_text() == "real data\n"


def test_a_worktree_that_is_not_one_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        link_worktree.main([str(tmp_path)])

"""The files a task's summary mentions, linked only when they exist (dex/summary_links.py)."""

from pathlib import Path

from dex.summary_links import mentions, summary_links


def tree(tmp_path: Path) -> dict[str, Path]:
    assets, ideas = tmp_path / "assets", tmp_path / "ideas"
    pkg = assets / "alpha" / "widget"
    for f in ("report.md", "pipeline/check.py", "work/out.json"):
        (pkg / f).parent.mkdir(parents=True, exist_ok=True)
        (pkg / f).write_text("x")
    (assets / "alpha" / "shared.csv").write_text("x")
    (ideas / "alpha" / "idea-1").mkdir(parents=True)
    (ideas / "alpha" / "idea-1" / "SPEC.md").write_text("x")
    (tmp_path / "outside.txt").write_text("x")
    return {"assets": assets, "ideas": ideas, "pkg": pkg}


def links(text: str, t: dict[str, Path]) -> dict[str, str]:
    return summary_links(text, task_dir=t["pkg"], project_dir=t["assets"] / "alpha", assets_dir=t["assets"], ideas_dir=t["ideas"])


def test_mentions_in_code_links_and_text(tmp_path: Path) -> None:
    t = tree(tmp_path)
    text = (
        "Wrote `report.md` and [the check](pipeline/check.py); output in work/out.json.\n"
        f"- `{t['pkg']}/work/out.json` — new file\n"
        "Uses `shared.csv` from the project, see `pipeline/check.py:12`."
    )
    assert links(text, t) == {
        "report.md": "alpha/widget/report.md",
        "pipeline/check.py": "alpha/widget/pipeline/check.py",
        f"{t['pkg']}/work/out.json": "alpha/widget/work/out.json",
        "shared.csv": "alpha/shared.csv",
        "pipeline/check.py:12": "alpha/widget/pipeline/check.py",
        "work/out.json": "alpha/widget/work/out.json",
    }


def test_only_files_that_exist_inside_assets_or_ideas(tmp_path: Path) -> None:
    t = tree(tmp_path)
    text = (
        "`gone.py`, `pipeline/` (a folder), `merge_translation`, "
        f"`{tmp_path}/outside.txt`, `../outside.txt`, https://example.com/a/report.md, "
        f"`{t['ideas']}/alpha/idea-1/SPEC.md`"
    )
    assert links(text, t) == {f"{t['ideas']}/alpha/idea-1/SPEC.md": "ideas/alpha/idea-1/SPEC.md"}


def test_an_absolute_path_through_a_link_resolves_to_the_assets(tmp_path: Path) -> None:
    t = tree(tmp_path)
    (tmp_path / "mount").symlink_to(t["assets"])
    text = f"`{tmp_path}/mount/alpha/widget/report.md`"
    assert links(text, t) == {f"{tmp_path}/mount/alpha/widget/report.md": "alpha/widget/report.md"}


def test_mentions_are_read_once_each() -> None:
    assert mentions("`a.py` then `a.py` and a.py") == ["a.py"]

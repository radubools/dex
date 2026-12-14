"""A step's title in the task panel (dex/steps.py): each tool call in words, paths cut short."""

import pytest

from dex.steps import short_path, step_title, trim_paths, Ctx

P = "/Users/me/dex/assets/alpha/widget"
AT = {"output_dir": P, "project": "alpha"}

CASES = [
    # Files: relative to the package, the project, dex or home.
    ("Read", {"file_path": f"{P}/pipeline/check.py", "offset": 10, "limit": 20}, "Read pipeline/check.py (lines 10–30)"),
    ("Read", {"file_path": f"{P}/x.py", "offset": "10", "limit": "20"}, "Read x.py (lines 10–30)"),
    ("Write", {"file_path": f"{P}/README.md", "content": "x"}, "Write README.md"),
    ("Edit", {"file_path": "/Users/me/dex/src/dex/api.py", "replace_all": True}, "Edit dex/src/dex/api.py (every occurrence)"),
    ("Grep", {"pattern": "def main", "path": f"{P}/src", "glob": "*.py"}, "Search for def main in src (*.py)"),
    ("oc:read", {"filePath": f"{P}/x.py"}, "Read x.py"),
    # The agent's own description wins, its paths cut.
    ("Bash", {"command": "ls -la", "description": f"List files in {P}/work"}, "List files in work"),
    # Commands, by program.
    ("Bash", {"command": f"/Users/me/dex/.venv/bin/python -m pytest {P}/tests -q -k slow"}, "Run tests in tests matching slow"),
    ("Bash", {"command": f"cd {P} && head -c 600 {P}/notes.md; tail -c 900 {P}/notes.md"}, "Read the start and the end of notes.md"),
    ("Bash", {"command": f"python3 - <<'EOF'\nimport json\njson.dump({{}}, open('{P}/work/out.json','w'))\nEOF"},
     "Run a Python snippet writing work/out.json"),
    ("Bash", {"command": f"textutil -convert txt -output {P}/work/r.txt {P}/widget.docx"}, "Convert widget.docx to text in work/r.txt"),
    ("Bash", {"command": f'cat {P}/a.json | python3 -c "import json,sys; print(len(json.load(sys.stdin)))"'}, "Run a Python snippet on a.json"),
    ("Bash", {"command": 'grep -rn "TODO" /Users/me/dex/assets/beta/other | wc -l'}, "Search for TODO in beta/other (counted)"),
    # A pipeline whose last stage changes the files: the mutation speaks for it, not the search before.
    ("Bash", {"command": "find /Users/me/dex/assets/alpha/widget/work -name '*.bak' | xargs rm"}, "Delete (from find)"),
    ("Bash", {"command": "grep -l TODO *.py | xargs sed -i '' 's/TODO/DONE/'"}, "Edit (from grep)"),
    ("Bash", {"command": "ls /Users/me/dex/assets/alpha/widget/work/*.png | xargs -I{} cp {} /Users/me/dex/assets/alpha/widget/backup"},
     "Copy {} to backup (from ls)"),
    ("Bash", {"command": "find . -name x.py | grep -l foo | xargs rm"}, "Delete (from grep)"),
    ("Bash", {"command": f"for f in a b c; do wc -l {P}/$f.txt; done"}, "Count lines in a.txt, b.txt, c.txt"),
    ("Bash", {"command": "until [ -f /tmp/ready ]; do sleep 1; done"}, "Wait until tmp/ready exists"),
    ("Bash", {"command": "curl -s -X POST localhost:4417/api/tasks -d @x.json"}, "Send POST to localhost:4417/api/tasks"),
    ("Bash", {"command": 'git -C /Users/me/dex commit -m "Fix the thing"'}, "Commit: Fix the thing"),
    ("Bash", {"command": f"rm -rf {P}/work/tmp && mkdir -p {P}/work/tmp && echo === && ls {P}/work"},
     "Delete work/tmp, then create the folder work/tmp (+1 more)"),
    ("Bash", {"command": "echo hi", "run_in_background": True}, "Print hi (in the background)"),
    # Anything unknown: the command itself, its paths cut.
    ("Bash", {"command": "frobnicate --all /Users/me/projects/x/y.txt"}, "frobnicate --all ~/projects/x/y.txt"),
    # Tools: dex's own, and how models spell names.
    ("mcp__dex__start_task", {"title": "Translate chapter 5"}, "Start a task: Translate chapter 5"),
    ("mcp__dex__ask_user", {"question": "Keep it local?"}, "Ask: Keep it local?"),
    ("ToolSearch", {"query": "select:mcp__dex__start_task,WebFetch"}, "Load the start task, WebFetch tools"),
    ("TodoWrite", {"todos": "[{'content': 'a'}, {'content': 'b'}]"}, "Update the plan (2 steps)"),
    ("TodoWrite", {"todos": [{"content": "a"}]}, "Update the plan (1 step)"),
    ("mcp__other__do_thing", {}, "Do thing"),
    ("Read<parameter", {}, "A malformed tool call (Read<parameter)"),
]


@pytest.mark.parametrize(("name", "data", "want"), CASES, ids=[f"{c[0]}-{i}" for i, c in enumerate(CASES)])
def test_step_title(name, data, want):
    assert step_title(name, data, **AT) == want


def test_paths():
    ctx = Ctx(P, "alpha")
    assert short_path(f"{P}/a/b.py", ctx) == "a/b.py"
    assert short_path("/Users/me/dex/assets/alpha/other/x.json", ctx) == "other/x.json"
    assert short_path("/Users/me/dex/assets/beta/x/y.json", ctx) == "beta/x/y.json"
    assert short_path("/Users/me/dex/.dex/skill-work/ab12/work/SKILL.md", ctx) == "skill-work/SKILL.md"
    assert short_path("/Users/me/dex/.venv/bin/python3", ctx) == "python3"
    assert short_path("/private/var/folders/x1/y2/T/out.png", ctx) == "tmp/out.png"
    assert short_path("/Users/me/notes/today.md", ctx) == "~/notes/today.md"
    assert short_path("/a/b/c/d/e/f/g/h/i/j/k/l/m/n/o/p/q/r/s/t/u/v/w/x/y/z/final.txt", ctx) == "/…/z/final.txt"
    # Text keeps its words; URLs are left alone.
    assert trim_paths(f"Check {P}/x.py at https://example.com/a/b", ctx) == "Check x.py at https://example.com/a/b"


def test_a_command_that_cannot_be_read_is_shown_as_it_is():
    # ffmpeg with a dangling -i: the rules fail, the command is still shown.
    assert step_title("Bash", {"command": "ffmpeg -i"}, **AT) == "ffmpeg -i"

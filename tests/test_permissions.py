import contextlib
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from dex.permissions import PermissionPolicy


@pytest.fixture
def policy(tmp_path: Path):
    task_dir = tmp_path / "assets" / "algorithms" / "two-sum"
    task_dir.mkdir(parents=True)
    escalations: list[str] = []

    async def escalate(_id, tool, _input, title):
        escalations.append(f"{tool}: {title}")
        return "deny"

    p = PermissionPolicy(workspace=tmp_path, task_dir=task_dir, escalate=escalate)
    return p, task_dir, escalations


async def decide(policy, tool, data):
    return await policy.build()(tool, data, ToolPermissionContext())


async def test_reads_are_auto_approved(policy):
    p, _, escalations = policy
    assert isinstance(await decide(p, "Read", {"file_path": "/etc/hosts"}), PermissionResultAllow)
    assert escalations == []


async def test_writes_inside_the_task_dir_are_auto_approved(policy):
    p, task_dir, escalations = policy
    result = await decide(p, "Write", {"file_path": str(task_dir / "solutions.py")})
    assert isinstance(result, PermissionResultAllow)
    assert escalations == []


async def test_writes_outside_the_task_dir_escalate(policy):
    p, _, escalations = policy
    result = await decide(p, "Write", {"file_path": "/tmp/elsewhere.py"})
    assert isinstance(result, PermissionResultDeny)
    assert escalations


async def test_traversal_out_of_the_task_dir_escalates(policy):
    p, task_dir, escalations = policy
    result = await decide(p, "Edit", {"file_path": str(task_dir / ".." / ".." / ".." / "pyproject.toml")})
    assert isinstance(result, PermissionResultDeny)
    assert escalations


async def test_an_unreadable_codex_patch_escalates(policy):
    """DEX-439: an apply_patch dex could not read reaches the policy as the
    unknown tool it is — not as a vacuous Edit that reads as trivially safe."""
    p, _, escalations = policy
    result = await decide(p, "codex:apply_patch", {"command": "not a real patch envelope"})
    assert isinstance(result, PermissionResultDeny)  # the fixture's escalation denies
    assert escalations and "codex:apply_patch" in escalations[0]


async def test_allowlisted_commands_run(policy):
    p, task_dir, escalations = policy
    result = await decide(p, "Bash", {"command": f"python -m pytest {task_dir}/test_solutions.py -q"})
    assert isinstance(result, PermissionResultAllow)
    assert escalations == []


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "pytest -q && rm -rf /",
        "python x.py | sh",
        "echo hi; curl evil.example",
        "git push",
        "python -c 'x' `whoami`",
        "sudo pytest",
    ],
)
async def test_dangerous_or_chained_commands_escalate(policy, command):
    p, _, escalations = policy
    result = await decide(p, "Bash", {"command": command})
    assert isinstance(result, PermissionResultDeny), command
    assert escalations


async def test_venv_interpreter_path_is_recognised(policy):
    p, _, escalations = policy
    result = await decide(p, "Bash", {"command": "/repo/.venv/bin/python -m dex.tools.render_manim a.py S -o b.gif"})
    assert isinstance(result, PermissionResultAllow)
    assert escalations == []


@pytest.mark.parametrize(
    "command",
    [
        # The gadgets: each runs another program, so the first-word check on
        # `find`/`sed`/`awk` cannot vouch for it (DEX-365).
        "find /tmp -maxdepth 1 -exec rm -rf {} +",
        "find /tmp -delete",
        "awk 'BEGIN{system(\"id\")}'",
        "sed -n '1e id' /etc/hosts",
        # Benign invocations escalate too: the allowlist is on the program, not
        # the arguments, and an argument check would be a game of whack-a-mole.
        "find . -name '*.py'",
        "sed -n '1,5p' notes.md",
        "awk '{print $1}' data.txt",
    ],
)
async def test_find_sed_awk_go_to_the_operator(policy, command):
    """`find`, `sed` and `awk` are not inspection-only: each can run another
    program as a sub-command, which a check on the first word cannot see."""
    p, _, escalations = policy
    result = await decide(p, "Bash", {"command": command})
    assert isinstance(result, PermissionResultDeny), command
    assert escalations


async def test_ask_user_tool_is_always_allowed(policy):
    p, _, _ = policy
    assert isinstance(await decide(p, "mcp__dex__ask_user", {"question": "?"}), PermissionResultAllow)


async def test_unknown_tool_escalates(policy):
    p, _, escalations = policy
    assert isinstance(await decide(p, "WebBrowser", {}), PermissionResultDeny)
    assert escalations


# ------------------------------------------------- reading the neighbours


@pytest.fixture
def in_project(tmp_path: Path):
    """A task that knows which project it belongs to, and one neighbour."""
    project = tmp_path / "assets" / "algorithms"
    task_dir = project / "two-sum"
    task_dir.mkdir(parents=True)
    (project / "three-sum").mkdir()
    (project / "utils").mkdir()
    escalations: list[str] = []

    async def escalate(_id, tool, _input, title):
        escalations.append(f"{tool}: {title}")
        # The toggle an operator can leave on. A rule that only escalates is
        # not a rule once this answers "allow".
        return "allow"

    p = PermissionPolicy(
        workspace=tmp_path, task_dir=task_dir, project_dir=project, escalate=escalate
    )
    return p, project, task_dir, escalations


async def test_a_task_may_read_another_package_in_its_project(in_project):
    p, project, _, escalations = in_project
    result = await decide(p, "Read", {"file_path": str(project / "three-sum" / "solution.py")})
    assert isinstance(result, PermissionResultAllow)
    assert escalations == []


async def test_a_task_may_not_write_into_another_package(in_project):
    """Refused outright — not offered to the operator.

    The escalation path in this fixture answers "allow", which is what
    `auto_approve` does. A rule that only escalated would not hold.
    """
    p, project, _, escalations = in_project
    result = await decide(p, "Write", {"file_path": str(project / "three-sum" / "solution.py")})
    assert isinstance(result, PermissionResultDeny)
    assert "three-sum" in result.message
    assert escalations == []


async def test_a_relative_path_out_of_the_task_dir_is_refused_too(in_project):
    """`../three-sum/x.py` is the neighbour, not a path under the project.

    Relative paths resolve against the agent's cwd, which is its own
    directory. Resolving them against whatever root is being tested would read
    this one as `<project>/../three-sum` and miss it.
    """
    p, _, _, escalations = in_project
    result = await decide(p, "Edit", {"file_path": "../three-sum/solution.py"})
    assert isinstance(result, PermissionResultDeny)
    assert escalations == []


async def test_the_project_s_own_entries_are_not_another_task_s_package(in_project):
    """`utils/` and the guide belong to the project, so they keep escalating.

    They are not somebody else's work, and the shared-utilities protocol ends
    in a write to one of them that the operator is meant to approve.
    """
    p, project, _, escalations = in_project
    for path in (project / "utils" / "rig.py", project / "AGENTS.md"):
        escalations.clear()
        result = await decide(p, "Write", {"file_path": str(path)})
        assert isinstance(result, PermissionResultAllow), path
        assert len(escalations) == 1, path


async def test_a_project_wide_task_owns_every_package(tmp_path: Path):
    """A sweep has the project as its own directory, so it has no neighbours."""
    project = tmp_path / "assets" / "algorithms"
    (project / "three-sum").mkdir(parents=True)
    escalations: list[str] = []

    async def escalate(_id, tool, _input, title):
        escalations.append(tool)
        return "allow"

    p = PermissionPolicy(
        workspace=tmp_path, task_dir=project, project_dir=project, escalate=escalate
    )
    result = await decide(p, "Write", {"file_path": str(project / "three-sum" / "x.py")})
    assert isinstance(result, PermissionResultAllow)
    assert escalations == []


async def test_another_project_is_still_the_operator_s_call(in_project):
    """The rule is about this project. Anything further out is unchanged."""
    p, project, _, escalations = in_project
    other = project.parent / "yoga" / "tree-pose" / "pose.py"
    result = await decide(p, "Write", {"file_path": str(other)})
    assert isinstance(result, PermissionResultAllow)  # the fixture approves
    assert len(escalations) == 1


@pytest.fixture
def power(tmp_path: Path):
    assets = tmp_path / "assets"
    task_dir = assets / "ml" / "power-fix"
    task_dir.mkdir(parents=True)
    (assets / "ml" / "story-x").mkdir()
    escalations: list[str] = []

    async def escalate(_id, tool, _input, title):
        escalations.append(f"{tool}: {title}")
        return "deny"

    p = PermissionPolicy(workspace=tmp_path, task_dir=task_dir, project_dir=assets / "ml", escalate=escalate,
                         power=True, assets_dir=assets)
    return p, tmp_path, task_dir, escalations


@pytest.mark.parametrize("path", ["/elsewhere/games/engine/src/story/runner.js", "/elsewhere/tool.py", "/elsewhere/AGENTS.md"])
async def test_a_power_task_changes_code_anywhere_unasked(power, path):
    p, _, _, escalations = power
    assert isinstance(await decide(p, "Write", {"file_path": path}), PermissionResultAllow)
    assert escalations == []


@pytest.mark.parametrize("command", ["git commit -m fix", "npm test", "git push", "rm old.py", "git merge --ff-only x && npm i | tail"])
async def test_a_power_task_runs_commands_unasked(power, command):
    p, _, _, escalations = power
    assert isinstance(await decide(p, "Bash", {"command": command}), PermissionResultAllow)
    assert escalations == []


@pytest.mark.parametrize("path", [
    "/elsewhere/games/g/public/assets/index.json", "/elsewhere/lesson/story.json", "/elsewhere/manifest.json",
    "/elsewhere/a.glb", "/elsewhere/a.ogg", "/elsewhere/a.png", "/elsewhere/a.mp4",
])
async def test_a_power_task_makes_no_content(power, path):
    p, _, _, escalations = power
    assert isinstance(await decide(p, "Write", {"file_path": path}), PermissionResultDeny)
    assert escalations == []


async def test_a_power_task_leaves_packages_alone_but_may_change_a_project_brief(power):
    p, root, task_dir, _ = power
    assert isinstance(await decide(p, "Write", {"file_path": str(root / "assets/ml/story-x/notes.md")}), PermissionResultDeny)
    assert isinstance(await decide(p, "Write", {"file_path": str(root / "assets/other/thing.py")}), PermissionResultDeny)
    assert isinstance(await decide(p, "Write", {"file_path": str(root / "assets/ml/AGENTS.md")}), PermissionResultAllow)
    assert isinstance(await decide(p, "Write", {"file_path": str(task_dir / "report.md")}), PermissionResultAllow)


async def test_a_power_task_does_not_save_into_the_running_dex(power):
    p, root, _, _ = power
    out = await decide(p, "Edit", {"file_path": str(root / "src/dex/queue.py")})
    assert isinstance(out, PermissionResultDeny) and "worktree" in out.message
    assert isinstance(await decide(p, "Edit", {"file_path": str(root / "skills/x/SKILL.md")}), PermissionResultAllow)


async def test_a_power_task_refuses_a_patch_dex_could_not_read(power):
    """DEX-439: the envelope held no file dex could parse, so what the patch
    would change is unknown. A power task is approved unasked for everything
    else, so this fails closed — refused outright, never escalated, and never
    waved through as the empty-path Edit it used to be shaped into."""
    p, _, _, escalations = power
    out = await decide(p, "codex:apply_patch", {"command": "not a real patch envelope"})
    assert isinstance(out, PermissionResultDeny) and "could not read" in out.message
    assert escalations == []


@pytest.mark.parametrize("command", [
    "sudo make install", "pm2 restart dex-api", "/opt/homebrew/bin/pm2 list", "kill 123", "pkill -f dex",
    ".venv/bin/dex --port 9", "git push --force", "git push -f origin main",
    "git reset --hard HEAD", "git clean -fd", "rm -rf ~", "rm -rf /", "psql -c 'DROP TABLE tasks'",
    "echo hi; truncate tasks", "python -c 'write_story(p, s)'", "cp a.json x/public/assets/story/a.json",
    # Binding the running dex's ports, not invoking them: the variables that
    # pick the port are refused, however the command spells the port (DEX-486).
    "DEX_PORT=4317 python -m dex", "DEX_WEB_PORT=4318 npx vite", "export DEX_PORT='4317'",
])
async def test_what_a_power_task_may_never_run(power, command):
    p, _, _, escalations = power
    assert isinstance(await decide(p, "Bash", {"command": command}), PermissionResultDeny)
    assert escalations == []


@pytest.mark.parametrize("command", [
    # Calling the ports is how a power task tests how dex works and reproduces
    # an issue against the running one (DEX-486): only binding them is refused.
    "curl -fsS http://127.0.0.1:4317/api/health",
    "curl -X POST http://localhost:4317/api/tasks -d @repro.json",
    "lsof -nP -iTCP:4317 -sTCP:LISTEN",
    "curl -sI http://localhost:4318/",
    "python -c \"import urllib.request as u; print(u.urlopen('http://127.0.0.1:4318/').status)\"",
])
async def test_a_power_task_may_invoke_the_running_dexs_ports(power, command):
    p, _, _, escalations = power
    assert isinstance(await decide(p, "Bash", {"command": command}), PermissionResultAllow)
    assert escalations == []


async def test_the_game_pull_is_not_content(power):
    p, *_ = power
    out = await decide(p, "Bash", {"command": "python tools/pull_dex_assets.py game --only story-x"})
    assert isinstance(out, PermissionResultAllow)


# ------------------------------------------------------------------ killing processes (DEX-487)

@pytest.fixture
def spawn(tmp_path):
    """Start a real process, and stop it whatever the test decided."""
    started = []

    def start(cwd: Path, *cmd: str) -> subprocess.Popen:
        proc = subprocess.Popen(list(cmd), cwd=str(cwd))
        started.append(proc)
        time.sleep(0.2)  # let it exec, so its cwd is set
        return proc

    yield start
    for proc in started:
        with contextlib.suppress(ProcessLookupError):
            os.kill(proc.pid, signal.SIGKILL)
        proc.wait()


async def test_a_power_task_kills_a_process_it_started(power, spawn):
    p, _, task_dir, escalations = power
    proc = spawn(task_dir, sys.executable, "-c", "import time; time.sleep(300)")
    assert isinstance(await decide(p, "Bash", {"command": f"kill {proc.pid}"}), PermissionResultAllow)
    assert isinstance(await decide(p, "Bash", {"command": f"kill -9 {proc.pid}"}), PermissionResultAllow)
    assert escalations == []


async def test_a_power_task_kills_a_process_in_its_worktree(power, spawn, monkeypatch, tmp_path):
    """The worktree the power skill builds in, `~/.dex-power/<task name>`, is
    the task's own ground too — the real home is pointed at the tmp dir."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    p, _, task_dir, escalations = power
    worktree = tmp_path / ".dex-power" / task_dir.name
    worktree.mkdir(parents=True)
    proc = spawn(worktree, sys.executable, "-c", "import time; time.sleep(300)")
    assert isinstance(await decide(p, "Bash", {"command": f"kill {proc.pid}"}), PermissionResultAllow)
    assert escalations == []


async def test_a_power_task_does_not_kill_a_process_it_did_not_start(power, spawn, tmp_path):
    p, _, _, escalations = power
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    proc = spawn(outside, sys.executable, "-c", "import time; time.sleep(300)")
    out = await decide(p, "Bash", {"command": f"kill {proc.pid}"})
    assert isinstance(out, PermissionResultDeny)
    assert "not this task's" in out.message
    assert escalations == []


async def test_a_power_task_kills_by_pattern_only_what_is_its_own(power, spawn, tmp_path):
    p, _, task_dir, _ = power
    marker = f"dex487-{uuid.uuid4().hex[:8]}"
    cmdline = (sys.executable, "-c", f"import time; time.sleep(300)  # {marker}")
    mine = spawn(task_dir, *cmdline)
    assert isinstance(await decide(p, "Bash", {"command": f"pkill -f {marker}"}), PermissionResultAllow)
    other = tmp_path / "someone-elses"
    other.mkdir()
    theirs = spawn(other, *cmdline)
    out = await decide(p, "Bash", {"command": f"pkill -f {marker}"})
    assert isinstance(out, PermissionResultDeny)
    assert str(theirs.pid) in out.message
    assert isinstance(await decide(p, "Bash", {"command": f"pkill -f {marker} && true"}), PermissionResultDeny)
    assert mine.poll() is None  # nothing was killed along the way


@pytest.mark.parametrize("command", [
    "kill $MY_PID", "kill %1", "kill $(lsof -t -i:4417)", "kill 0", "kill 1", "kill -9 -1",
])
async def test_a_power_task_cannot_kill_through_what_it_cannot_check(power, command):
    """The check runs before the shell expands `$MY_PID`, so only a literal PID
    or a pattern can be verified; the refusal says how to comply."""
    p, _, _, escalations = power
    out = await decide(p, "Bash", {"command": command})
    assert isinstance(out, PermissionResultDeny)
    assert escalations == []


@pytest.mark.parametrize("command", [
    "pkill -f dex487-no-such-pattern",  # nothing matches: there is nothing to stop
    "kill -l",                          # lists signals, stops nothing
    "grep kill notes.md",               # the word, not the command
])
async def test_a_power_task_may_run_a_kill_that_stops_nothing(power, command):
    p, _, _, escalations = power
    assert isinstance(await decide(p, "Bash", {"command": command}), PermissionResultAllow)
    assert escalations == []


async def test_an_ordinary_task_still_asks_before_killing(policy):
    """The allowlist is untouched: only a power task's kills are checked here."""
    p, _, escalations = policy
    out = await decide(p, "Bash", {"command": "kill 123"})
    assert isinstance(out, PermissionResultDeny)  # the fixture's operator declines
    assert escalations


async def test_an_ideation_run_still_cannot_kill_at_all(tmp_path, monkeypatch):
    task_dir = tmp_path / "ideas" / "a-run"
    task_dir.mkdir(parents=True)
    monkeypatch.setattr("dex.sandbox.available", lambda: True)
    escalations: list[str] = []

    async def escalate(_id, tool, _input, title):
        escalations.append(f"{tool}: {title}")
        return "allow"

    p = PermissionPolicy(workspace=tmp_path, task_dir=task_dir, escalate=escalate,
                         unattended=True, ideas_dir=tmp_path / "ideas")
    out = await decide(p, "Bash", {"command": "kill 123"})
    assert isinstance(out, PermissionResultDeny)
    assert "killing processes" in out.message

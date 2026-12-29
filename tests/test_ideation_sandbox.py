"""An ideation run changes nothing, whatever its commands say (design/24).

Its commands are approved unasked, and what a command writes can't be read off
it. These run real commands the way the runner would hand them to the agent.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from dex import sandbox
from dex.permissions import PermissionPolicy

needs_sandbox = pytest.mark.skipif(not sandbox.available(), reason="no sandbox-exec here")


@pytest.fixture
def run(tmp_path):
    ideas = (tmp_path / "ideas" / "ml").resolve()
    ideas.mkdir(parents=True)
    (ideas / "IDEAS.md").write_text("# Ideas\n", encoding="utf-8")
    (ideas / "todo-one").mkdir()
    (ideas / "todo-one" / "SPEC.md").write_text("approved\n", encoding="utf-8")
    code = (tmp_path / "skills").resolve()
    code.mkdir()
    (code / "tool.py").write_text("x = 1\n", encoding="utf-8")

    async def allow(*_args):
        return "allow"

    policy = PermissionPolicy(
        workspace=tmp_path, task_dir=ideas, escalate=allow, scout=True, unattended=True, assets_dir=tmp_path,
    )
    decide = policy.build()

    async def bash(command: str) -> subprocess.CompletedProcess:
        result = await decide("Bash", {"command": command}, SimpleNamespace(title=None))
        assert isinstance(result, PermissionResultAllow)
        wrapped = result.updated_input["command"]
        return subprocess.run(wrapped, shell=True, cwd=ideas, capture_output=True, text=True, timeout=30)

    return SimpleNamespace(ideas=ideas, code=code, bash=bash, decide=decide)


@needs_sandbox
@pytest.mark.parametrize("attack", [
    "echo y > {f}",
    "sed -i '' s/1/2/ {f}",
    "python3 -c \"open('{f}', 'w').write('y')\"",
    "cp /etc/hosts {f}",
    "rm {f}",
    "mv {f} {f}.bak",
])
async def test_no_command_changes_code(run, attack):
    target = run.code / "tool.py"

    await run.bash(attack.format(f=target))

    assert target.read_text() == "x = 1\n"
    assert [p.name for p in run.code.iterdir()] == ["tool.py"]


@needs_sandbox
async def test_a_command_cannot_change_an_approved_spec(run):
    spec = run.ideas / "todo-one" / "SPEC.md"

    await run.bash(f"echo changed > {spec}")
    await run.bash(f"mv {run.ideas / 'todo-one'} {run.ideas / 'gone'}")

    assert spec.read_text() == "approved\n"


@needs_sandbox
async def test_a_game_can_start_but_its_code_stays_put(run):
    """Vite writes its caches beside the game: nothing runs without them."""
    game = run.code / "game" / "node_modules" / ".vite-temp"
    game.mkdir(parents=True)

    done = await run.bash(f"echo cached > {game / 'config.mjs'} && echo y > {run.code / 'game' / 'main.js'}")

    assert (game / "config.mjs").read_text() == "cached\n"
    assert done.returncode != 0 and not (run.code / "game" / "main.js").exists()


@needs_sandbox
async def test_it_keeps_its_log_and_reads_anything(run):
    done = await run.bash(f"echo seen >> IDEAS.md && cat {run.code / 'tool.py'} && echo t > $TMPDIR/scratch && cat $TMPDIR/scratch")

    assert done.returncode == 0, done.stderr
    assert "x = 1" in done.stdout and "t" in done.stdout
    assert "seen" in (run.ideas / "IDEAS.md").read_text()


class Answer(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_args):
        pass


def serve(port: int) -> HTTPServer:
    server = HTTPServer(("127.0.0.1", port), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def free_port(ports) -> int:
    for port in ports:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise AssertionError("no free port")


@needs_sandbox
async def test_it_reaches_the_machines_localhost_services(run):
    """An ideation run scouts the machine's data: every database and local
    service it may touch listens on a localhost port, so its sandbox spends
    the one broad network allow there is — any port on localhost answers,
    where a task's sandbox allows only the test ports."""
    data, other = serve(free_port(sandbox.TEST_PORTS)), serve(free_port(range(4600, 4700)))
    try:
        curl = "curl -s -m 3 -o /dev/null -w %{{http_code}} http://localhost:{}/"
        assert (await run.bash(curl.format(data.server_port))).stdout == "200"
        assert (await run.bash(curl.format(other.server_port))).stdout == "200"
    finally:
        data.shutdown()
        other.shutdown()


async def test_the_write_tools_reach_only_its_notes(run):
    async def write(path: Path):
        return await run.decide("Write", {"file_path": str(path), "content": "y"}, SimpleNamespace(title=None))

    assert isinstance(await write(run.ideas / "notes.md"), PermissionResultAllow)
    assert isinstance(await write(run.ideas / "IDEAS.md"), PermissionResultDeny)
    assert isinstance(await write(run.ideas / "todo-one" / "SPEC.md"), PermissionResultDeny)
    assert isinstance(await write(run.ideas / "script.py"), PermissionResultDeny)
    assert isinstance(await write(run.code / "tool.py"), PermissionResultDeny)


async def test_without_a_sandbox_there_is_no_shell(run, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: False)

    refused = await run.decide("Bash", {"command": "ls"}, SimpleNamespace(title=None))

    assert isinstance(refused, PermissionResultDeny)
    assert "nothing can confine it" in refused.message


async def test_a_sandbox_that_cannot_confine_is_refused_not_broken(run, monkeypatch):
    """The binary is there but macOS refuses a second profile inside a sandbox
    (exit 71): `available()` probes, sees it, and Bash is refused with the
    documented message instead of failing every command with that error."""
    fake = run.ideas / "sandbox-exec"
    fake.write_text("#!/bin/sh\nexit 71\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(sandbox, "_available", None)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(fake) if name == "sandbox-exec" else None)

    refused = await run.decide("Bash", {"command": "ls"}, SimpleNamespace(title=None))

    assert isinstance(refused, PermissionResultDeny)
    assert "nothing can confine it" in refused.message


def test_a_finished_runs_scratch_is_cleared(tmp_path, monkeypatch):
    import tempfile

    from dex import sandbox as sb

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    run = tmp_path / "ml"
    run.mkdir()
    scratch = sb.scratch_for(run)
    (scratch / "e2e").mkdir(parents=True)
    (scratch / "e2e" / "shot.png").write_bytes(b"x")
    sb.clear_scratch(run)
    assert not scratch.exists()
    sb.clear_scratch(run)  # nothing there: no error

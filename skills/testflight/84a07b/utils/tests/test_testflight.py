"""Checks for the TestFlight flow, offline: every command is recorded, none runs, nothing uploads."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest  # noqa: E402

from utils import testflight as tf  # noqa: E402


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A fake ~/games and key, and a subprocess.run that records instead of running."""
    games = tmp_path / "games"
    (games / "native" / "build").mkdir(parents=True)
    (games / "tools").mkdir()
    monkeypatch.setenv("DEX_GAMES_ROOT", str(games))
    for k in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_PATH"):
        monkeypatch.delenv(k, raising=False)
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "AuthKey_ABC123.p8").write_text("-----BEGIN PRIVATE KEY-----\n")
    cfg = tmp_path / "testflight.json"
    cfg.write_text(json.dumps({"asc_key_id": "ABC123", "asc_issuer_id": "issuer-uuid",
                               "asc_key_path": str(keys / "AuthKey_ABC123.p8")}))
    monkeypatch.setattr(tf, "CONFIG", cfg)
    monkeypatch.setattr(tf, "tool", lambda name, *f: f"/bin/{name}")
    ran = []

    class P:
        returncode, stdout, stderr = 0, "ok", ""

    def run(cmd, **kw):
        ran.append((cmd, kw.get("cwd")))
        if cmd[0] == "open":   # the GUI session's run: write what testflight.sh would log
            log = games / "native" / "build" / "testflight.log"
            def later():
                time.sleep(0.2)
                with log.open("a") as f:
                    f.write("== Romans: archive (build 3)\n** ARCHIVE SUCCEEDED **\n"
                            "2026-12-06 ERROR: [ContentDelivery.Uploader] Failed to create URL for 'X'.\n"
                            "UPLOAD SUCCEEDED with no errors\n== Romans: uploaded (build 3); TestFlight processes it\n"
                            "== testflight exit 0\n")
            threading.Thread(target=later).start()
        return P()
    monkeypatch.setattr(tf.subprocess, "run", run)
    (games / "native" / "build" / "testflight.log").write_text("== Romans: uploaded (build 2)\n")  # an older run
    return games, ran


def test_deploy_pulls_builds_and_uploads_in_the_gui_session(world, monkeypatch) -> None:
    games, ran = world
    real = tf.follow
    monkeypatch.setattr(tf, "follow", lambda *a, **k: real(*a, **{**k, "poll": 0.05}))
    rep = tf.deploy("romans", timeout=10)
    assert rep["build"] == 3 and rep["scheme"] == "Romans"     # the new run, not the older line
    cmds = [c for c, _ in ran]
    assert cmds[0][1:] == [str(games / "tools" / "pull_dex_assets.py"), "romans"]
    assert cmds[1] == ["/bin/node", "engine/tools/native-web.mjs", "romans", "native/Resources/romans/web", "--phonon", "--m5"]
    assert cmds[2] == ["/bin/xcodegen", "generate"] and ran[2][1] == games / "native"
    assert cmds[3] == ["open", "-g", str(games / "native" / "build" / "tf-romans.command")]
    script = (games / "native" / "build" / "tf-romans.command").read_text()
    assert "export ASC_KEY_ID=ABC123" in script and "tools/testflight.sh Romans" in script
    assert "== testflight exit $code" in script


def test_a_failed_archive_is_reported(world, tmp_path) -> None:
    log = tmp_path / "log"
    log.write_text("old\n")
    off = log.stat().st_size
    with log.open("a") as f:
        f.write("== Romans: archive (build 3)\nerror: No profiles for 'games.Romans'\n** ARCHIVE FAILED **\n")
    with pytest.raises(tf.DeployError, match="ARCHIVE FAILED"):
        tf.follow(log, off, "Romans", timeout=2, poll=0.01)
    log.write_text("== testflight exit 1\n")
    with pytest.raises(tf.DeployError, match="exited 1"):
        tf.follow(log, 0, "Romans", timeout=2, poll=0.01)


def test_dry_run_runs_nothing(world) -> None:
    _, ran = world
    rep = tf.deploy("model-workshop", dry_run=True)
    assert ran == [] and rep["build"] is None
    assert any("native-web.mjs model-workshop native/Resources/model-workshop/web --pyodide --phonon" in s for s in rep["steps"])


def test_a_missing_key_stops_before_building(world, monkeypatch, tmp_path) -> None:
    _, ran = world
    monkeypatch.setattr(tf, "CONFIG", tmp_path / "none.json")
    with pytest.raises(tf.DeployError, match="no App Store Connect key"):
        tf.deploy("romans")
    assert ran == []


def test_unknown_game() -> None:
    with pytest.raises(tf.DeployError, match="unknown game"):
        tf.game("pong")


def test_invalid_packages_are_skipped_not_fatal(world, monkeypatch) -> None:
    _, ran = world
    out = ("FAIL  story/llm-iwae (story-llm-iwae): beats name passages reading/llm-iwae does not have: x\n"
           "changed story/llm-svd <- story-llm-svd\n"
           "pulled from dex:ml into /g/model-workshop: 1 new, 63 changed, 1527 same, 15 invalid\n")

    class Bad:
        returncode, stdout, stderr = 1, out, ""
    monkeypatch.setattr(tf.subprocess, "run", lambda cmd, **kw: Bad())
    assert tf.pull_assets("model-workshop") == [
        {"package": "story/llm-iwae", "task": "story-llm-iwae",
         "reason": "beats name passages reading/llm-iwae does not have: x"}]


def test_a_pull_that_failed_otherwise_still_fails(world, monkeypatch) -> None:
    class Bad:
        returncode, stdout, stderr = 1, "", "dex-assets.json not found: a game says what it pulls"
    monkeypatch.setattr(tf.subprocess, "run", lambda cmd, **kw: Bad())
    with pytest.raises(tf.DeployError, match="not found"):
        tf.pull_assets("romans")


def test_a_second_deploy_waits_for_the_first(world) -> None:
    order = []

    def second():
        with tf.deploy_lock(poll=0.01):
            order.append("second")
    with tf.deploy_lock(poll=0.01):
        t = threading.Thread(target=second)
        t.start()
        time.sleep(0.2)
        order.append("first")
    t.join(2)
    assert order == ["first", "second"]

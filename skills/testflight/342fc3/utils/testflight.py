"""Ship a game to TestFlight: pull its dex assets, build its native web payload, regenerate the
Xcode project, then archive, export and upload it with `~/games/native/tools/testflight.sh`.

    <python> -m utils.testflight romans                # the whole flow
    <python> -m utils.testflight romans --dry-run      # say what it would run, run nothing
    <python> -m utils.testflight romans --no-pull      # skip the asset pull (already pulled)

or from Python: `testflight.deploy("romans")` -> a report dict.

The upload step cannot run in dex's own process: codesign uses the login keychain, which only
the logged-in GUI session can reach (Apple DTS 712005: `errSecInternalComponent` otherwise).
So, as `~/games/native/AGENTS.md` says, it writes a `.command` wrapper and opens it with
`open -g`, which runs it in a Terminal of that session, then follows `build/testflight.log`
until the run says it uploaded or failed. Each upload raises the app's build number
(`native/build/.testflight/<Scheme>`).

The App Store Connect API key: `ASC_KEY_ID` / `ASC_ISSUER_ID` in the environment, else
`asc_key_id` / `asc_issuer_id` in `~/.dex/testflight.json`; the `.p8` at
`~/.private_keys/AuthKey_<key id>.p8` (or `asc_key_path`).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

CONFIG = Path.home() / ".dex" / "testflight.json"


@dataclass(frozen=True)
class Game:
    """A game with a native target: its folder under ~/games, its Xcode scheme, and the
    flags `engine/tools/native-web.mjs` builds its payload with (the same as `npm run native:web`)."""

    dir: str
    scheme: str
    web_flags: tuple[str, ...] = field(default_factory=tuple)


GAMES = {
    # Each game ships the speech engine it speaks with, and no other: romans
    # speaks M5-TTS only (Phonon beside it was dead weight in the payload —
    # the game never loads it), the others Phonon only.
    "romans": Game("romans", "Romans", ("--m5",)),
    "many-builders": Game("many-builders", "ManyBuilders"),
    "model-workshop": Game("model-workshop", "ModelWorkshop", ("--pyodide", "--phonon")),
    # chinese speaks its live captions with PhononSpeech (src/main.js); its
    # shipped payloads carry the phonon/ set and nothing else.
    "chinese": Game("chinese", "Chinese", ("--phonon",)),
}

#: Lines of testflight.log that end a run.
DONE = re.compile(r"^== (?P<scheme>\w+): uploaded \(build (?P<build>\d+)\)")
EXIT = re.compile(r"^== testflight exit (?P<code>\d+)")
FAILED = re.compile(r"\*\* (ARCHIVE|EXPORT) FAILED \*\*|UPLOAD FAILED|Failed to upload|"
                    r"^set ASC_|^no API key at|xcodebuild: error|error: exportArchive")


class DeployError(RuntimeError):
    """A step failed; the message says which, with the end of its output."""


#: The pull's last line: `pulled from dex:<p> into <dir>: N new, N changed, N same, N invalid`.
PULLED = re.compile(r"^pulled from dex:\S+ into .*: .*\b(?P<invalid>\d+) invalid\s*$", re.M)
#: A package the pull refused: `FAIL  <kind>/<name> (<task dir>): <reason>`.
SKIPPED = re.compile(r"^FAIL\s+(?P<package>\S+) \((?P<task>[^)]+)\): (?P<reason>.*)$", re.M)


@contextmanager
def deploy_lock(timeout: float = 4 * 3600, poll: float = 5.0):
    """One deploy at a time on this machine, whichever game: they share ~/games/native (its
    xcodegen project, build/testflight.log, the archive folders). A second deploy waits here."""
    path = games_root() / "native" / "build" / ".testflight" / "deploy.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as f:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise DeployError(f"another TestFlight deploy held {path} for over {timeout / 3600:g} h") from None
                time.sleep(poll)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def games_root() -> Path:
    return Path(os.environ.get("DEX_GAMES_ROOT", Path.home() / "games")).expanduser()


def game(name: str) -> Game:
    try:
        return GAMES[name]
    except KeyError:
        raise DeployError(f"unknown game {name!r}: one of {', '.join(GAMES)}") from None


def config() -> dict[str, str]:
    """The App Store Connect key: {key_id, issuer_id, key_path}. Raises DeployError when missing."""
    data: dict = {}
    if CONFIG.exists():
        try:
            data = json.loads(CONFIG.read_text())
        except ValueError:
            raise DeployError(f"{CONFIG} is not valid JSON") from None
    key_id = os.environ.get("ASC_KEY_ID") or data.get("asc_key_id", "")
    issuer = os.environ.get("ASC_ISSUER_ID") or data.get("asc_issuer_id", "")
    if not key_id or not issuer:
        raise DeployError(f"no App Store Connect key: set ASC_KEY_ID and ASC_ISSUER_ID, or asc_key_id and "
                          f"asc_issuer_id in {CONFIG}")
    path = Path(os.environ.get("ASC_KEY_PATH") or data.get("asc_key_path")
                or Path.home() / ".private_keys" / f"AuthKey_{key_id}.p8").expanduser()
    if not path.is_file():
        raise DeployError(f"no App Store Connect .p8 key at {path}")
    return {"key_id": key_id, "issuer_id": issuer, "key_path": str(path)}


def tool(name: str, *fallbacks: str) -> str:
    """A command-line tool: PATH, then the usual install places (dex's server PATH is short)."""
    found = shutil.which(name)
    if found:
        return found
    for f in (*fallbacks, f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}"):
        if Path(f).expanduser().is_file():
            return str(Path(f).expanduser())
    raise DeployError(f"{name} not found (PATH, /opt/homebrew/bin, /usr/local/bin)")


def _run(cmd: list[str], cwd: Path, dry_run: bool, log: list[str], timeout: float = 3600) -> str:
    log.append(f"$ (cd {cwd} && {shlex.join(cmd)})")
    if dry_run:
        return ""
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode:
        raise DeployError(f"{shlex.join(cmd[:3])}… failed ({p.returncode}):\n{out[-3000:]}")
    return out


# ------------------------------------------------------------------ the steps ----

def pull_assets(name: str, dry_run: bool = False, log: list[str] | None = None) -> list[dict]:
    """Install the game's validated dex packages (`~/games/tools/pull_dex_assets.py <game>`),
    with dex's Python, which has the validators. Returns the packages it refused
    ([{package, task, reason}]): the pull installs every valid one and exits 1 when any is
    invalid, which is not a failed deploy. Any other failure is."""
    root = games_root()
    try:
        _run([sys.executable, str(root / "tools" / "pull_dex_assets.py"), game(name).dir],
             root, dry_run, log if log is not None else [])
    except DeployError as e:
        out = str(e)
        done = PULLED.search(out)
        if done is None or int(done["invalid"]) == 0:
            raise
        return [m.groupdict() for m in SKIPPED.finditer(out)]
    return []


def build_web(name: str, dry_run: bool = False, log: list[str] | None = None) -> str:
    """Build the game (vite) and its native payload into native/Resources/<game>/web."""
    g = game(name)
    root = games_root()
    node = tool("node", "~/.local/node/bin/node")
    cmd = [node, "engine/tools/native-web.mjs", g.dir, f"native/Resources/{g.dir}/web", *g.web_flags]
    return _run(cmd, root, dry_run, log if log is not None else [])


def xcodegen(dry_run: bool = False, log: list[str] | None = None) -> str:
    """Regenerate GamesNative.xcodeproj from project.yml."""
    return _run([tool("xcodegen"), "generate"], games_root() / "native", dry_run, log if log is not None else [])


def wrapper(scheme: str, cfg: dict[str, str]) -> str:
    """The `.command` that runs testflight.sh in the GUI session. Environment does not survive
    `open`, so the key and PATH are written into it; it prints an exit marker either way."""
    path = ":".join(dict.fromkeys([str(Path(tool("node", "~/.local/node/bin/node")).parent),
                                   "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    return "\n".join([
        "#!/bin/bash",
        f"# Written by dex's testflight skill: upload {scheme} from the GUI session.",
        f"export PATH={shlex.quote(path)}",
        f"export ASC_KEY_ID={shlex.quote(cfg['key_id'])}",
        f"export ASC_ISSUER_ID={shlex.quote(cfg['issuer_id'])}",
        f"export ASC_KEY_PATH={shlex.quote(cfg['key_path'])}",
        f"cd {shlex.quote(str(games_root() / 'native'))}",
        f"tools/testflight.sh {shlex.quote(scheme)}",
        'code=$?',
        'echo "== testflight exit $code" >> build/testflight.log',
        'exit $code',
        "",
    ])


def follow(logfile: Path, offset: int, scheme: str, timeout: float = 3600, poll: float = 5.0) -> dict:
    """Read `logfile` from `offset` until the run uploads (returns {build}) or fails (raises)."""
    deadline = time.time() + timeout
    seen = ""
    while time.time() < deadline:
        if logfile.exists():
            with logfile.open("rb") as f:
                f.seek(offset)
                seen = f.read().decode(errors="replace")
            for line in seen.splitlines():
                m = DONE.match(line)
                if m and m["scheme"] == scheme:
                    return {"build": int(m["build"]), "log": seen[-1500:]}
                if FAILED.search(line):
                    raise DeployError(f"{scheme}: {line.strip()}\n{seen[-3000:]}")
                e = EXIT.match(line)
                if e and e["code"] != "0":
                    raise DeployError(f"{scheme}: testflight.sh exited {e['code']}\n{seen[-3000:]}")
        time.sleep(poll)
    raise DeployError(f"{scheme}: no result in {timeout:g} s; see {logfile}\n{seen[-1500:]}")


def upload(name: str, dry_run: bool = False, log: list[str] | None = None, timeout: float = 3600) -> dict:
    """Archive, export and upload in the GUI session; waits for the result. Returns {build}."""
    g = game(name)
    log = log if log is not None else []
    cfg = config()
    native = games_root() / "native"
    cmd_file = native / "build" / f"tf-{g.dir}.command"
    logfile = native / "build" / "testflight.log"
    log.append(f"write {cmd_file}; open -g {cmd_file}; follow {logfile}")
    if dry_run:
        return {"build": None}
    cmd_file.parent.mkdir(parents=True, exist_ok=True)
    cmd_file.write_text(wrapper(g.scheme, cfg))
    cmd_file.chmod(0o755)
    offset = logfile.stat().st_size if logfile.exists() else 0
    p = subprocess.run(["open", "-g", str(cmd_file)], capture_output=True, text=True, timeout=60)
    if p.returncode:
        raise DeployError(f"open -g {cmd_file} failed: {p.stderr.strip()} (dex must run in the logged-in GUI session)")
    return follow(logfile, offset, g.scheme, timeout=timeout)


def deploy(name: str, pull: bool = True, build: bool = True, dry_run: bool = False,
           timeout: float = 3600) -> dict:
    """The whole flow for one game: pull assets, build the payload, xcodegen, upload.
    Returns {game, scheme, build, steps, dry_run, skipped}; holds `deploy_lock` throughout; raises DeployError naming the failed step."""
    g = game(name)
    steps: list[str] = []
    skipped: list[dict] = []
    if not dry_run:
        config()  # fail before an hour of building when the key is missing
    with (deploy_lock() if not dry_run else _no_lock()):
        if pull:
            skipped = pull_assets(name, dry_run, steps)
        if build:
            build_web(name, dry_run, steps)
            xcodegen(dry_run, steps)
        result = upload(name, dry_run, steps, timeout=timeout)
    build_no = result.get("build")
    return {"game": name, "scheme": g.scheme, "build": build_no, "steps": steps, "dry_run": dry_run,
            "skipped": skipped,
            "next": None if dry_run else
            f"TestFlight processes build {build_no} in a few minutes; then it shows in App Store Connect and the TestFlight app."}


@contextmanager
def _no_lock():
    yield


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pull, build and upload a game to TestFlight.")
    ap.add_argument("game", choices=sorted(GAMES))
    ap.add_argument("--no-pull", action="store_true", help="skip pulling dex assets into the game")
    ap.add_argument("--no-build", action="store_true", help="skip the web payload build and xcodegen")
    ap.add_argument("--dry-run", action="store_true", help="print the steps, run nothing")
    ap.add_argument("--timeout", type=float, default=3600, help="seconds to wait for the upload")
    a = ap.parse_args(argv)
    try:
        rep = deploy(a.game, pull=not a.no_pull, build=not a.no_build, dry_run=a.dry_run, timeout=a.timeout)
    except DeployError as e:
        print(f"testflight: {e}", file=sys.stderr)
        return 1
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

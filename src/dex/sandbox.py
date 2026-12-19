"""The kernel's word that an ideation run changes nothing (design/24).

Ideation runs unattended and its commands are approved unasked. Looking at a
command cannot say what it writes: `python -c`, `sed -i` and a test that saves
a file all read as harmless. So every shell command it runs goes through
`sandbox-exec`, and the rule holds whatever the command says:

- it writes only the `.md` files directly in the run's own directory, and a
  scratch directory. A todo's directory is below that, so a spec cannot change
  after it was approved;
- it reaches no network but dex's test ports, so not the running dex or its
  Postgres: it cannot approve its own todo or start work.

`available()` false means no shell for ideation: refused, never run unconfined.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

#: AGENTS.md: the ports dex's tests may use. Seatbelt has no port ranges, and a
#: `localhost:*` allow cannot be narrowed afterwards by a deny.
TEST_PORTS = range(4400, 4500)

#: Vite's own caches: a game's tests and story e2e can't start without them,
#: and they are rebuilt at will, so nothing here is code or an asset.
BUILD_CACHE = r"/node_modules/[.]vite(-temp)?(/|$)"

#: Reach other processes rather than the disk, which the rules below can't see.
NO_EXEC = ("/usr/bin/open", "/usr/bin/osascript", "/bin/launchctl", "/usr/bin/crontab", "/usr/bin/at", "/usr/bin/sudo")

#: The probe's verdict, decided on the first `available()` call.
_available: bool | None = None

#: What `available()` probes with: `profile()`'s shape, not a bare allow.
#: A process inside a sandbox may apply an allow-only profile yet have any
#: profile with a `deny` refused (`sandbox_apply: Operation not permitted`),
#: so the probe must carry the real profile's denies to see that failure.
_PROBE_PROFILE = """(version 1)
(allow default)
(deny file-write*)
(allow file-write* (regex "^/private/tmp/dex-sandbox-probe[.]md$"))
(deny process-exec (literal "/usr/bin/sudo"))
(deny network-outbound)
(allow network-outbound (remote ip "localhost:4400"))
"""


def available() -> bool:
    """Whether `sandbox-exec` can actually confine here, not just that it exists.

    A process already confined by Seatbelt finds the binary but macOS refuses
    to apply a second profile, so a bare `which` check passes and every
    wrapped command fails at runtime. The probe applies a profile of the
    real one's shape once and caches the verdict: confinement cannot change
    within a process, and Bash must be refused cleanly, not run into that
    error.
    """
    global _available
    if _available is None:
        binary = shutil.which("sandbox-exec")
        if binary is None:
            _available = False
        else:
            try:
                probe = subprocess.run(
                    [binary, "-p", _PROBE_PROFILE, "/usr/bin/true"],
                    capture_output=True, timeout=10,
                )
                _available = probe.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                _available = False
    return _available


def scratch_for(directory: Path) -> Path:
    """Where a run's temporary files and tool caches go."""
    return Path(tempfile.gettempdir()).resolve() / f"dex-ideation-{directory.name}"


def clear_scratch(directory: Path) -> None:
    """Remove a finished run's scratch: its test servers' builds, screenshots and
    caches. Nothing else removed them, and ideation's grew to 100 GB."""
    shutil.rmtree(scratch_for(directory), ignore_errors=True)


def _quoted(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def profile(directory: Path, scratch: Path, local_network: bool = False) -> str:
    own = re.escape(str(directory.resolve()))
    if local_network:
        # An ideation run works on the machine's data: every database and
        # local service it may touch listens on a localhost port. Seatbelt has
        # no port ranges, and a `localhost:*` allow cannot be narrowed
        # afterwards by a deny — so this is the one place that spends it, for
        # the run whose whole work is the data.
        ports = '(allow network-outbound (remote ip "localhost:*"))'
    else:
        ports = "\n".join(f'(allow network-outbound (remote ip "localhost:{p}"))' for p in TEST_PORTS)
    programs = " ".join(f'(literal "{p}")' for p in NO_EXEC)
    return f"""(version 1)
(allow default)
(deny file-write*)
(allow file-write*
  (regex "{_quoted(f'^{own}/[^/]+[.]md$')}")
  (subpath "{_quoted(str(scratch))}")
  (regex "{_quoted(BUILD_CACHE)}")
  (regex "^/dev/"))
(deny process-exec {programs})
(deny network-outbound)
{ports}
"""


def confine(command: str, directory: Path, local_network: bool = False) -> str:
    """`command`, as a run in `directory` is allowed to run it."""
    scratch = scratch_for(directory)
    (scratch / "npm").mkdir(parents=True, exist_ok=True)
    return shlex.join([
        "sandbox-exec", "-p", profile(directory, scratch, local_network),
        "/usr/bin/env", f"TMPDIR={scratch}", f"npm_config_cache={scratch / 'npm'}",
        # Writes that fail here would only be noise in a test's output.
        "PYTHONDONTWRITEBYTECODE=1", "PYTEST_ADDOPTS=-p no:cacheprovider",
        "/bin/zsh", "-c", command,
    ])

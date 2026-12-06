"""Send the operator an iMessage from a task: a finished run, a result worth a look, a blocker.

    <python> -m utils.imessage "Romans: the Tiber flood story is ready to review"   # the brief's interpreter

    from utils import imessage
    imessage.send("ml: the sweep finished, best loss 0.412")

The number is `DEX_IMESSAGE_TO`, else `notify.imessage` in the model router's config
(`~/.dex/router.json`), which is the operator's own phone. `to=` sends elsewhere only when the
operator asked for that number. Messages.app sends it through `osascript`; the text and the
number go in as arguments, never as part of the script.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROUTER_CONFIG = Path("~/.dex/router.json").expanduser()
TIMEOUT_S = 30.0
#: Longer texts are cut here: a phone shows a notice, not a report.
MAX_CHARS = 1500

SCRIPT = """on run argv
    tell application "Messages"
        set svc to 1st account whose service type = iMessage
        send (item 2 of argv) to participant (item 1 of argv) of svc
    end tell
end run"""


def operator_number() -> str | None:
    """The operator's number: DEX_IMESSAGE_TO, else the router config's notify.imessage."""
    to = os.environ.get("DEX_IMESSAGE_TO", "").strip()
    if to:
        return to
    try:
        return (json.loads(ROUTER_CONFIG.read_text()).get("notify") or {}).get("imessage") or None
    except (OSError, ValueError):
        return None


def send(text: str, to: str | None = None) -> bool:
    """Send `text`; True once Messages accepted it. Raises when there is no number to send to."""
    to = to or operator_number()
    if not to:
        raise RuntimeError("no number: set DEX_IMESSAGE_TO or notify.imessage in ~/.dex/router.json")
    text = text.strip()
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS - 1] + "…"
    try:
        r = subprocess.run(["osascript", "-e", SCRIPT, to, text], capture_output=True, text=True,
                           timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        print(f"imessage: osascript took over {TIMEOUT_S:g}s (macOS asking to allow Messages?)", file=sys.stderr)
        return False
    if r.returncode:
        print(f"imessage: not sent: {r.stderr.strip()}", file=sys.stderr)
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    text = " ".join(args).strip() or sys.stdin.read()
    if not text.strip():
        print("usage: python -m utils.imessage \"text\"   (or the text on stdin)", file=sys.stderr)
        return 2
    return 0 if send(text) else 1


if __name__ == "__main__":
    sys.exit(main())

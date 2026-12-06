"""iMessages when an API key starts or stops sending the model router requests.

The router calls `KeyWatch.seen` on every request it logs. Every `every_s` seconds (300) it
asks `KeyWatch.tick` which keys were active in the window just ended: a key is active if it sent
at least one request in the window or has one still running. A key active now and not in the
window before has started; one active then and not now has stopped. So an agent that pauses for
a minute or two between requests stays active and sends nothing new, and only a key that is
quiet for a whole window counts as stopped.

Config, in the router's config (`~/.dex/router.json`):

    "notify": {"imessage": "+15551234567", "every_s": 300, "ignore_keys": ["benchmark"]}

No `imessage`: nothing is watched or sent. Messages go through Messages.app with `osascript`, so
the process running the router needs macOS's permission to control Messages (asked once).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("model_router.notify")

EVERY_S = 300.0
SEND_TIMEOUT_S = 30.0

#: Sends `text` to the number in `argv`: neither is ever part of the script itself.
SEND_SCRIPT = """on run argv
    tell application "Messages"
        set svc to 1st account whose service type = iMessage
        send (item 2 of argv) to participant (item 1 of argv) of svc
    end tell
end run"""


@dataclass
class Run:
    """One key's stretch of activity, from the window it started in to the one it stopped in."""

    since: float
    models: dict[str, int] = field(default_factory=dict)   # model -> requests

    @property
    def requests(self) -> int:
        return sum(self.models.values())


class KeyWatch:
    """Which keys sent requests in the current window, and the keys active in the window before."""

    def __init__(self, ignore: list[str] | None = None) -> None:
        self.ignore = set(ignore or [])
        #: This window's requests: key -> model -> count.
        self.window: dict[str, dict[str, int]] = {}
        #: The keys active as of the last tick, each with its run so far.
        self.active: dict[str, Run] = {}

    def seen(self, key: str, model: str) -> None:
        if key in self.ignore:
            return
        models = self.window.setdefault(key, {})
        models[model] = models.get(model, 0) + 1

    def baseline(self, active: dict[str, dict[str, int]], now: float | None = None) -> None:
        """The keys active before the first tick (the requests logged in the last window before a
        restart): they are not announced as starting again."""
        now = time.time() if now is None else now
        self.active = {k: Run(since=now, models=dict(m)) for k, m in active.items() if k not in self.ignore}

    def tick(self, running: dict[str, set[str]] | None = None, now: float | None = None
             ) -> tuple[dict[str, Run], dict[str, Run]]:
        """End the window: (started, stopped), each key -> its run. `running` is the keys with a
        request in flight now and its models: they count as active though the request began
        before this window."""
        now = time.time() if now is None else now
        window, self.window = self.window, {}
        for key, models in (running or {}).items():
            if key not in self.ignore:
                mine = window.setdefault(key, {})
                for m in models:
                    mine.setdefault(m, 0)
        started = {k: Run(since=now, models=dict(m)) for k, m in window.items() if k not in self.active}
        stopped = {k: r for k, r in self.active.items() if k not in window}
        for k, m in window.items():
            run = self.active.get(k) or started[k]
            if k in self.active:
                for model, n in m.items():
                    run.models[model] = run.models.get(model, 0) + n
            self.active[k] = run
        for k in stopped:
            del self.active[k]
        return started, stopped


def _duration(s: float) -> str:
    m = int(round(s / 60))
    return f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"


def _models(models: dict[str, int]) -> str:
    return ", ".join(sorted(models)) or "no model yet"


def _others(watch: KeyWatch, but: str) -> str:
    others = [f"{k} ({_models(r.models)})" for k, r in sorted(watch.active.items()) if k != but]
    return "Also working: " + "; ".join(others) if others else "No other key is working."


def _ram(ram: dict[str, Any]) -> str:
    parts = [f"models hold {ram['held_gb']:g} of {ram['budget_gb']:g} GB"]
    if ram.get("used_gb") is not None and ram.get("total_gb"):
        parts.append(f"Mac {ram['used_gb']:g} of {ram['total_gb']:g} GB in use")
    if ram.get("loaded"):
        parts.append("loaded: " + ", ".join(ram["loaded"]))
    return "RAM: " + "; ".join(parts) + "."


def started_text(key: str, run: Run, watch: KeyWatch, ram: dict[str, Any], every_s: float) -> str:
    return (f"LLM Proxy: {key} started ({run.requests} requests in the last {_duration(every_s)}) "
            f"on {_models(run.models)}.\n{_others(watch, key)}\n{_ram(ram)}")


def stopped_text(key: str, run: Run, watch: KeyWatch, ram: dict[str, Any], every_s: float, now: float) -> str:
    return (f"LLM Proxy: {key} stopped: no requests in the last {_duration(every_s)}. It worked "
            f"about {_duration(max(every_s, now - run.since))} on {_models(run.models)}, "
            f"{run.requests} requests.\n{_others(watch, key)}\n{_ram(ram)}")


async def imessage(to: str, text: str) -> bool:
    """Send `text` to `to` through Messages.app; False (and logged) when it could not."""
    try:
        p = await asyncio.create_subprocess_exec(
            "osascript", "-e", SEND_SCRIPT, to, text,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(p.communicate(), SEND_TIMEOUT_S)
    except asyncio.TimeoutError:
        p.kill()
        log.warning("iMessage to %s not sent: osascript took over %gs (waiting for permission?)", to, SEND_TIMEOUT_S)
        return False
    except OSError as e:
        log.warning("iMessage to %s not sent: %s", to, e)
        return False
    if p.returncode:
        log.warning("iMessage to %s not sent: %s", to, (err or b"").decode().strip())
        return False
    return True

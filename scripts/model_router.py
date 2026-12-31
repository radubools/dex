"""One proxy for every local model: loads what is asked for, as many copies as the traffic needs,
within a memory budget, and says so when there is no room.

It replaces one `local_model_proxy.py` per model, which each owned one server and unloaded the
others through `--peer` before loading: they could only run one model at a time, and nothing
added up what was loaded. Here one process owns every model's servers and keeps a ledger:

- each model in the config (~/.dex/router.json) has `ram_gb` a copy, up to `copies` copies;
  a copy holds its `ram_gb` from the moment it is chosen to load until it has stopped, and what
  all copies hold stays within `budget_gb` (230 here). Splash servers get the same figure as
  their Metal budget (`MAXMEM`, read by the serve scripts), so the ledger is what they may use;
- a request for a model goes to its copy with room (`scale_at`, `per_replica`, as in
  local_model_proxy's Pool); a copy that is not loaded loads if the budget has room. Nothing is
  unloaded to make room unless the config says `"evict": true` (then idle copies of other
  models go, least recently used first, if that makes room; a copy in use never does). Clients
  read `/v1/models` (each model's `loaded`, `accepting`, `can_load`, `ram_gb`) and choose among
  what is loaded: dex does, for its local OpenCode models;
- with no room, a further copy is not loaded and the request goes to a copy already loaded; a
  model with nothing loaded gets a 503 `capacity_exceeded` naming what holds the memory and the
  models loaded now that take requests. A request may wait for room instead, up to
  `X-Capacity-Wait` seconds (dex's own requests ask for 600);
- a copy idle for its `stop_after` seconds is unloaded;
- exclusive access: while API keys are chosen (the metrics page's Exclusive dropdown, or `POST
  /router/exclusive` with `{"keys": [...]}`; none: everyone), requests with any other key get a 503
  `exclusive_access` with `Retry-After`, for every model. Requests already being answered finish;
  those still waiting for room or a slot are refused when their turn comes. It is kept across
  restarts, in `router-exclusive.json` beside the config. (Not a 429: dex takes one for a spent quota
  and holds every OpenCode task for an hour.);
- every model keeps its old port (8190, 8200, ...: dex, OpenCode configs and `tailscale serve`
  point at them), plus `extra_ports` for a model that replaced several old servers (one Inkling
  on 8140 and 8150), and `listen` (8300) takes any model, chosen by the request's `model`. A
  request naming an alias reaches the engine with the model's own name.

Endpoints: the model's API on every port (`/v1/...`), `GET /v1/models` (on a model's port that
model; on the main port all of them), `GET /router/status` (the ledger, each copy, the Mac's
memory), `GET`/`POST /router/exclusive`, `POST /router/unload` (`{"model": ...}`, or every idle copy), and on a model's port the
old `GET /proxy/status` and `POST /proxy/release`.

Every request is logged without its content (router_stats.py, the config's `stats`): tokens,
times, speeds, concurrency, list-price cost and soft-budget use, the Mac's readings.
`GET /router/stats?level=minute|hour|day|week|month|year&model=…&limit=…&since=…` gives the
rollups, `GET /router/requests?limit=…&model=…` the latest rows, `GET /router/budgets` and
`GET /router/prices` what they stand at.

    python model_router.py --config ~/.dex/router.json
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import local_model_proxy as lmp  # noqa: E402
import router_notify as rn  # noqa: E402
import router_stats as rs  # noqa: E402

log = logging.getLogger("model_router")

#: The longest a request may ask to wait for room (`X-Capacity-Wait`).
MAX_WAIT_S = 3600.0
#: What a client refused by exclusive access is asked to wait before it tries again.
EXCLUSIVE_RETRY_S = 60
#: The metrics page's port (the config's `stats.ui_port`; 0: none).
UI_PORT = 8310
UI_PAGE = Path(__file__).with_name("router_ui.html")
#: The companies that make the models, for the cards' logos: each entry's `match` (a regular
#: expression, case ignored) against the model's name, and `logo`, a file beside makers.json. The
#: logos are the makers' Hugging Face organisation avatars (`org`), kept here so the page loads none
#: from elsewhere.
LOGOS = Path(__file__).with_name("router_logos")


def makers() -> list[dict[str, str]]:
    try:
        return json.loads((LOGOS / "makers.json").read_text())
    except (OSError, ValueError):
        return []


def maker_of(name: str) -> dict[str, str] | None:
    """Who made the model `name`: {name, org, logo (its URL on the page)}, or None."""
    for m in makers():
        if re.search(m["match"], name, re.I):
            return {"name": m["name"], "org": m.get("org", ""), "logo": f"logos/{m['logo']}"}
    return None
CATALOG = "~/.dex/local-models.json"
#: A request still in flight after this long (it was never logged) no longer counts as active.
IN_FLIGHT_MAX_S = 4 * 3600
#: The metrics page's event stream: how often it may say there is something new.
EVENTS_EVERY_S = 2.0
WAIT_HEADER = "x-capacity-wait"
#: Optional: the client's name for the job a request belongs to, logged with it (/api/tasks sums them).
TASK_HEADER = "x-task-id"


@dataclass
class ModelSpec:
    """One model as the config gives it."""

    name: str
    serve: str
    port: int
    backend_port: int
    ram_gb: float
    aliases: list[str] = field(default_factory=list)
    #: More ports that serve this model, as `port` does (a model that replaced several old servers).
    extra_ports: list[int] = field(default_factory=list)
    copies: int = 1
    scale_at: int = 0
    per_replica: int = 0
    split_inputs: int = 0
    ready_path: str = "/health"
    max_images: int = 0
    stop_after: float = 3600.0
    start_timeout: float = 900.0
    env: dict[str, str] = field(default_factory=dict)
    #: Splash: pass `ram_gb` as its Metal budget (MAXMEM), so it never takes more than the ledger says.
    splash: bool = False
    #: Where its list price comes from, first found wins: `provider/model` in OpenCode's model list
    #: (the standard API first, `opencode-go/...` last). None: no cost is counted.
    prices: list[str] = field(default_factory=list)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "ModelSpec":
        known = set(cls.__dataclass_fields__)
        unknown = set(d) - known - {"comment"}
        if unknown:
            raise ValueError(f"{d.get('name')}: unknown keys {sorted(unknown)}")
        return cls(**{k: v for k, v in d.items() if k in known})

    @property
    def ports(self) -> list[int]:
        return [self.port, *self.extra_ports]


@dataclass
class Config:
    budget_gb: float
    listen: int
    models: list[ModelSpec]
    #: Unload idle copies of other models to make room. Off: a model loads only into free room, and
    #: clients (dex) choose among what is loaded instead.
    evict: bool = False
    #: router_stats: `dsn` (its own database), `flush_s`, `prices_every_s`, `budgets`
    #: ([{name, usd, model?}], soft, per month). No `dsn`: counted in memory only.
    stats: dict[str, Any] = field(default_factory=dict)
    #: dex's list of local models (~/.dex/local-models.json), for each model card's label, context,
    #: release and kind; matched on its `served` name. Optional.
    catalog: str = CATALOG
    #: iMessages when an API key starts or stops working (router_notify): `imessage` (the number),
    #: `every_s` (the window, 300), `ignore_keys`. No `imessage`: none are sent.
    notify: dict[str, Any] = field(default_factory=dict)
    #: Where the API keys with exclusive access are kept across restarts. Empty: in memory only.
    exclusive_file: str = ""

    @classmethod
    def load(cls, path: str) -> "Config":
        d = json.loads(open(os.path.expanduser(path)).read())
        models = [ModelSpec.from_json(m) for m in d["models"]]
        ui = int((d.get("stats") or {}).get("ui_port", UI_PORT) or 0)
        ports = [p for m in models for p in m.ports] + [d.get("listen", 8300)] + ([ui] if ui else [])
        backends = [m.backend_port + i for m in models for i in range(m.copies)]
        if len(set(ports)) != len(ports) or set(ports) & set(backends) or len(set(backends)) != len(backends):
            raise ValueError("every model needs its own port, and its copies their own backend ports")
        for m in models:
            if m.ram_gb > d["budget_gb"]:
                raise ValueError(f"{m.name} needs {m.ram_gb} GB a copy, more than the {d['budget_gb']} GB budget")
        return cls(budget_gb=float(d["budget_gb"]), listen=int(d.get("listen", 8300)), models=models,
                   evict=bool(d.get("evict", False)), stats=dict(d.get("stats") or {}),
                   catalog=str(d.get("catalog", CATALOG)), notify=dict(d.get("notify") or {}),
                   exclusive_file=str(Path(path).expanduser().with_name("router-exclusive.json")))


class Evicted(Exception):
    """The copy a request was given was unloaded before the request reached it: place it again."""


class Excluded(Exception):
    """Other API keys have exclusive access: the request is refused, to be tried again later."""


class CapacityError(Exception):
    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__(report["message"])
        self.report = report


class Copy(lmp.Backend):
    """One server of one model. It may load only while it holds memory in the ledger (`held`)."""

    def __init__(self, router: "Router", spec: ModelSpec, port: int) -> None:
        super().__init__(spec.serve, port, spec.name, sleep_after=0, stop_after=spec.stop_after,
                         start_timeout=spec.start_timeout, ready_path=spec.ready_path)
        self.router, self.spec = router, spec
        self.extra_env = {**spec.env, **({"MAXMEM": f"{spec.ram_gb:g}G"} if spec.splash else {})}
        #: In the ledger: chosen to load, loading, loaded, or still stopping.
        self.held = False
        self.stopping = False

    @property
    def loaded(self) -> bool:
        return self.held and not self.stopping

    async def ready(self) -> None:
        if (self.proc is None or self.proc.returncode is not None) and not self.loaded:
            raise Evicted()
        try:
            await super().ready()
        except Exception:
            await self.stop()
            raise

    async def stop(self) -> None:
        # Out of the ledger only once it has stopped, so a load never overlaps the unload it waits on.
        self.stopping = True
        try:
            await super().stop()
        finally:
            self.held = self.stopping = False
            self.router.changed()


class Model:
    def __init__(self, router: "Router", spec: ModelSpec) -> None:
        self.spec = spec
        self.copies = [Copy(router, spec, spec.backend_port + i) for i in range(spec.copies)]
        self.pool = lmp.Pool(self.copies, per_replica=spec.per_replica, scale_at=spec.scale_at)
        self.rates = Rates(self.pool, lmp.model_gflop_per_token(spec.name))
        #: (time, {in_tps, out_tps, tflops}) once a second while loaded: the engine's own counters.
        self.history: collections.deque[tuple[float, dict[str, Any]]] = collections.deque(maxlen=900)
        #: RAM its loaded copies use now, measured (Router.read_ram), in GB.
        self.ram_now: float | None = None
        self.latest: dict | None = None

    @property
    def names(self) -> list[str]:
        return [self.spec.name, *self.spec.aliases]

    def loaded(self) -> list[Copy]:
        return [c for c in self.copies if c.loaded]

    @property
    def active(self) -> int:
        return sum(c.active for c in self.copies)

    def rates_between(self, start: float, end: float) -> dict[str, float] | None:
        """The model's average token rates (all its requests together) over [start, end]: the
        readings taken then, else the latest one if it is fresh."""
        inside = [r for at, r in self.history if start < at <= end + 1.0]
        if not inside and self.history and end - self.history[-1][0] < 2.0:
            inside = [self.history[-1][1]]
        if not inside:
            return None
        return {k: sum(float(r.get(k) or 0) for r in inside) / len(inside) for k in ("in_tps", "out_tps", "tflops")}

    def can_load(self, free_gb: float) -> bool:
        """Whether a request would be served without waiting for room: a copy takes it now, or
        another copy fits in the free budget."""
        if self.accepting():
            return True
        return len(self.loaded()) < len(self.copies) and self.spec.ram_gb <= free_gb

    def accepting(self) -> bool:
        """Loaded, with a copy that takes a request now rather than queueing it."""
        loaded = [c for c in self.loaded() if c.state == "awake"]
        if not loaded:
            return False
        limit = self.spec.per_replica or self.spec.scale_at
        return not limit or any(c.active + c.waiting < limit for c in loaded)


class Rates(lmp.Machine):
    """A model's token rates alone: the Mac's readings are taken once for every model (`Router.sample`)."""

    def __init__(self, backend, gflop_per_token: float) -> None:  # noqa: D107 - no Machine.__init__ on purpose
        self.backend, self.gflop_per_token = backend, gflop_per_token
        self.counters = None
        self.latest = None
        self.clock = time.time


class Finished:
    """A request's Done that also tells waiting requests to look again: a copy it leaves idle
    may be unloaded to make room for them."""

    def __init__(self, done: lmp.Done, router: "Router") -> None:
        self.done, self.router = done, router

    @property
    def ended(self) -> bool:
        return self.done.ended

    def __call__(self) -> None:
        if not self.done.ended:
            self.done()
            self.router.changed()


def system_memory() -> dict[str, float] | None:
    """The Mac's memory in GiB: total, and in use (wired, active and compressed)."""
    try:
        out = subprocess.check_output(["vm_stat"], timeout=5).decode()
        total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=5))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    page = int(out.split("page size of ")[1].split(" ")[0])
    v = {ln.split(":")[0].strip(): int(ln.split(":")[1].strip().rstrip("."))
         for ln in out.splitlines()[1:] if ":" in ln}
    used = (v.get("Pages wired down", 0) + v.get("Pages active", 0) + v.get("Pages occupied by compressor", 0)) * page
    return {"total_gb": round(total / 2**30, 1), "used_gb": round(used / 2**30, 1),
            "wired_gb": round(v.get("Pages wired down", 0) * page / 2**30, 1)}


class Router:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.budget = config.budget_gb
        self.evict = config.evict
        s = config.stats
        self.stats = rs.Stats(rs.config_dsn(s), prices={m.name: m.prices for m in config.models if m.prices},
                              budgets=s.get("budgets"), flush_s=float(s.get("flush_s", 10)),
                              prices_every_s=float(s.get("prices_every_s", 3600)))
        self.machine_latest: dict[str, Any] | None = None
        #: The requests being answered now, by id(trace): their API keys are the clients active now.
        self.in_flight: dict[int, rs.Trace] = {}
        #: The Mac's network speed in and out, in MB/s, over the last sample; and the counters it came from.
        self.network_mbs: tuple[float, float] | None = None
        self._net_last: tuple[float, int, int] | None = None
        self.memory_gb: float | None = None
        self.ui_port = int(s.get("ui_port", UI_PORT) or 0)
        #: What every model's copies and the router itself use now, measured, in GB.
        self.proxy_ram_gb: float | None = None
        self.models = [Model(self, spec) for spec in config.models]
        self.by_name = {n.lower(): m for m in self.models for n in m.names}
        self.by_port = {p: m for m in self.models for p in m.spec.ports}
        self.lock = asyncio.Lock()
        self._changed = asyncio.Event()
        self.machine: lmp.Machine | None = None
        n = config.notify
        #: Who works now, by API key, for the start/stop iMessages; None when none are sent.
        self.keywatch = rn.KeyWatch(n.get("ignore_keys")) if n.get("imessage") else None
        self.notify_every = float(n.get("every_s") or rn.EVERY_S)
        #: The API keys with exclusive access (none: every key is served), and since when.
        self.exclusive: list[str] = []
        self.exclusive_since: float | None = None
        self._load_exclusive()

    # ------------------------------------------------------------- exclusive access

    def _load_exclusive(self) -> None:
        path = self.config.exclusive_file
        if not path or not os.path.exists(path):
            return
        try:
            d = json.loads(Path(path).read_text())
            self.exclusive, self.exclusive_since = [str(k) for k in d["keys"]], d.get("since")
        except (OSError, ValueError, KeyError, TypeError):
            log.exception("could not read %s: every API key is served", path)
        if self.exclusive:
            log.info("exclusive access: only %s", ", ".join(self.exclusive))

    def set_exclusive(self, keys: list[str]) -> None:
        """Serve only these API keys from now on; none: everyone. Saved before it applies."""
        keys = list(dict.fromkeys(keys))
        since = None if not keys else self.exclusive_since if keys == self.exclusive else time.time()
        if self.config.exclusive_file:
            path = Path(self.config.exclusive_file)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"keys": keys, "since": since}))
            tmp.replace(path)
        self.exclusive, self.exclusive_since = keys, since
        log.info("exclusive access: %s", "only " + ", ".join(keys) if keys else "off")
        self.changed()          # requests waiting for room are refused now, not at their next look

    def exclusive_status(self) -> dict[str, Any]:
        return {"keys": self.exclusive, "since": self.exclusive_since}

    def check_key(self, key: str | None) -> None:
        """Raises Excluded when other keys have exclusive access. `None`: not a client's request."""
        if key is not None and self.exclusive and key not in self.exclusive:
            raise Excluded()

    # ------------------------------------------------------------- the ledger

    def in_use_gb(self) -> float:
        return sum(m.spec.ram_gb for m in self.models for c in m.copies if c.held)

    def changed(self) -> None:
        """Something freed memory or finished: requests waiting for room look again."""
        self._changed.set()
        self._changed = asyncio.Event()

    def resolve(self, name: str | None, port: int | None) -> Model | None:
        if port in self.by_port:
            return self.by_port[port]
        return self.by_name.get((name or "").lower())

    async def place(self, model: Model, wait_s: float = 0.0, key: str | None = None) -> Copy:
        """The copy a request goes to, holding memory if it has to load. Raises CapacityError, or
        Excluded when other API keys than `key` have exclusive access."""
        deadline = time.time() + max(0.0, wait_s)
        while True:
            self.check_key(key)
            copy = model.pool.pick()
            if copy.loaded:
                return copy
            async with self.lock:
                self.check_key(key)
                if copy.loaded:
                    return copy
                if await self._make_room(model):
                    copy.held = True
                    log.info("loading %s on %d (%g GB; %g of %g GB held)", model.spec.name, copy.port,
                             model.spec.ram_gb, self.in_use_gb(), self.budget)
                    return copy
                loaded = model.loaded()
                if loaded:
                    # No room for another copy: the busiest model still gets served, by what it has.
                    return min(loaded, key=lambda c: (c.active + c.waiting, c.port))
            left = deadline - time.time()
            if left <= 0:
                raise CapacityError(self.report(model))
            changed = self._changed
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), min(left, 5.0))

    async def _make_room(self, model: Model) -> bool:
        """Whether `model` fits, after unloading idle copies of other models (least recently used
        first) if that is enough. Nothing is unloaded when it would not be."""
        need = model.spec.ram_gb
        free = self.budget - self.in_use_gb()
        if free >= need or not self.evict:
            return free >= need
        idle = sorted(((m, c) for m in self.models if m is not model for c in m.copies
                       if c.loaded and c.state == "awake" and not c.active and not c.waiting),
                      key=lambda mc: mc[1].last)
        if free + sum(m.spec.ram_gb for m, _ in idle) < need:
            return False
        for m, c in idle:
            log.info("unloading idle %s on %d to make room for %s", m.spec.name, c.port, model.spec.name)
            await c.stop()
            free += m.spec.ram_gb
            if free >= need:
                return True
        return free >= need

    def evictable_gb(self, model: Model) -> float:
        """What loading `model` could free by unloading other models' idle copies: nothing unless
        the config allows eviction (`"evict": true`)."""
        if not self.evict:
            return 0.0
        return sum(m.spec.ram_gb for m in self.models if m is not model for c in m.copies
                   if c.loaded and c.state == "awake" and not c.active and not c.waiting)

    def report(self, model: Model) -> dict[str, Any]:
        """What a capacity error says: what is needed, what holds the memory, what can take requests."""
        in_use = self.in_use_gb()
        holding = [{"model": m.spec.name, "copies": len(m.loaded()), "gb": len(m.loaded()) * m.spec.ram_gb,
                    "active": m.active} for m in self.models if m.loaded()]
        accepting = [self.describe(m) for m in self.models if m.accepting()]
        free = self.budget - in_use
        idle_gb = sum(m.spec.ram_gb for m in self.models for c in m.copies
                      if c.loaded and not c.active and not c.waiting) if self.evict else 0
        loadable = [m.spec.name for m in self.models if not m.loaded() and m.spec.ram_gb <= free + idle_gb]
        busy = ", ".join(f"{h['model']} ({h['active']} in flight, {h['gb']:g} GB)" for h in holding) or "nothing"
        names = ", ".join(a["model"] for a in accepting) or "none"
        return {
            "type": "capacity_exceeded", "code": "capacity_exceeded",
            "message": (f"No room to load {model.spec.name}: it needs {model.spec.ram_gb:g} GB, and "
                        f"{in_use:g} of the {self.budget:g} GB budget is held by: {busy}. "
                        f"Loaded and taking requests now: {names}."),
            "model": model.spec.name, "needed_gb": model.spec.ram_gb, "budget_gb": self.budget,
            "in_use_gb": in_use, "holding": holding, "available_models": accepting, "can_load_now": loadable,
        }

    def describe(self, m: Model) -> dict[str, Any]:
        return {"model": m.spec.name, "aliases": m.spec.aliases, "url": f"http://127.0.0.1:{m.spec.port}/v1",
                "copies_loaded": len(m.loaded()), "active": m.active}

    # ------------------------------------------------------------- upkeep

    async def watch(self) -> None:
        while True:
            await asyncio.sleep(10)
            await self.sweep()

    async def sweep(self) -> None:
        """Unload copies idle for their `stop_after`, and take a crashed one out of the ledger."""
        for m in self.models:
            for c in m.copies:
                if not c.loaded or c.active or c.waiting:
                    continue
                crashed = c.proc is not None and c.proc.returncode is not None
                if crashed or (c.state == "awake" and time.time() - c.last >= m.spec.stop_after):
                    log.info("%s on %d %s: unloading", m.spec.name, c.port,
                             "exited" if crashed else f"idle {time.time() - c.last:.0f} s")
                    await c.stop()

    async def sample(self, every: float) -> None:
        """The Mac's readings once, and each loaded model's token rates, every `every` seconds."""
        self.machine = lmp.Machine(lmp.Backend("true", 0, "-", 0, 0))  # its own backend never wakes
        while True:
            await asyncio.sleep(every)
            try:
                base = await self.machine.snapshot()
                base.pop("tokens", None)
                self.machine_latest = base
                with contextlib.suppress(Exception):
                    self.memory_gb = (await asyncio.to_thread(system_memory)).get("used_gb")
                try:
                    await self.read_ram()
                except Exception:  # noqa: BLE001
                    log.exception("RAM reading failed")
                try:
                    await self.read_network()
                except Exception:  # noqa: BLE001
                    log.exception("network reading failed")
                for m in self.models:
                    if not m.loaded():
                        m.latest = None
                        continue
                    fresh = m.history and time.time() - m.history[-1][0] < every + 1
                    m.latest = {**base, "tokens": m.history[-1][1] if fresh else None}
                    if m.active:
                        log.info("%s %s", m.spec.name, lmp.Machine.describe(m.latest, m.active))
            except Exception:  # noqa: BLE001 - a reading must never take the router down
                log.exception("machine snapshot failed")

    async def read_network(self) -> None:
        """The Mac's network speed since the last reading, in MB/s each way."""
        got, sent = await asyncio.to_thread(network_bytes)
        now = time.time()
        if self._net_last is not None:
            t, g, o = self._net_last
            dt = now - t
            if dt > 0 and got >= g and sent >= o:      # counters only go down when an interface resets
                self.network_mbs = (round((got - g) / dt / 1e6, 3), round((sent - o) / dt / 1e6, 3))
        self._net_last = (now, got, sent)

    async def read_ram(self) -> None:
        """What each model and the whole router use now. A copy is its processes' resident memory
        (llama.cpp's mmapped weights are resident pages), and for Splash, whose Metal buffers no
        process size shows, also what it says it holds (`splash_memory_account_bytes`, current:
        weights, KV cache, cached states)."""
        table = await asyncio.to_thread(process_table)
        kids: dict[int, list[int]] = collections.defaultdict(list)
        for pid, (ppid, _) in table.items():
            kids[ppid].append(pid)

        def tree_gb(pid: int) -> float:
            seen, todo, kb = set(), [pid], 0
            while todo:
                p = todo.pop()
                if p in seen or p not in table:
                    continue
                seen.add(p)
                kb += table[p][1]
                todo.extend(kids.get(p, ()))
            return kb / 1024 / 1024

        total = 0.0
        for m in self.models:
            gb, any_loaded = 0.0, False
            for c in m.copies:
                if not c.loaded or c.proc is None or getattr(c.proc, "pid", -1) <= 0:
                    continue
                any_loaded = True
                gb += tree_gb(c.proc.pid)
                if m.spec.splash and c.state == "awake":
                    gb += await splash_held_gb(c)
            m.ram_now = round(gb, 2) if any_loaded else 0.0
            total += m.ram_now
        # The router itself alone: the engines are its children, counted above.
        own = table.get(os.getpid(), (0, 0))[1] / 1024 / 1024
        self.proxy_ram_gb = round(total + own, 2)

    async def rate_loop(self, every: float = 1.0) -> None:
        """Each loaded model's token rates, from its engines' counters, every `every` seconds."""
        while True:
            await asyncio.sleep(every)
            for m in self.models:
                if not m.loaded():
                    m.rates.counters = None
                    m.history.clear()
                    continue
                try:
                    r = await m.rates._rates()
                except Exception:  # noqa: BLE001 - a reading must never take the router down
                    r = None
                if r:
                    m.history.append((time.time(), r))

    def active_keys(self) -> list[dict[str, Any]]:
        """The API keys with requests in flight now and how many each, most first. A request is
        forgotten when it is logged, or after IN_FLIGHT_MAX_S if something kept it from that."""
        now = time.time()
        for k in [k for k, t in self.in_flight.items() if now - t.at > IN_FLIGHT_MAX_S]:
            del self.in_flight[k]
        counts = collections.Counter(t.api_key for t in self.in_flight.values())
        return [{"key": k, "running": n} for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    def ram(self) -> dict[str, Any]:
        """Memory for a notice: what the models hold of the budget, the Mac's use, what is loaded."""
        mem = system_memory() or {}
        return {"held_gb": self.in_use_gb(), "budget_gb": self.budget, "used_gb": mem.get("used_gb"),
                "total_gb": mem.get("total_gb"), "loaded": [m.spec.name for m in self.models if m.loaded()]}

    async def notify_loop(self) -> None:
        """Every `notify.every_s`, an iMessage for each API key that started or stopped working."""
        watch, to, every = self.keywatch, self.config.notify["imessage"], self.notify_every
        try:
            watch.baseline(await self.stats.keys_since(every))
        except Exception:  # noqa: BLE001 - no baseline: keys working now are announced once
            log.exception("could not read the keys active before the start")
        while True:
            await asyncio.sleep(every)
            try:
                running: dict[str, set[str]] = {}
                for t in list(self.in_flight.values()):
                    if time.time() - t.at <= IN_FLIGHT_MAX_S:
                        running.setdefault(t.api_key, set()).add(t.model)
                now = time.time()
                started, stopped = watch.tick(running, now)
                if not started and not stopped:
                    continue
                ram = await asyncio.to_thread(self.ram)
                texts = [rn.started_text(k, r, watch, ram, every) for k, r in started.items()]
                texts += [rn.stopped_text(k, r, watch, ram, every, now) for k, r in stopped.items()]
                for text in texts:
                    log.info("notice: %s", text.replace("\n", " | "))
                    await rn.imessage(to, text)
            except Exception:  # noqa: BLE001 - a bad tick must not end the loop
                log.exception("key notices failed")

    def now(self) -> dict[str, Any]:
        """What the router is doing this moment, for the page's top bar: the Mac's power draw and
        memory bandwidth (its latest reading, every few seconds, loaded or not), requests running and
        waiting, and the loaded models' prefill and decode tokens a second and TFLOPS of model work,
        summed from their engines' counters (rate_loop, once a second); 0 when nothing runs."""
        fresh = [m.history[-1][1] for m in self.models
                 if m.loaded() and m.history and time.time() - m.history[-1][0] < 3]
        machine = self.machine_latest or {}
        return {"watts": (machine.get("watts") or {}).get("system_w"),
                "dram_gbs": ((machine.get("dram") or {}).get("total") or {}).get("avg_gbs"),
                "running": sum(c.active for m in self.models for c in m.copies),
                "waiting": sum(c.waiting for m in self.models for c in m.copies),
                "keys": self.active_keys(), "exclusive": self.exclusive_status(),
                **{k: round(sum(float(r.get(k) or 0) for r in fresh), 3) for k in ("in_tps", "out_tps", "tflops")}}

    async def stop_all(self) -> None:
        await asyncio.gather(*(c.stop() for m in self.models for c in m.copies if c.held or c.proc))

    def status(self) -> dict[str, Any]:
        return {
            "budget_gb": self.budget, "in_use_gb": self.in_use_gb(), "memory": system_memory(),
            "exclusive": self.exclusive_status(),
            "models": [{
                "model": m.spec.name, "aliases": m.spec.aliases, "port": m.spec.port, "ram_gb": m.spec.ram_gb,
                "max_copies": m.spec.copies, "accepting": m.accepting(),
                "copies": [{"port": c.port, "state": c.state if c.loaded else ("stopping" if c.stopping else "stopped"),
                            "active": c.active, "waiting": c.waiting, "idle_s": round(time.time() - c.last)}
                           for c in m.copies],
            } for m in self.models],
        }


def app_for(router: Router, power_every: float = 5.0):
    def port_of(request: Request) -> int | None:
        server = request.scope.get("server")
        return server[1] if server else None

    def model_of(request: Request, content: bytes) -> Model | None:
        port = port_of(request)
        if port in router.by_port:
            return router.by_port[port]
        name = None
        if content:
            with contextlib.suppress(ValueError, AttributeError):
                name = json.loads(content).get("model")
        name = name or request.query_params.get("model")
        return router.resolve(name, None)

    def unknown(request: Request) -> Response:
        return JSONResponse({"error": {"type": "model_not_found", "message": "name a model this router serves",
                                       "models": [m.names for m in router.models]}}, status_code=404)

    def capacity(e: CapacityError) -> Response:
        return JSONResponse({"error": e.report}, status_code=503, headers={"Retry-After": "30"})

    def excluded() -> Response:
        # The wording stays clear of what dex reads as a spent quota (usage.LIMIT_MARKERS).
        return JSONResponse({"error": {
            "type": "exclusive_access", "code": "exclusive_access", "retry_after_s": EXCLUSIVE_RETRY_S,
            "message": "The local models are reserved for other API keys at the moment. Please try again later."}},
            status_code=503, headers={"Retry-After": str(EXCLUSIVE_RETRY_S)})

    def unavailable(e: Exception) -> Response:
        return JSONResponse({"error": {"message": f"local model server unavailable: {e}"}}, status_code=503)

    def wait_of(request: Request) -> float:
        try:
            return min(MAX_WAIT_S, max(0.0, float(request.headers.get(WAIT_HEADER, "0"))))
        except ValueError:
            return 0.0

    async def enter(server: Copy, key: str | None) -> lmp.Done:
        server.waiting += 1
        server.last = time.time()
        slot = False
        try:
            if server.slots is not None:
                await server.slots.acquire()
                slot = True
            router.check_key(key)           # exclusive access may have begun while it waited
            await server.ready()
            router.check_key(key)
            server.active += 1
        except BaseException:
            if slot:
                server.slots.release()
            raise
        finally:
            server.waiting -= 1
        return lmp.Done(server)

    async def admit(model: Model, wait_s: float, trace: rs.Trace | None = None,
                    key: str | None = None) -> tuple[Copy, lmp.Done]:
        """A copy for the request, and its time in flight. The trace gets the time spent waiting
        (for room, or for a slot) and loading the model, when it was not loaded."""
        start = time.perf_counter()
        for _ in range(5):
            copy = await router.place(model, wait_s, key)
            placed = time.perf_counter()
            fresh = copy.state != "awake"
            try:
                done = await enter(copy, key)
            except Evicted:
                continue
            except Excluded:
                router.changed()            # the copy it waited for may be idle now, and make room
                raise
            if trace is not None:
                entered = time.perf_counter() - placed
                trace.loaded_fresh = trace.loaded_fresh or fresh
                trace.load_s = max(trace.load_s, entered if fresh else 0.0)
                trace.wait_s = max(trace.wait_s, (placed - start) + (0.0 if fresh else entered))
                trace.copy_port = copy.port
                trace.model_concurrent = model.active
                trace.other_concurrent = sum(m.active for m in router.models if m is not model)
            return copy, done
        raise RuntimeError("the copy kept being unloaded before the request reached it")

    def record(trace: rs.Trace | None, model: Model, status: int, error: str | None = None) -> None:
        """The request's row, with what its model, all models and the Mac were doing as it ended."""
        if trace is None:
            return
        router.in_flight.pop(id(trace), None)
        trace.status, trace.error = status, error
        trace.t_end = trace.t_end or time.perf_counter()
        start, end = trace.at, time.time()
        each = [r for m in router.models if (r := m.rates_between(start, end))]
        trace.model_tokens = model.rates_between(start, end)
        trace.global_tokens = (sum(r["in_tps"] for r in each), sum(r["out_tps"] for r in each)) if each else None
        if each:
            trace.model_tokens = {**(trace.model_tokens or {}), "global_tflops": sum(r["tflops"] for r in each)}
        trace.machine = router.machine_latest
        trace.mem_used_gb = router.memory_gb
        trace.model_ram_gb = model.ram_now
        trace.model_ram_held_gb = len(model.loaded()) * model.spec.ram_gb
        trace.proxy_ram_gb = router.proxy_ram_gb
        trace.proxy_ram_held_gb = router.in_use_gb()
        trace.net_in_mbs, trace.net_out_mbs = router.network_mbs or (None, None)
        try:
            router.stats.finish(trace)
        except Exception:  # noqa: BLE001 - counting must never fail a request
            log.exception("could not record a request")

    async def models(request: Request) -> Response:
        port = port_of(request)
        shown = [router.by_port[port]] if port in router.by_port else router.models
        free = router.budget - router.in_use_gb()
        return JSONResponse({"object": "list", "budget_gb": router.budget, "free_gb": free, "evict": router.evict,
                             "data": [
            {"id": n, "object": "model", "owned_by": "local", "root": m.spec.name, "ram_gb": m.spec.ram_gb,
             "loaded": bool(m.loaded()), "accepting": m.accepting(),
             "can_load": m.can_load(free + router.evictable_gb(m))} for m in shown for n in m.names]})

    async def status(_: Request) -> Response:
        return JSONResponse(router.status())

    async def stats(request: Request) -> Response:
        q = request.query_params
        try:
            since = datetime.fromisoformat(q["since"]) if q.get("since") else None
            rows = await router.stats.aggregates(q.get("level", "day"), q.get("model", rs.ALL),
                                                 int(q.get("limit", 48)), since, q.get("api_key") or rs.ALL)
        except ValueError as e:
            return JSONResponse({"error": {"message": str(e)}}, status_code=400)
        return JSONResponse({"level": q.get("level", "day"), "model": q.get("model", rs.ALL), "rows": rows,
                             "budgets": router.stats.budget_status()})

    async def requests_(request: Request) -> Response:
        q = request.query_params
        key = q.get("api_key")
        return JSONResponse({"requests": await router.stats.recent(min(1000, int(q.get("limit", 50))),
                                                                     q.get("model"), None if key in (None, "", rs.ALL) else key)})

    async def summary(_: Request) -> Response:
        memory = await asyncio.to_thread(system_memory) or {}
        return JSONResponse({**router.now(), "memory_gb": memory.get("used_gb"), "memory_total_gb": memory.get("total_gb")})

    async def series(request: Request) -> Response:
        q = request.query_params
        models = [m for m in (q.get("models") or "").split(",") if m]
        try:
            # `api_keys` (comma-separated) chooses several clients; `api_key` one, as before.
            keys = [k for k in (q.get("api_keys") or q.get("api_key") or "").split(",") if k] or rs.ALL
            out = await router.stats.series(q.get("level", "day"), models, int(q.get("count", 24)),
                                            max(0, int(q.get("offset", 0))), keys,
                                            [x for x in (q.get("statuses") or "").split(",") if x])
        except ValueError as e:
            return JSONResponse({"error": {"message": str(e)}}, status_code=400)
        out["budgets"] = router.stats.budget_status()
        return JSONResponse(out)

    async def logs(request: Request) -> Response:
        """A page of the logged requests in a window, for the page's Logs tab: `level`, `count`,
        `offset` as /api/series, or `start` and `end` (ISO times: one bar of a chart), `models`,
        `api_keys`, `statuses` and `endpoints` (comma-separated), `page`, `size`, and `sort` as
        `column:asc,column:desc` (the first deciding first)."""
        q = request.query_params
        split = lambda v: [x for x in (v or "").split(",") if x]  # noqa: E731
        sort = [(c, d or "asc") for c, _, d in (x.partition(":") for x in split(q.get("sort")))]
        when = lambda v: datetime.fromisoformat(v).astimezone() if v else None  # noqa: E731
        try:
            out = await router.stats.logs(q.get("level", "day"), int(q.get("count", 24)), max(0, int(q.get("offset", 0))),
                                          split(q.get("models")), split(q.get("api_keys")),
                                          int(q.get("page", 1)), int(q.get("size", 50)), sort,
                                          split(q.get("statuses")), when(q.get("start")), when(q.get("end")),
                                          split(q.get("endpoints")))
        except ValueError as e:
            return JSONResponse({"error": {"message": str(e)}}, status_code=400)
        return JSONResponse(out)

    async def tasks(request: Request) -> Response:
        """Per-model sums of the requests sent with `X-Task-Id`, for the tasks in `ids` (comma-separated):
        {"tasks": {id: [{model, requests, errors, tokens_*, cost_total, *_ms, first_at, last_at}]}}."""
        ids = [x for x in (request.query_params.get("ids") or "").split(",") if x.strip()]
        return JSONResponse({"tasks": await router.stats.task_usage([x.strip() for x in ids[:500]])})

    async def model_list(_: Request) -> Response:
        seen = await router.stats.models_seen()
        names = [m.spec.name for m in router.models] + [m for m in seen if m.lower() not in router.by_name]
        return JSONResponse({"models": names, "loaded": [m.spec.name for m in router.models if m.loaded()],
                             "api_keys": await router.stats.keys_seen(),
                             "statuses": await router.stats.statuses_seen(),
                             "endpoints": await router.stats.endpoints_seen(),
                             "budgets": router.stats.budget_status(), "prices": router.stats.price_status()})

    async def cards(_: Request) -> Response:
        """A card per model for the page's Models tab: what it is (dex's catalog), how the router
        serves it, its list price, what it has served so far, and its latest benchmark run."""
        catalog = read_catalog(router.config.catalog)
        totals, bench = await router.stats.totals(), await router.stats.benchmarks()
        prices = router.stats.price_status()
        out = []
        for m in router.models:
            s = m.spec
            out.append({
                "name": s.name, "aliases": s.aliases, "engine": "Splash" if s.splash else "llama.cpp",
                "serve": Path(s.serve).name, "ports": s.ports, "ram_gb": s.ram_gb, "copies": s.copies,
                "scale_at": s.scale_at, "split_inputs": s.split_inputs, "stop_after": s.stop_after,
                "embeddings": bool(s.split_inputs),
                "loaded": len(m.loaded()), "ram_now": m.ram_now,
                "catalog": catalog.get(s.name.lower()), "price": prices.get(s.name),
                "totals": totals.get(s.name), "benchmark": bench.get(s.name), "maker": maker_of(s.name),
            })
        return JSONResponse({"models": out, "others": sorted(set(bench) - {m.spec.name for m in router.models})})

    async def events(request: Request) -> Response:
        """Server-sent events for the metrics page: `stats` when requests have been recorded (at
        most every EVENTS_EVERY_S), `models` when what is loaded changes, a comment to keep the
        connection open otherwise."""
        def loaded() -> list[list[Any]]:
            return [[m.spec.name, [c.state for c in m.copies if c.loaded]] for m in router.models if m.loaded()]

        async def stream():
            version, models_now = router.stats.version, loaded()
            yield "retry: 3000\n\n"
            yield f"event: models\ndata: {json.dumps({'loaded': [m for m, _ in models_now]})}\n\n"
            quiet = 0.0
            while not await request.is_disconnected():
                new = await router.stats.wait_for_change(version, EVENTS_EVERY_S)
                now = loaded()
                if now != models_now:
                    models_now = now
                    yield f"event: models\ndata: {json.dumps({'loaded': [m for m, _ in now]})}\n\n"
                if new != version:
                    version, quiet = new, 0.0
                    yield f"event: stats\ndata: {json.dumps({'version': new})}\n\n"
                    await asyncio.sleep(EVENTS_EVERY_S)      # at most one redraw every 2 s
                else:
                    quiet += EVENTS_EVERY_S
                    if quiet >= 15:
                        quiet = 0.0
                        yield ": keep-alive\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"cache-control": "no-store", "x-accel-buffering": "no"})

    async def page(_: Request) -> Response:
        return Response(UI_PAGE.read_text(), media_type="text/html; charset=utf-8",
                        headers={"cache-control": "no-store"})

    async def logo(request: Request) -> Response:
        """A maker's logo: only the files makers.json names."""
        name = request.path_params["name"]
        if name not in {m["logo"] for m in makers()} or not (LOGOS / name).is_file():
            return Response(status_code=404)
        kind = {"webp": "image/webp", "png": "image/png", "svg": "image/svg+xml", "jpg": "image/jpeg"}
        return Response((LOGOS / name).read_bytes(), media_type=kind.get(name.rsplit(".", 1)[-1], "application/octet-stream"),
                        headers={"cache-control": "max-age=86400"})

    async def budgets(_: Request) -> Response:
        return JSONResponse({"budgets": router.stats.budget_status()})

    async def prices(_: Request) -> Response:
        return JSONResponse({"prices": router.stats.price_status()})

    async def proxy_status(request: Request) -> Response:
        m = router.by_port.get(port_of(request))
        if m is None:
            return JSONResponse(router.status())
        return JSONResponse({"state": m.pool.state if m.loaded() else "stopped", "active": m.active,
                             "waiting": sum(c.waiting for c in m.copies), "peers": [], "machine": m.latest,
                             "replicas": router.status()["models"][router.models.index(m)]["copies"]})

    async def exclusive(request: Request) -> Response:
        """The API keys with exclusive access; a POST of `{"keys": [...]}` sets them, `[]` for everyone.
        Only as JSON, which a page of another site cannot post here without the CORS it is not given."""
        if request.method == "POST":
            if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return JSONResponse({"error": {"message": "send application/json"}}, status_code=415)
            try:
                keys = (await request.json())["keys"]
                if not isinstance(keys, list) or not all(isinstance(k, str) and k.strip() for k in keys):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return JSONResponse({"error": {"message": '`keys` must be a list of API keys'}}, status_code=400)
            try:
                router.set_exclusive([k.strip()[:64] for k in keys])
            except OSError as e:
                log.exception("could not save the exclusive keys")
                return JSONResponse({"error": {"message": f"not changed, could not save it: {e}"}}, status_code=500)
        return JSONResponse(router.exclusive_status())

    async def unload(request: Request) -> Response:
        body = {}
        with contextlib.suppress(ValueError):
            body = await request.json()
        port = port_of(request)
        target = router.by_port.get(port) or router.resolve((body or {}).get("model"), None)
        chosen = [target] if target else router.models
        busy = 0
        for m in chosen:
            for c in m.copies:
                if c.loaded and (c.active or c.waiting):
                    busy += 1
                elif c.held or c.proc:
                    await c.stop()
        return JSONResponse({"stopped": busy == 0, "busy": busy})

    async def embed_in_parts(request: Request, model: Model, parts: list[bytes], wait_s: float,
                             trace: rs.Trace | None = None, key: str | None = None) -> Response:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in lmp.HOP}
        peak = {"model": 0, "other": 0}

        async def one(body: bytes) -> httpx.Response:
            server, done = await admit(model, wait_s, trace, key)
            if trace is not None:
                peak["model"] = max(peak["model"], trace.model_concurrent)
                peak["other"] = max(peak["other"], trace.other_concurrent)
                trace.t_sent = trace.t_sent or time.perf_counter()
            try:
                return await server.http.request(request.method, f"{server.url}{request.url.path}",
                                                 params=request.query_params, headers=headers, content=body)
            finally:
                Finished(done, router)()

        try:
            replies = await asyncio.gather(*(one(p) for p in parts))
        except Excluded:
            record(trace, model, 503, "exclusive_access")
            return excluded()
        except CapacityError as e:
            record(trace, model, 503, "capacity_exceeded")
            return capacity(e)
        except httpx.HTTPError as e:
            record(trace, model, 502, str(e)[:500])
            return JSONResponse({"error": {"message": f"local model server: {e}"}}, status_code=502)
        except Exception as e:  # noqa: BLE001
            record(trace, model, 503, str(e)[:500])
            return unavailable(e)
        if trace is not None:
            trace.t_done = time.perf_counter()
            trace.model_concurrent, trace.other_concurrent = peak["model"], peak["other"]
        failed = next((r for r in replies if r.status_code >= 400), None)
        if failed is not None:
            record(trace, model, failed.status_code, failed.text[:500])
            return Response(failed.content, status_code=failed.status_code,
                            media_type=failed.headers.get("content-type"))
        try:
            merged = lmp.merge_embeddings([r.json() for r in replies])
        except (ValueError, KeyError, TypeError) as e:
            record(trace, model, 502, f"unreadable reply ({e})")
            return JSONResponse({"error": {"message": f"local model server: unreadable reply ({e})"}}, status_code=502)
        if trace is not None:
            trace.usage = merged.get("usage")
        reply = JSONResponse(merged)
        if trace is not None:
            trace.bytes_out = len(reply.body)
        record(trace, model, 200)
        return reply

    def api_key_of(request: Request) -> str:
        """The key the client sent, which names it (`Authorization: Bearer …`, or `x-api-key`):
        "local" when it sent none. At most 64 characters are kept."""
        auth = request.headers.get("authorization") or ""
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "").strip()
        return key[:64] or rs.DEFAULT_KEY

    async def forward(request: Request) -> Response:
        t0 = time.perf_counter()
        content = await request.body()
        received = len(content)
        model = model_of(request, content)
        if model is None:
            return unknown(request)
        wait_s = wait_of(request)
        path = request.url.path
        trace = (rs.Trace(model=model.spec.name, endpoint=path, t0=t0)
                 if request.method == "POST" and path.startswith("/v1/") else None)
        key = api_key_of(request)
        if trace is not None:
            trace.bytes_in = received
            trace.api_key = key
            trace.task_id = (request.headers.get(TASK_HEADER) or "").strip()[:128] or None
        try:
            router.check_key(key)
        except Excluded:
            record(trace, model, 503, "exclusive_access")
            return excluded()
        if trace is not None:
            if router.keywatch is not None:
                router.keywatch.seen(trace.api_key, model.spec.name)
            router.in_flight[id(trace)] = trace
        if model.spec.split_inputs and request.method == "POST" and path.endswith("/embeddings"):
            parts = lmp.split_embeddings(content, model.spec.split_inputs)
            if parts:
                return await embed_in_parts(request, model, parts, wait_s, trace, key)
        content = served_as(content, model.spec.name)
        if trace is not None:
            content, trace.stream = with_usage(content)
        if model.spec.max_images and path.endswith("/chat/completions"):
            content, dropped = lmp.trim_images(content, model.spec.max_images)
            if dropped:
                log.info("%s: left out the %d oldest images of a request", model.spec.name, dropped)
        try:
            server, done = await admit(model, wait_s, trace, key)
        except Excluded:
            record(trace, model, 503, "exclusive_access")
            return excluded()
        except CapacityError as e:
            log.info("capacity: %s", e)
            record(trace, model, 503, "capacity_exceeded")
            return capacity(e)
        except Exception as e:  # noqa: BLE001 - anything else (the client left) goes on up
            record(trace, model, 503, str(e)[:500])
            return unavailable(e)
        done = Finished(done, router)
        try:
            headers = {k: v for k, v in request.headers.items() if k.lower() not in lmp.HOP}
            upstream = server.http.build_request(request.method, f"{server.url}{path}",
                                                 params=request.query_params, headers=headers, content=content)
            if trace is not None:
                trace.t_sent = time.perf_counter()
            r = await server.http.send(upstream, stream=True)
        except httpx.HTTPError as e:
            done()
            record(trace, model, 502, str(e)[:500])
            return JSONResponse({"error": {"message": f"local model server: {e}"}}, status_code=502)
        except BaseException:
            done()
            raise
        kind = r.headers.get("content-type", "")
        tag = (path.endswith("/chat/completions") and not r.headers.get("content-encoding")
               and ("text/event-stream" in kind or "application/json" in kind))
        tagger = lmp.Tagger(lambda: model.latest, stream="text/event-stream" in kind) if tag else None

        capture = rs.Capture(trace, "text/event-stream" in kind) if trace is not None else None
        if trace is not None:
            trace.stream = "text/event-stream" in kind

        async def body():
            error = None
            try:
                async for chunk in r.aiter_raw():
                    if capture is not None:
                        capture.feed(chunk)
                    out = tagger.feed(chunk) if tagger else chunk
                    if trace is not None:
                        trace.bytes_out += len(out)
                    yield out
                if trace is not None:
                    trace.t_done = time.perf_counter()
                if tagger and (rest := tagger.close()):
                    if trace is not None:
                        trace.bytes_out += len(rest)
                    yield rest
            except BaseException as e:
                error = f"{type(e).__name__}: {e}"[:500]
                raise
            finally:
                await r.aclose()
                done()
                if capture is not None:
                    capture.close()
                    if trace.t_done is None:
                        trace.t_done = time.perf_counter()
                    record(trace, model, r.status_code if error is None else 499, error)

        return lmp.Forwarded(done, r, body(), status_code=r.status_code,
                             headers={k: v for k, v in r.headers.items() if k.lower() not in lmp.HOP})

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        await router.stats.start()
        tasks = [asyncio.create_task(router.watch())]
        if power_every > 0:
            tasks.append(asyncio.create_task(router.sample(power_every)))
            tasks.append(asyncio.create_task(router.rate_loop(1.0)))
        if router.keywatch is not None:
            tasks.append(asyncio.create_task(router.notify_loop()))
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await router.stats.stop()
            await router.stop_all()

    ui = Starlette(routes=[
        Route("/", page, methods=["GET"]),
        Route("/logos/{name}", logo, methods=["GET"]),
        Route("/api/series", series, methods=["GET"]),
        Route("/api/summary", summary, methods=["GET"]),
        Route("/api/events", events, methods=["GET"]),
        Route("/api/models", model_list, methods=["GET"]),
        Route("/api/cards", cards, methods=["GET"]),
        Route("/api/logs", logs, methods=["GET"]),
        Route("/api/tasks", tasks, methods=["GET"]),
        Route("/api/requests", requests_, methods=["GET"]),
        Route("/api/budgets", budgets, methods=["GET"]),
        Route("/api/prices", prices, methods=["GET"]),
        Route("/api/exclusive", exclusive, methods=["GET", "POST"]),
    ])
    main = Starlette(routes=[
        Route("/v1/models", models, methods=["GET"]),
        Route("/router/status", status, methods=["GET"]),
        Route("/router/unload", unload, methods=["POST"]),
        Route("/router/exclusive", exclusive, methods=["GET", "POST"]),
        Route("/router/stats", stats, methods=["GET"]),
        Route("/router/series", series, methods=["GET"]),
        Route("/router/requests", requests_, methods=["GET"]),
        Route("/router/budgets", budgets, methods=["GET"]),
        Route("/router/prices", prices, methods=["GET"]),
        Route("/proxy/status", proxy_status, methods=["GET"]),
        Route("/proxy/release", unload, methods=["POST"]),
        Route("/{path:path}", forward, methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
    ], lifespan=lifespan)
    ui_port = router.ui_port

    async def app(scope, receive, send) -> None:
        # The metrics page has a port of its own; everything else (and the lifespan) is the router's.
        if scope["type"] == "http" and ui_port and (scope.get("server") or (None, None))[1] == ui_port:
            await ui(scope, receive, send)
        else:
            await main(scope, receive, send)
    return app


def served_as(content: bytes, name: str) -> bytes:
    """The request with its `model` set to the name the engine serves, when it gave an alias or another port's name."""
    if not content or b'"model"' not in content:
        return content
    try:
        body = json.loads(content)
    except ValueError:
        return content
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or body["model"] == name:
        return content
    body["model"] = name
    return json.dumps(body).encode()


def read_catalog(path: str) -> dict[str, dict[str, Any]]:
    """dex's local models by served name (lower case), the first entry for each; {} without one."""
    try:
        entries = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for e in entries if isinstance(entries, list) else []:
        name = str(e.get("served") or e.get("id") or "").lower()
        if name and name not in out:
            out[name] = {k: e.get(k) for k in ("id", "name", "context", "output", "released", "moe",
                                                "active_params_b", "images", "priced_as")}
    return out


def network_bytes() -> tuple[int, int]:
    """Bytes received and sent so far by the Mac's Ethernet and Wi-Fi interfaces (`en*`, from
    `netstat -ibn`'s link rows). Tunnels (Tailscale's utun), loopback and bridges are left out:
    what goes through them is counted again on an `en` interface, or never leaves the Mac."""
    out = subprocess.run(["netstat", "-ibn"], capture_output=True, text=True, timeout=10).stdout
    got, sent = 0, 0
    for line in out.splitlines():
        cols = line.split()
        if len(cols) >= 10 and cols[0].startswith("en") and cols[2].startswith("<Link#"):
            with contextlib.suppress(ValueError):
                got, sent = got + int(cols[-5]), sent + int(cols[-2])
    return got, sent


def process_table() -> dict[int, tuple[int, int]]:
    """Every process: pid -> (parent pid, resident KB)."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,rss="], capture_output=True, text=True, timeout=10).stdout
    table = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(x.isdigit() for x in parts):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]))
    return table


async def splash_held_gb(copy: "Copy") -> float:
    """What a Splash server says it holds now, in GB: the sum of its memory accounts' current bytes."""
    try:
        r = await copy.http.get(f"{copy.url}/metrics", timeout=3)
    except httpx.HTTPError:
        return 0.0
    total = 0.0
    for line in r.text.splitlines():
        if line.startswith("splash_memory_account_bytes{") and 'measure="current"' in line:
            with contextlib.suppress(ValueError, IndexError):
                total += float(line.rsplit(" ", 1)[1])
    return total / 2**30


def with_usage(content: bytes) -> tuple[bytes, bool]:
    """A streaming request asks for the closing usage chunk (`stream_options.include_usage`), so
    its tokens can be counted; and whether it streams."""
    if not content or b'"stream"' not in content:
        return content, False
    try:
        body = json.loads(content)
    except ValueError:
        return content, False
    if not isinstance(body, dict) or body.get("stream") is not True:
        return content, False
    opts = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
    if opts.get("include_usage"):
        return content, True
    body["stream_options"] = {**opts, "include_usage": True}
    return json.dumps(body).encode(), True


def sockets(ports: list[int]) -> list[socket.socket]:
    """Each port on loopback, IPv4 and IPv6: browsers resolve localhost to ::1 first. IPv6 is
    skipped where the machine has none."""
    out = []
    for port in ports:
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            s = socket.socket(family, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            try:
                s.bind((host, port))
            except OSError:
                s.close()
                if family == socket.AF_INET6:
                    continue
                raise
            s.listen(2048)
            s.setblocking(False)
            out.append(s)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="~/.dex/router.json")
    ap.add_argument("--power-every", type=float, default=5.0,
                    help="seconds between machine readings (power, bandwidth, token rates); 0 turns them off")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = Config.load(a.config)
    router = Router(config)
    ports = [config.listen, *(p for m in config.models for p in m.ports)] + ([router.ui_port] if router.ui_port else [])
    server = uvicorn.Server(uvicorn.Config(app_for(router, a.power_every), log_level="warning",
                                           timeout_graceful_shutdown=60))
    log.info("serving %d models on %s within %g GB", len(config.models), ports, config.budget_gb)
    asyncio.run(server.serve(sockets=sockets(ports)))


if __name__ == "__main__":
    main()

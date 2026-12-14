"""What the model router served, request by request, in its own Postgres database (dex_stats).

No content is kept: per request the model, tokens (in, cached, out, reasoning), times (total,
network, waiting for a slot or for room, loading the model, prefill, decode), speeds (the
request's own, its model's and every model's at the time), how many requests its model and
the others had in flight, how many it and all models have served, what it would have cost at
the model's list price, how much of each soft budget the month has used, and the Mac's
readings (watts, DRAM bandwidth, TFLOPS of model work, GPU busy share, memory in use), with RAM
in GB: what the request's model and the whole router (every model plus itself) use, measured
every 5 s, beside what the router's ledger has reserved for them.

- Prices come from OpenCode's model list (`opencode api GET /api/model`), read every hour: a
  model's `prices` names candidates as `provider/model`, the standard API first (OpenCode's
  `huggingface`, `opencode`, ...), `opencode-go/...` only for a model the others do not list.
  A price is a row in `prices`; a new row is added only when it changes, and a model no longer
  listed keeps its last known price.
- Budgets are soft: nothing is refused or slowed, they are only measured. Each request carries
  the month-to-date spend and its share of the global budget (and of its model's, if any).
- Rows are kept in memory and written in batches (every `flush_s`, or sooner past
  FLUSH_ROWS), and each batch adds itself to the hourly, daily, weekly, monthly and yearly
  `rollups`, per model and for all ('*'), so the aggregates are read, not computed.
- Each request is logged with the API key its client sent ("local" when none), a row of
  `api_keys` its `api_key_id` points to: a name each client is given (dex's
  "dex-studio-<project>", the OpenCode app's "opencode-studio", the benchmark's "benchmark"),
  not a secret, as the router checks none. The rollups are kept for all keys ('*') and for
  each, by its name.
- The rollups are kept for every HTTP status ('*') and for each, as text ("200", "499"), so the
  page can chart only the failed requests, or only the ones that went through.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from itertools import product
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

log = logging.getLogger("model_router.stats")

LEVELS = ("minute", "hour", "day", "week", "month", "year")
ALL = "*"
#: The API key of a request that sent none, and of every request logged before keys were.
DEFAULT_KEY = "local"
FLUSH_ROWS = 500
MAX_BUFFER = 100_000
HEAD = TAIL = 65536

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id serial PRIMARY KEY,
    name text UNIQUE NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS prices (
    id bigserial PRIMARY KEY,
    model text NOT NULL,
    source text NOT NULL,
    input double precision, output double precision, cache_read double precision,
    cache_write double precision, reasoning double precision,
    tiers jsonb NOT NULL DEFAULT '[]',
    first_seen timestamptz NOT NULL DEFAULT now(),
    last_seen timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS prices_model ON prices (model, id DESC);
CREATE TABLE IF NOT EXISTS budgets (
    id serial PRIMARY KEY,
    name text UNIQUE NOT NULL,
    model text,
    period text NOT NULL DEFAULT 'month',
    usd double precision NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS requests (
    id bigserial PRIMARY KEY,
    at timestamptz NOT NULL,
    model text NOT NULL,
    endpoint text NOT NULL,
    status int NOT NULL,
    stream boolean NOT NULL DEFAULT false,
    copy_port int,
    loaded_fresh boolean NOT NULL DEFAULT false,
    tokens_in int, tokens_cached int, tokens_out int, tokens_reasoning int, prefill_tokens int,
    total_ms real, network_ms real, wait_ms real, load_ms real, prefill_ms real, decode_ms real,
    in_tps real, out_tps real,
    model_in_tps real, model_out_tps real, global_in_tps real, global_out_tps real,
    model_concurrent int, other_concurrent int,
    model_requests bigint, global_requests bigint,
    price_id bigint REFERENCES prices (id),
    cost_input double precision, cost_cached double precision, cost_reasoning double precision,
    cost_output double precision, cost_total double precision,
    budget_id int REFERENCES budgets (id), budget_used_usd double precision, budget_pct real,
    model_budget_id int REFERENCES budgets (id), model_budget_pct real,
    watts real, dram_gbs real, tflops real, gpu_util real, mem_used_gb real,
    error text
);
ALTER TABLE requests ADD COLUMN IF NOT EXISTS model_ram_gb real;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS model_ram_held_gb real;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS proxy_ram_gb real;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS proxy_ram_held_gb real;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS bytes_in bigint;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS bytes_out bigint;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS net_in_mbs real;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS net_out_mbs real;
ALTER TABLE requests ADD COLUMN IF NOT EXISTS api_key_id int REFERENCES api_keys (id);
CREATE INDEX IF NOT EXISTS requests_api_key_at ON requests (api_key_id, at);
ALTER TABLE requests ADD COLUMN IF NOT EXISTS task_id text;
CREATE INDEX IF NOT EXISTS requests_task_id ON requests (task_id) WHERE task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS requests_at ON requests (at);
CREATE INDEX IF NOT EXISTS requests_model_at ON requests (model, at);
CREATE TABLE IF NOT EXISTS rollups (
    level text NOT NULL,
    bucket timestamptz NOT NULL,
    model text NOT NULL,
    requests bigint NOT NULL DEFAULT 0, errors bigint NOT NULL DEFAULT 0, loads bigint NOT NULL DEFAULT 0,
    tokens_in bigint NOT NULL DEFAULT 0, tokens_cached bigint NOT NULL DEFAULT 0,
    tokens_out bigint NOT NULL DEFAULT 0, tokens_reasoning bigint NOT NULL DEFAULT 0,
    prefill_tokens bigint NOT NULL DEFAULT 0, decode_tokens bigint NOT NULL DEFAULT 0,
    cost_input double precision NOT NULL DEFAULT 0, cost_cached double precision NOT NULL DEFAULT 0,
    cost_reasoning double precision NOT NULL DEFAULT 0, cost_output double precision NOT NULL DEFAULT 0,
    cost_total double precision NOT NULL DEFAULT 0,
    total_ms double precision NOT NULL DEFAULT 0, network_ms double precision NOT NULL DEFAULT 0,
    wait_ms double precision NOT NULL DEFAULT 0, load_ms double precision NOT NULL DEFAULT 0,
    prefill_ms double precision NOT NULL DEFAULT 0, decode_ms double precision NOT NULL DEFAULT 0,
    max_concurrent int NOT NULL DEFAULT 0,
    watts_sum double precision NOT NULL DEFAULT 0, watts_n bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (level, bucket, model)
);
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS ram_gb_sum double precision NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS ram_n bigint NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS max_ram_gb real NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS dram_sum double precision NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS dram_n bigint NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS gpu_sum double precision NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS gpu_n bigint NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS tflops_sum double precision NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS tflops_n bigint NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS bytes_in bigint NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS bytes_out bigint NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS net_in_sum double precision NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS net_out_sum double precision NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS net_n bigint NOT NULL DEFAULT 0;
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS api_key text NOT NULL DEFAULT '*';
ALTER TABLE rollups ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT '*';
DO $$ BEGIN
    IF (SELECT count(*) FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
        WHERE i.indrelid = 'rollups'::regclass AND i.indisprimary) < 5 THEN
        ALTER TABLE rollups DROP CONSTRAINT rollups_pkey;
        ALTER TABLE rollups ADD PRIMARY KEY (level, bucket, model, api_key, status);
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS benchmarks (
    id bigserial PRIMARY KEY,
    run text NOT NULL,
    at timestamptz NOT NULL,
    model text NOT NULL,
    kind text NOT NULL,
    data jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS benchmarks_model_at ON benchmarks (model, at);
"""

COLUMNS = (
    "at", "model", "endpoint", "status", "stream", "copy_port", "loaded_fresh",
    "tokens_in", "tokens_cached", "tokens_out", "tokens_reasoning", "prefill_tokens",
    "total_ms", "network_ms", "wait_ms", "load_ms", "prefill_ms", "decode_ms", "in_tps", "out_tps",
    "model_in_tps", "model_out_tps", "global_in_tps", "global_out_tps",
    "model_concurrent", "other_concurrent", "model_requests", "global_requests",
    "price_id", "cost_input", "cost_cached", "cost_reasoning", "cost_output", "cost_total",
    "budget_id", "budget_used_usd", "budget_pct", "model_budget_id", "model_budget_pct",
    "watts", "dram_gbs", "tflops", "gpu_util", "mem_used_gb", "error",
    "model_ram_gb", "model_ram_held_gb", "proxy_ram_gb", "proxy_ram_held_gb",
    "bytes_in", "bytes_out", "net_in_mbs", "net_out_mbs", "api_key_id", "task_id",
)
#: What /api/tasks sums of a task's requests, per model.
TASK_SUMS = ("tokens_in", "tokens_cached", "tokens_out", "tokens_reasoning", "prefill_tokens", "cost_total",
             "total_ms", "network_ms", "wait_ms", "load_ms", "prefill_ms", "decode_ms")
SUMS = ("requests", "errors", "loads", "tokens_in", "tokens_cached", "tokens_out", "tokens_reasoning",
        "prefill_tokens", "decode_tokens", "cost_input", "cost_cached", "cost_reasoning", "cost_output",
        "cost_total", "total_ms", "network_ms", "wait_ms", "load_ms", "prefill_ms", "decode_ms",
        "watts_sum", "watts_n", "ram_gb_sum", "ram_n", "dram_sum", "dram_n", "gpu_sum", "gpu_n",
        "tflops_sum", "tflops_n", "bytes_in", "bytes_out", "net_in_sum", "net_out_sum", "net_n")


# ---------------------------------------------------------------- one request


@dataclass
class Trace:
    """What the router saw of one request, in perf_counter seconds; Stats.finish makes it a row."""

    model: str
    endpoint: str
    t0: float = field(default_factory=time.perf_counter)
    at: float = field(default_factory=time.time)
    stream: bool = False
    status: int = 0
    error: str | None = None
    wait_s: float = 0.0
    load_s: float = 0.0
    loaded_fresh: bool = False
    copy_port: int | None = None
    t_sent: float | None = None
    t_first: float | None = None
    t_done: float | None = None
    t_end: float | None = None
    usage: dict | None = None
    metrics: dict | None = None
    timings: dict | None = None
    model_concurrent: int = 0
    other_concurrent: int = 0
    model_tokens: dict | None = None
    global_tokens: tuple[float, float] | None = None
    machine: dict | None = None
    mem_used_gb: float | None = None
    #: RAM in GB: the model's copies and every model plus the router, measured and as reserved.
    model_ram_gb: float | None = None
    model_ram_held_gb: float | None = None
    proxy_ram_gb: float | None = None
    proxy_ram_held_gb: float | None = None
    #: The request's own bytes, as the client sent its body and as the reply went back.
    bytes_in: int | None = None
    bytes_out: int = 0
    #: The API key the client sent (Authorization: Bearer, or x-api-key): which client it is.
    api_key: str = "local"
    #: The client's own name for the job the request belongs to (`X-Task-Id`), if it sent one.
    task_id: str | None = None
    #: The Mac's network speed (its en* interfaces) in MB/s, sampled as the request ended.
    net_in_mbs: float | None = None
    net_out_mbs: float | None = None


class Capture:
    """Reads a reply on its way through for its usage and the engine's timings: every `data:`
    line of a stream that carries them (and when the first one came), or the head and tail of a
    JSON reply (an embeddings reply puts `usage` before its vectors, a chat reply after them)."""

    KEYS = (b'"usage"', b'"metrics"', b'"timings"')

    def __init__(self, trace: Trace, stream: bool) -> None:
        self.trace, self.stream = trace, stream
        self.pending = b""
        self.head = b""
        self.tail = b""

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self.trace.t_first is None:
            self.trace.t_first = time.perf_counter()
        if not self.stream:
            if len(self.head) < HEAD:
                self.head += chunk[:HEAD - len(self.head)]
            self.tail = (self.tail + chunk)[-TAIL:]
            return
        self.pending += chunk
        *lines, self.pending = self.pending.split(b"\n")
        for line in lines:
            self._line(line)

    def _line(self, line: bytes) -> None:
        body = line.strip()
        if not body.startswith(b"data:") or not any(k in body for k in self.KEYS):
            return
        try:
            obj = json.loads(body[5:])
        except ValueError:
            return
        if isinstance(obj, dict):
            self._take(obj)

    def _take(self, obj: dict) -> None:
        for key in ("usage", "metrics", "timings"):
            if isinstance(obj.get(key), dict):
                setattr(self.trace, key, obj[key])

    def close(self) -> None:
        if self.stream:
            if self.pending:
                self._line(self.pending)
            return
        whole = self.head if len(self.head) < HEAD else None
        if whole is not None and len(self.tail) <= len(self.head):
            try:
                obj = json.loads(whole)
                if isinstance(obj, dict):
                    self._take(obj)
                    return
            except ValueError:
                pass
        for part in (self.head, self.tail):
            for key in ("usage", "metrics", "timings"):
                found = _object_after(part, f'"{key}"'.encode())
                if found is not None:
                    setattr(self.trace, key, found)


def _object_after(raw: bytes, key: bytes) -> dict | None:
    at = raw.rfind(key)
    if at < 0:
        return None
    brace = raw.find(b"{", at + len(key))
    if brace < 0 or raw[at + len(key):brace].strip() != b":":
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw[brace:].decode("utf-8", "replace"))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


# ------------------------------------------------------------------- prices


def opencode_binary() -> str | None:
    found = shutil.which("opencode")
    if found:
        return found
    for p in (Path.home() / ".opencode" / "bin" / "opencode", Path("/opt/homebrew/bin/opencode")):
        if p.exists():
            return str(p)
    return None


def read_opencode_prices() -> dict[str, list[dict]]:
    """Every model OpenCode lists with a price, as `provider/model` -> its `cost` list."""
    binary = opencode_binary()
    if binary is None:
        return {}
    for mode in ([], ["--standalone"]):
        try:
            out = subprocess.run([binary, "api", *mode, "GET", "/api/model"], capture_output=True, text=True,
                                 timeout=90, cwd=str(Path.home())).stdout
            data = json.loads(out).get("data") or []
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            continue
        found = {f"{m['providerID']}/{m['id']}": m["cost"] for m in data
                 if isinstance(m, dict) and m.get("providerID") and m.get("id") and m.get("cost")}
        if found:
            return found
    return {}


def price_of(cost: list[dict]) -> dict[str, Any]:
    """OpenCode's cost list as one price: its base rates, and the rest as context tiers."""
    base = next((c for c in cost if not c.get("tier")), cost[0])

    def rates(c: dict) -> dict[str, float]:
        cache = c.get("cache") or {}
        return {"input": float(c.get("input") or 0), "output": float(c.get("output") or 0),
                "cache_read": float(cache.get("read") or 0), "cache_write": float(cache.get("write") or 0),
                "reasoning": float(c["reasoning"]) if c.get("reasoning") is not None else None}
    tiers = [{"above": int((c.get("tier") or {}).get("size") or 0), **rates(c)} for c in cost if c.get("tier")]
    return {**rates(base), "tiers": sorted(tiers, key=lambda t: t["above"])}


def cost_of(price: dict[str, Any] | None, tokens_in: int, cached: int, out: int, reasoning: int
            ) -> dict[str, float] | None:
    """Dollars for each kind of token at `price` (per million): uncached input, cached input,
    reasoning (at the reasoning rate, else the output rate) and the rest of the output."""
    if not price:
        return None
    rates = price
    for tier in price.get("tiers") or []:
        if tokens_in > tier["above"]:
            rates = tier
    cached = min(cached, tokens_in)
    reasoning = min(reasoning, out)
    parts = {
        "cost_input": (tokens_in - cached) * rates["input"],
        "cost_cached": cached * rates["cache_read"],
        "cost_reasoning": reasoning * (rates["reasoning"] if rates.get("reasoning") is not None else rates["output"]),
        "cost_output": (out - reasoning) * rates["output"],
    }
    parts = {k: v / 1e6 for k, v in parts.items()}
    parts["cost_total"] = sum(parts.values())
    return parts


def same_price(a: dict | None, b: dict | None) -> bool:
    keys = ("source", "input", "output", "cache_read", "cache_write", "reasoning", "tiers")
    return bool(a and b) and all(a.get(k) == b.get(k) for k in keys)


# ------------------------------------------------------------------ buckets


def window_of(level: str, count: int, offset: int = 0, now: float | None = None) -> tuple[list[datetime], datetime | None]:
    """The starts of `count` buckets of `level`, oldest first, ending `offset` windows before the
    one now runs in; and where the window ends (the next window's first start; None for the
    current one, which runs until now)."""
    if level not in LEVELS:
        raise ValueError(f"level is one of {', '.join(LEVELS)}")
    starts = [buckets(time.time() if now is None else now)[level]]
    for _ in range(count * (offset + 1) - 1):
        starts.append(buckets(starts[-1].timestamp() - 1)[level])
    ordered = starts[::-1]
    n = len(ordered)
    return ordered[n - count * (offset + 1):n - count * offset], (ordered[n - count * offset] if offset else None)


def buckets(at: float) -> dict[str, datetime]:
    """The start of the minute, hour, day, week (Monday), month and year `at` falls in, local time.

    Each start is worked out on the wall clock and only then given its UTC offset, the one in force
    at that start: across a daylight-saving change a month or day starts at another offset than
    `at` has (November 1 at 00:00 is PDT even when `at` is in PST)."""
    t = datetime.fromtimestamp(at)                      # naive, local wall clock
    day = t.replace(hour=0, minute=0, second=0, microsecond=0)
    hour = t.replace(minute=0, second=0, microsecond=0)
    local = {"minute": t.replace(second=0, microsecond=0), "hour": hour, "day": day,
             "week": day - timedelta(days=day.weekday()), "month": day.replace(day=1),
             "year": day.replace(month=1, day=1)}
    out = {k: v.astimezone() for k, v in local.items()}
    # The hour and minute an instant is in keep its own offset: in the repeated hour of a fall-back
    # night the wall clock alone cannot tell the two hours apart.
    own = datetime.fromtimestamp(at).astimezone().tzinfo
    out["minute"], out["hour"] = (local["minute"].replace(tzinfo=own), hour.replace(tzinfo=own))
    return out


#: A log row's ids that point at another table, each shown as what it points at, in its place.
LOG_DISPLAY = {"api_key_id": "api_key", "price_id": "price", "budget_id": "budget", "model_budget_id": "model_budget"}
#: How the logs sort by those (the rest by their own column).
SORT_AS = {"api_key": f"coalesce(k.name, '{DEFAULT_KEY}')", "price": "p.source", "budget": "b.name",
           "model_budget": "mb.name"}


def log_columns(names: list[str]) -> list[str]:
    """`requests` columns as the logs give them: each id in LOG_DISPLAY replaced by its display column."""
    return [LOG_DISPLAY.get(n, n) for n in names]


def price_text(p: dict[str, Any] | None) -> str | None:
    """A price as a log shows it: where it is listed, and its dollars per million tokens."""
    if not p:
        return None
    usd = lambda v: "–" if v is None else f"${v:g}"  # noqa: E731
    cached = p.get("cache_read") if p.get("cache_read") is not None else p.get("input")
    return f"{p['source']} · {usd(p.get('input'))} in, {usd(cached)} cached, {usd(p.get('output'))} out /M"


def status_list(statuses: list[str | int] | None) -> list[str]:
    """HTTP statuses as the rollups keep them (text), '*' and blanks left out; anything not a number
    is refused."""
    out = [str(int(x)) for x in (statuses or []) if str(x).strip() and str(x) != ALL]
    return list(dict.fromkeys(out))


def _num(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


# -------------------------------------------------------------------- stats


class Stats:
    """The router's log of requests: rows in memory, written in batches with their rollups."""

    def __init__(self, dsn: str | None, *, prices: dict[str, list[str]] | None = None,
                 budgets: list[dict[str, Any]] | None = None, flush_s: float = 10.0,
                 prices_every_s: float = 3600.0, read_prices=read_opencode_prices) -> None:
        self.dsn = dsn
        self.refs = prices or {}
        self.budget_config = budgets if budgets is not None else [{"name": "global", "usd": 1000.0}]
        self.flush_s, self.prices_every_s = flush_s, prices_every_s
        self.read_prices = read_prices
        self.pool = None
        self.buffer: list[dict[str, Any]] = []
        self.lock = asyncio.Lock()
        #: model -> (price id or None, price) as known now.
        self.prices: dict[str, tuple[int | None, dict[str, Any]]] = {}
        #: name -> {id, model, usd}; and what each has spent this month: (month start, usd).
        self.budgets: dict[str, dict[str, Any]] = {
            b["name"]: {"id": None, "model": b.get("model"), "usd": float(b["usd"])} for b in self.budget_config}
        self.spent: dict[str, tuple[datetime, float]] = {}
        self.counts: dict[str, int] = {}
        #: api_keys ids by name, as written.
        self.key_ids: dict[str, int] = {}
        #: The HTTP statuses requests have ended with, once read (statuses_seen); None until then.
        self._statuses: set[int | str] | None = None
        #: The endpoints requests have been sent to, once read (endpoints_seen); None until then.
        self._endpoints: set[str] | None = None
        self.total = 0
        self.tasks: list[asyncio.Task] = []
        #: Bumped with every request recorded, for pages that follow along (`wait_for_change`).
        self.version = 0
        self._recorded: asyncio.Event | None = None

    # ---------------------------------------------------------- lifecycle

    async def start(self) -> None:
        if self.dsn:
            import asyncpg
            try:
                self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=4)
                async with self.pool.acquire() as c:
                    await c.execute(SCHEMA)
                await self._load()
            except Exception:  # noqa: BLE001 - stats must never keep the router from serving
                log.exception("stats database unavailable: counting in memory only")
                if self.pool is not None:
                    await self.pool.close()
                self.pool = None
        await self.refresh_prices()
        self.tasks = [asyncio.create_task(self._flusher()), asyncio.create_task(self._pricer())]

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await self.flush()
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    async def _load(self) -> None:
        """Budgets from the config into their table; counts, month spend and last prices back."""
        async with self.pool.acquire() as c:
            for b in self.budget_config:
                await c.execute(
                    """INSERT INTO budgets (name, model, period, usd) VALUES ($1, $2, 'month', $3)
                       ON CONFLICT (name) DO UPDATE SET model = $2, usd = $3, updated_at = now()
                       WHERE budgets.model IS DISTINCT FROM $2 OR budgets.usd <> $3""",
                    b["name"], b.get("model"), float(b["usd"]))
            names = [b["name"] for b in self.budget_config]
            rows = await c.fetch("SELECT id, name, model, usd FROM budgets WHERE name = ANY($1::text[])", names)
            self.budgets = {r["name"]: {"id": r["id"], "model": r["model"], "usd": r["usd"]} for r in rows}
            for r in await c.fetch("SELECT model, sum(requests)::bigint AS n FROM rollups WHERE level = 'year' "
                                   "AND api_key = '*' AND status = '*' GROUP BY model"):
                if r["model"] == ALL:
                    self.total = int(r["n"])
                else:
                    self.counts[r["model"]] = int(r["n"])
            month = buckets(time.time())["month"]
            for r in await c.fetch("SELECT model, cost_total FROM rollups WHERE level = 'month' AND bucket = $1 AND api_key = '*' "
                                   "AND status = '*'",
                                   month):
                self.spent[r["model"]] = (month, float(r["cost_total"]))
            for r in await c.fetch("SELECT DISTINCT ON (model) * FROM prices ORDER BY model, id DESC"):
                self.prices[r["model"]] = (r["id"], self._price_row(r))

    @staticmethod
    def _price_row(r) -> dict[str, Any]:
        tiers = r["tiers"]
        return {"source": r["source"], "input": r["input"], "output": r["output"], "cache_read": r["cache_read"],
                "cache_write": r["cache_write"], "reasoning": r["reasoning"],
                "tiers": json.loads(tiers) if isinstance(tiers, str) else (tiers or [])}

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(self.flush_s)
            try:
                await self.flush()
            except Exception:  # noqa: BLE001
                log.exception("stats flush failed: rows kept for the next one")

    async def _pricer(self) -> None:
        while True:
            await asyncio.sleep(self.prices_every_s)
            try:
                await self.refresh_prices()
            except Exception:  # noqa: BLE001
                log.exception("price refresh failed: the last known prices stay")

    # ------------------------------------------------------------ prices

    async def refresh_prices(self) -> None:
        """Each model's price from OpenCode's list, its first listed candidate; a new `prices`
        row only when it changed. A model nothing lists keeps its last known price."""
        if not self.refs:
            return
        listed = await asyncio.to_thread(self.read_prices)
        if not listed:
            log.info("no prices from OpenCode: keeping the last known ones")
            return
        for model, refs in self.refs.items():
            ref = next((r for r in refs if r in listed), None)
            if ref is None:
                continue
            price = {"source": ref, **price_of(listed[ref])}
            known = self.prices.get(model)
            if known and same_price(known[1], price):
                if self.pool is not None and known[0] is not None:
                    await self.pool.execute("UPDATE prices SET last_seen = now() WHERE id = $1", known[0])
                continue
            pid = None
            if self.pool is not None:
                pid = await self.pool.fetchval(
                    """INSERT INTO prices (model, source, input, output, cache_read, cache_write, reasoning, tiers)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb) RETURNING id""",
                    model, ref, price["input"], price["output"], price["cache_read"], price["cache_write"],
                    price["reasoning"], json.dumps(price["tiers"]))
            log.info("price for %s: %s (%s in, %s out per million)", model, ref, price["input"], price["output"])
            self.prices[model] = (pid, price)

    # ----------------------------------------------------------- requests

    def finish(self, trace: Trace) -> dict[str, Any]:
        """The row for a request that has ended, counted and buffered for the next write."""
        t = trace
        end = t.t_end or time.perf_counter()
        total = (end - t.t0) * 1000
        u = t.usage or {}
        tokens_in = int(u.get("prompt_tokens") or 0) if t.usage else None
        details = u.get("prompt_tokens_details") or {}
        timings = t.timings or {}
        cached = details.get("cached_tokens")
        if cached is None and "cache_n" in timings:
            cached = timings["cache_n"]
        cached = int(cached or 0) if t.usage else None
        embeddings = t.endpoint.endswith("embeddings")
        out = None if embeddings or not t.usage else int(u.get("completion_tokens") or 0)
        reasoning = None if out is None else int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)

        # Prefill and decode: the engine's own figures when it gives them, else the stream's.
        lat = ((t.metrics or {}).get("request_latency") or {})
        engine_wait = float(lat.get("queue_to_start_ms") or 0)
        prefill = decode = None
        if "ttft_ms" in lat or "start_to_first_token_ms" in lat:
            prefill = max(0.0, float(lat.get("ttft_ms", lat.get("start_to_first_token_ms")) or 0) - engine_wait)
            decode = float(lat.get("first_token_to_done_ms") or 0)
        elif "prompt_ms" in timings:
            prefill, decode = float(timings["prompt_ms"]), float(timings.get("predicted_ms") or 0)
        elif t.t_sent is not None and t.t_done is not None:
            if embeddings or not t.stream or t.t_first is None:
                prefill, decode = (t.t_done - t.t_sent) * 1000, 0.0
            else:
                prefill, decode = (t.t_first - t.t_sent) * 1000, (t.t_done - t.t_first) * 1000
        wait = t.wait_s * 1000 + engine_wait
        load = t.load_s * 1000
        network = max(0.0, total - wait - load - (prefill or 0) - (decode or 0))
        prefill_tokens = ((t.metrics or {}).get("prefill") or {}).get("tokens") or timings.get("prompt_n")
        if prefill_tokens is None and tokens_in is not None:
            prefill_tokens = tokens_in - (cached or 0)
        in_tps = prefill_tokens / (prefill / 1000) if prefill and prefill_tokens else None
        # One token out (a prefill benchmark's max_tokens=1) has nothing to decode: its "decode
        # time" is a few microseconds, which would make it tens of thousands of tokens a second.
        out_tps = out / (decode / 1000) if out and out >= MIN_DECODE_TOKENS and decode else None

        ok = 200 <= t.status < 400
        if ok:
            self.counts[t.model] = self.counts.get(t.model, 0) + 1
            self.total += 1
        price_id, price = self.prices.get(t.model, (None, None))
        cost = cost_of(price, tokens_in or 0, cached or 0, out or 0, reasoning or 0) if ok and t.usage else None
        month = buckets(t.at)["month"]
        spent_cost = (cost or {}).get("cost_total", 0.0)
        for key in (ALL, t.model):
            since, usd = self.spent.get(key, (month, 0.0))
            self.spent[key] = (month, (usd if since == month else 0.0) + spent_cost)
        budget = next((b for b in self.budgets.values() if not b.get("model")), None)
        mine = next((b for b in self.budgets.values() if b.get("model") == t.model), None)
        used_all = self.spent[ALL][1]
        machine = t.machine or {}
        tokens = t.model_tokens or {}
        row = {
            "at": datetime.fromtimestamp(t.at).astimezone(), "model": t.model, "endpoint": t.endpoint,
            "api_key": t.api_key or DEFAULT_KEY, "api_key_id": None,   # its id is found when it is written
            "status": t.status, "stream": t.stream, "copy_port": t.copy_port, "loaded_fresh": t.loaded_fresh,
            "tokens_in": tokens_in, "tokens_cached": cached, "tokens_out": out, "tokens_reasoning": reasoning,
            "prefill_tokens": int(prefill_tokens) if prefill_tokens is not None else None,
            "total_ms": total, "network_ms": network, "wait_ms": wait, "load_ms": load,
            "prefill_ms": prefill, "decode_ms": decode, "in_tps": in_tps, "out_tps": out_tps,
            "model_in_tps": _num(tokens.get("in_tps")), "model_out_tps": _num(tokens.get("out_tps")),
            "global_in_tps": t.global_tokens[0] if t.global_tokens else None,
            "global_out_tps": t.global_tokens[1] if t.global_tokens else None,
            "model_concurrent": t.model_concurrent, "other_concurrent": t.other_concurrent,
            "model_requests": self.counts.get(t.model, 0), "global_requests": self.total,
            "price_id": price_id if cost else None,
            **(cost or dict.fromkeys(("cost_input", "cost_cached", "cost_reasoning", "cost_output", "cost_total"))),
            "budget_id": budget and budget["id"], "budget_used_usd": used_all,
            "budget_pct": 100 * used_all / budget["usd"] if budget and budget["usd"] else None,
            "model_budget_id": mine and mine["id"],
            "model_budget_pct": 100 * self.spent[t.model][1] / mine["usd"] if mine and mine["usd"] else None,
            "watts": _num((machine.get("watts") or {}).get("system_w")),
            "dram_gbs": _num(((machine.get("dram") or {}).get("total") or {}).get("avg_gbs")),
            "tflops": _num(tokens.get("global_tflops", tokens.get("tflops"))),
            "gpu_util": _num((machine.get("gpu") or {}).get("active")) and 100 * machine["gpu"]["active"],
            "mem_used_gb": t.mem_used_gb, "error": t.error,
            "model_ram_gb": t.model_ram_gb, "model_ram_held_gb": t.model_ram_held_gb,
            "proxy_ram_gb": t.proxy_ram_gb, "proxy_ram_held_gb": t.proxy_ram_held_gb,
            "bytes_in": t.bytes_in, "bytes_out": t.bytes_out if t.bytes_in is not None or t.bytes_out else None,
            "net_in_mbs": t.net_in_mbs, "net_out_mbs": t.net_out_mbs, "task_id": t.task_id,
        }
        self.buffer.append(row)
        self.version += 1
        if self._recorded is not None:
            self._recorded.set()
        if len(self.buffer) > MAX_BUFFER:
            del self.buffer[:len(self.buffer) - MAX_BUFFER]
        if len(self.buffer) >= FLUSH_ROWS and self.pool is not None:
            asyncio.get_running_loop().create_task(self._flush_quietly())
        return row

    async def wait_for_change(self, since: int, timeout: float) -> int:
        """The version once it is past `since`, or as it stands after `timeout` seconds."""
        if self.version != since:
            return self.version
        if self._recorded is None or self._recorded.is_set():
            self._recorded = asyncio.Event()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._recorded.wait(), timeout)
        return self.version

    async def _flush_quietly(self) -> None:
        try:
            await self.flush()
        except Exception:  # noqa: BLE001
            log.exception("stats flush failed: rows kept for the next one")

    # -------------------------------------------------------------- writes

    async def flush(self) -> int:
        """Write the buffered rows and add them to the rollups, in one transaction."""
        if self.pool is None:
            return 0
        async with self.lock:
            rows, self.buffer = self.buffer, []
            if not rows:
                return 0
            try:
                async with self.pool.acquire() as c, c.transaction():
                    ids = await key_ids(c, {r["api_key"] for r in rows}, self.key_ids)
                    for r in rows:
                        r["api_key_id"] = ids[r["api_key"]]
                    cols = ", ".join(COLUMNS)
                    marks = ", ".join(f"${i}" for i in range(1, len(COLUMNS) + 1))
                    await c.executemany(f"INSERT INTO requests ({cols}) VALUES ({marks})",
                                        [tuple(r[k] for k in COLUMNS) for r in rows])
                    roll = rollup(rows)
                    sets = ", ".join(f"{k} = rollups.{k} + EXCLUDED.{k}" for k in SUMS)
                    keys = ROLLUP_KEYS
                    await c.executemany(
                        f"""INSERT INTO rollups ({', '.join(keys)})
                            VALUES ({', '.join(f'${i}' for i in range(1, len(keys) + 1))})
                            ON CONFLICT (level, bucket, model, api_key, status) DO UPDATE SET {sets},
                              max_concurrent = GREATEST(rollups.max_concurrent, EXCLUDED.max_concurrent),
                              max_ram_gb = GREATEST(rollups.max_ram_gb, EXCLUDED.max_ram_gb)""",
                        [tuple(v[k] for k in keys) for v in roll.values()])
            except BaseException:
                self.buffer[:0] = rows
                raise
            self.key_ids.update(ids)       # known to exist once the transaction is in
            if self._statuses is not None:
                self._statuses.update(r["status"] for r in rows)
            if self._endpoints is not None:
                self._endpoints.update(r["endpoint"] for r in rows)
            return len(rows)

    # --------------------------------------------------------------- reads

    async def aggregates(self, level: str, model: str = ALL, limit: int = 48,
                         since: datetime | None = None, api_key: str = ALL) -> list[dict[str, Any]]:
        if level not in LEVELS:
            raise ValueError(f"level is one of {', '.join(LEVELS)}")
        if self.pool is None:
            rows = list(rollup(self.buffer).values())
            rows = [r for r in rows if r["level"] == level and r["model"] == model and r["api_key"] == api_key
                    and r["status"] == ALL]
            rows.sort(key=lambda r: r["bucket"], reverse=True)
        else:
            await self.flush()
            rows = [dict(r) for r in await self.pool.fetch(
                """SELECT * FROM rollups WHERE level = $1 AND model = $2 AND ($3::timestamptz IS NULL OR bucket >= $3)
                   AND api_key = $5 AND status = '*' ORDER BY bucket DESC LIMIT $4""", level, model, since, limit, api_key)]
        budget = next((b for b in self.budgets.values() if not b.get("model") and model == ALL), None) or \
            next((b for b in self.budgets.values() if b.get("model") == model), None)
        return [derive(r, budget if level == "month" else None) for r in rows[:limit]]

    async def recent(self, limit: int = 50, model: str | None = None,
                     api_key: str | None = None) -> list[dict[str, Any]]:
        if self.pool is None:
            rows = [r for r in self.buffer if (model is None or r["model"] == model)
                    and (api_key is None or r["api_key"] == api_key)][-limit:][::-1]
        else:
            await self.flush()
            rows = [dict(r) for r in await self.pool.fetch(
                f"SELECT r.*, coalesce(k.name, '{DEFAULT_KEY}') AS api_key FROM requests r "
                "LEFT JOIN api_keys k ON k.id = r.api_key_id WHERE ($1::text IS NULL OR r.model = $1) "
                f"AND ($3::text IS NULL OR coalesce(k.name, '{DEFAULT_KEY}') = $3) ORDER BY r.id DESC LIMIT $2",
                model, limit, api_key)]
        return [_jsonable(r) for r in rows]

    async def logs(self, level: str = "day", count: int = 24, offset: int = 0,
                   models: list[str] | None = None, api_keys: list[str] | None = None,
                   page: int = 1, size: int = 50, sort: list[tuple[str, str]] | None = None,
                   statuses: list[str | int] | None = None, start: datetime | None = None,
                   end: datetime | None = None, endpoints: list[str] | None = None) -> dict[str, Any]:
        """The logged requests inside the window `series` draws for the same level, count and offset
        (or from `start` to `end`, when given: one bar of a chart), for the chosen models, API keys,
        HTTP statuses and endpoints (none: all), a page of `size` rows. `sort` is a list of (column, "asc" |
        "desc"), the first deciding first; newest first after them. Every column of `requests` is
        given, an id pointing at another table as what it points at (LOG_DISPLAY: the key's name as
        `api_key`, the price as `price`, the budgets' names); an unknown sort column is refused."""
        if start is None:
            window, end = window_of(level, max(1, min(count, 400)), offset)
            start = window[0]
        elif end is not None and end <= start:
            raise ValueError("end comes before start")
        size, page = max(1, min(size, 500)), max(1, page)
        models = [m for m in (models or []) if m and m != ALL]
        keys = [k for k in (api_keys or []) if k and k != ALL]
        codes = [int(x) for x in status_list(statuses)]
        paths = [e for e in (endpoints or []) if e and e != ALL]
        sort = [(c, "desc" if d == "desc" else "asc") for c, d in (sort or [])]
        if self.pool is None:
            rows = [r for r in self.buffer if r["at"] >= start and (end is None or r["at"] < end)
                    and (not models or r["model"] in models) and (not keys or r["api_key"] in keys)
                    and (not codes or r["status"] in codes) and (not paths or r["endpoint"] in paths)]
            columns = log_columns(["id", *COLUMNS])
            prices = {pid: p for pid, p in self.prices.values() if pid is not None}
            names = {b["id"]: name for name, b in self.budgets.items() if b.get("id") is not None}
            rows = [{**r, "price": price_text(prices.get(r.get("price_id"))), "budget": names.get(r.get("budget_id")),
                     "model_budget": names.get(r.get("model_budget_id"))} for r in rows]
            for c, _ in sort:
                if c not in columns:
                    raise ValueError(f"no column {c}")
            rows.sort(key=lambda r: (r["at"], r.get("id") or 0), reverse=True)
            for c, d in reversed(sort):        # stable: the last key first, the first decides
                present = [r for r in rows if r.get(c) is not None]
                present.sort(key=lambda r: r[c], reverse=d == "desc")
                rows = present + [r for r in rows if r.get(c) is None]
            total, rows = len(rows), rows[(page - 1) * size:page * size]
        else:
            await self.flush()
            columns = await self.log_columns()
            order = []
            for c, d in sort:
                if c not in columns:
                    raise ValueError(f"no column {c}")
                expr = SORT_AS.get(c, f'r."{c}"')
                order.append(f"{expr} {d.upper()} NULLS LAST")
            where = (f"r.at >= $1 AND ($2::timestamptz IS NULL OR r.at < $2) "
                     f"AND (cardinality($3::text[]) = 0 OR r.model = ANY($3)) "
                     f"AND (cardinality($4::text[]) = 0 OR coalesce(k.name, '{DEFAULT_KEY}') = ANY($4)) "
                     f"AND (cardinality($7::int[]) = 0 OR r.status = ANY($7)) "
                     f"AND (cardinality($8::text[]) = 0 OR r.endpoint = ANY($8))")
            frm = ("FROM requests r LEFT JOIN api_keys k ON k.id = r.api_key_id LEFT JOIN prices p ON p.id = r.price_id "
                   "LEFT JOIN budgets b ON b.id = r.budget_id LEFT JOIN budgets mb ON mb.id = r.model_budget_id")
            # $5 and $6 (the page) are in the rows' query only: the count takes only what it uses.
            total = await self.pool.fetchval(f"SELECT count(*) {frm} WHERE {where.replace('$7', '$5').replace('$8', '$6')}",
                                             start, end, models, keys, codes, paths)
            rows = [dict(r) for r in await self.pool.fetch(
                f"SELECT r.*, coalesce(k.name, '{DEFAULT_KEY}') AS api_key, b.name AS budget, mb.name AS model_budget, "
                f"p.source AS price_source, p.input AS price_input, p.cache_read AS price_cache_read, "
                f"p.output AS price_output {frm} WHERE {where} "
                f"ORDER BY {', '.join([*order, 'r.at DESC', 'r.id DESC'])} LIMIT $5 OFFSET $6",
                start, end, models, keys, size, (page - 1) * size, codes, paths)]
            for r in rows:
                parts = {k: r.pop(f"price_{k}") for k in ("source", "input", "cache_read", "output")}
                r["price"] = price_text(parts if parts["source"] else None)
        return {"level": level, "count": count, "offset": offset, "start": start.isoformat(),
                "end": end.isoformat() if end else None, "page": page, "size": size, "total": total,
                "pages": max(1, -(-total // size)), "sort": [list(x) for x in sort], "columns": columns,
                "statuses": codes, "endpoints": paths,
                "rows": [_jsonable(r) for r in rows]}

    async def log_columns(self) -> list[str]:
        """The columns a log row has: every one of `requests`, in table order, an id pointing at
        another table as what it points at."""
        if not getattr(self, "_log_columns", None):
            self._log_columns = log_columns([r["column_name"] for r in await self.pool.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'requests' "
                "AND table_schema = current_schema() ORDER BY ordinal_position")])
        return self._log_columns

    async def series(self, level: str, models: list[str] | None = None, count: int = 24,
                     offset: int = 0, api_key: str | list[str] = ALL,
                     statuses: list[str | int] | None = None) -> dict[str, Any]:
        """`count` buckets of `level`, ending `offset` windows before the current one, each the sum
        of the chosen models' rollups (all models: the '*' rollup) for the chosen API keys (one, a
        list, or all: '*') and HTTP statuses (none: all), empty buckets as zeros."""
        count = max(1, min(count, 400))
        window, _ = window_of(level, count, offset)
        names = [m for m in (models or []) if m and m != ALL] or [ALL]
        keys = [k for k in ([api_key] if isinstance(api_key, str) else api_key or []) if k and k != ALL] or [ALL]
        sts = status_list(statuses) or [ALL]
        if self.pool is None:
            found = [v for (lvl, _, m, k, st), v in rollup(self.buffer).items()
                     if lvl == level and m in names and k in keys and st in sts]
            earliest = min((v["bucket"] for v in found), default=None)
        else:
            await self.flush()
            found = [dict(r) for r in await self.pool.fetch(
                "SELECT * FROM rollups WHERE level = $1 AND model = ANY($2::text[]) AND bucket >= $3 AND bucket <= $4 "
                "AND api_key = ANY($5::text[]) AND status = ANY($6::text[])", level, names, window[0], window[-1], keys, sts)]
            earliest = await self.pool.fetchval(
                "SELECT min(bucket) FROM rollups WHERE level = $1 AND model = ANY($2::text[]) AND api_key = ANY($3::text[]) "
                "AND status = ANY($4::text[])", level, names, keys, sts)
        by_bucket: dict[float, list[dict[str, Any]]] = {}
        for r in found:
            by_bucket.setdefault(r["bucket"].timestamp(), []).append(r)
        split = await self._split(level, window, names, keys, sts)
        if len(names) == 1 and keys == [ALL] and sts == [ALL]:   # budgets are for every request together
            budget = next((b for b in self.budgets.values()
                           if (b.get("model") or ALL) == names[0]), None)
        else:
            budget = None
        rows = []
        for start in window:
            parts = by_bucket.get(start.timestamp(), [])
            total = {"level": level, "bucket": start, "model": ",".join(names), **dict.fromkeys(SUMS, 0),
                     "max_concurrent": 0, "max_ram_gb": 0.0}
            for part in parts:
                for k in SUMS:
                    total[k] += part.get(k) or 0
                # Several models or keys side by side: their peaks add up (at most).
                total["max_concurrent"] += part.get("max_concurrent") or 0
            # RAM is a model's, whichever client asked: one figure per model (its keys' requests
            # averaged together, its peak the highest), added up over the models.
            per_model: dict[str, list[dict[str, Any]]] = {}
            for part in parts:
                per_model.setdefault(part["model"], []).append(part)
            total["max_ram_gb"] = sum(max(p.get("max_ram_gb") or 0 for p in ps) for ps in per_model.values())
            if len(parts) > 1:
                total["ram_gb_sum"] = sum(
                    sum(p.get("ram_gb_sum") or 0 for p in ps) / n
                    for ps in per_model.values() if (n := sum(p.get("ram_n") or 0 for p in ps)))
                total["ram_n"] = 1 if total["ram_gb_sum"] else 0
            row = derive(total, budget if level == "month" else None)
            row["by_model"], row["by_key"] = split.get(start.timestamp(), ({}, {}))
            rows.append(row)
        return {"level": level, "models": names, "api_key": ",".join(keys), "api_keys": keys,
                "statuses": [] if sts == [ALL] else sts, "count": count, "offset": offset,
                "earliest": earliest.astimezone().isoformat() if earliest else None,
                "older": bool(earliest and earliest < window[0]), "rows": rows}

    async def _split(self, level: str, window: list[datetime], names: list[str], keys: list[str],
                     sts: list[str]) -> dict[float, tuple[dict[str, int], dict[str, int]]]:
        """Requests per bucket by model (of the chosen keys) and by API key (of the chosen models),
        both within the chosen statuses: {bucket ts: ({model: n}, {key: n})}, for the Metrics page's
        Models and API keys charts. No model chosen means every model apart; no key, every key."""
        every_model, every_key = names == [ALL], keys == [ALL]
        if self.pool is None:
            cand = [v for (lvl, _, m, k, st), v in rollup(self.buffer).items()
                    if lvl == level and window[0] <= v["bucket"] <= window[-1] and st in sts]
        else:
            cand = [dict(r) for r in await self.pool.fetch(
                "SELECT bucket, model, api_key, requests FROM rollups WHERE level = $1 AND bucket >= $2 "
                "AND bucket <= $3 AND status = ANY($4::text[]) AND ("
                "(model <> '*' AND ($5 OR model = ANY($6::text[])) AND api_key = ANY($7::text[])) OR "
                "(api_key <> '*' AND model = ANY($6::text[]) AND ($8 OR api_key = ANY($7::text[]))))",
                level, window[0], window[-1], sts, every_model, names, keys, every_key)]
        out: dict[float, tuple[dict[str, int], dict[str, int]]] = {}
        for r in cand:
            m, k, n = r["model"], r["api_key"], r["requests"] or 0
            by_model, by_key = out.setdefault(r["bucket"].timestamp(), ({}, {}))
            if m != ALL and (every_model or m in names) and k in keys:
                by_model[m] = by_model.get(m, 0) + n
            if k != ALL and m in names and (every_key or k in keys):
                by_key[k] = by_key.get(k, 0) + n
        return out

    async def models_seen(self) -> list[str]:
        if self.pool is None:
            return sorted({r["model"] for r in self.buffer})
        return [r["model"] for r in await self.pool.fetch(
            "SELECT DISTINCT model FROM rollups WHERE level = 'year' AND model <> '*' AND api_key = '*' AND status = '*' ORDER BY model")]

    async def keys_seen(self) -> list[str]:
        """Every API key a request has come with, most used first."""
        if self.pool is None:
            return sorted({r["api_key"] for r in self.buffer})
        await self.flush()
        return [r["api_key"] for r in await self.pool.fetch(
            "SELECT api_key FROM rollups WHERE level = 'year' AND model = '*' AND api_key <> '*' AND status = '*' "
            "GROUP BY api_key ORDER BY sum(requests) DESC, api_key")]

    async def statuses_seen(self) -> list[int]:
        """Every HTTP status a request has ended with, lowest first: read from the requests once, then
        kept up as rows come in (Stats.finish)."""
        if self._statuses is None:
            self._statuses = set()
            if self.pool is not None:
                self._statuses.update(r["status"] for r in await self.pool.fetch(
                    "SELECT DISTINCT status FROM rollups WHERE level = 'year' AND model = '*' AND api_key = '*' "
                    "AND status <> '*'"))
                if not self._statuses:            # rollups from before statuses: the requests
                    self._statuses.update(r["status"] for r in await self.pool.fetch("SELECT DISTINCT status FROM requests"))
        return sorted({int(x) for x in self._statuses} | {r["status"] for r in self.buffer})

    async def endpoints_seen(self) -> list[str]:
        """Every endpoint a request has been sent to, in order: read from the requests once, then
        kept up as rows are written."""
        if self._endpoints is None:
            self._endpoints = set()
            if self.pool is not None:
                self._endpoints.update(r["endpoint"] for r in await self.pool.fetch("SELECT DISTINCT endpoint FROM requests"))
        return sorted(self._endpoints | {r["endpoint"] for r in self.buffer})

    async def keys_since(self, seconds: float) -> dict[str, dict[str, int]]:
        """The API keys that sent requests in the last `seconds`, each with its requests per model:
        written or still buffered."""
        out: dict[str, dict[str, int]] = {}
        since = datetime.now().astimezone() - timedelta(seconds=seconds)
        rows = []
        if self.pool is not None:
            rows = [dict(r) for r in await self.pool.fetch(
                f"SELECT coalesce(k.name, '{DEFAULT_KEY}') AS api_key, r.model, count(*) AS n FROM requests r "
                "LEFT JOIN api_keys k ON k.id = r.api_key_id WHERE r.at >= $1 GROUP BY 1, 2", since)]
        rows += [{"api_key": r["api_key"], "model": r["model"], "n": 1} for r in self.buffer if r["at"] >= since]
        for r in rows:
            m = out.setdefault(r["api_key"], {})
            m[r["model"]] = m.get(r["model"], 0) + r["n"]
        return out

    async def task_usage(self, task_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Each task's requests summed per model: what a client that sends `X-Task-Id` reads back.
        Rows still waiting to be written count too. A task with no requests is left out.
        Each row also carries `context_tokens`: the prompt size of the task's latest chat
        request, counted by the server itself -- how full its context window is now."""
        sums = TASK_SUMS
        out: dict[tuple[str, str], dict[str, Any]] = {}

        def add(r: dict[str, Any]) -> None:
            v = out.setdefault((r["task_id"], r["model"]), {
                "model": r["model"], "requests": 0, "errors": 0, **dict.fromkeys(sums, 0),
                "first_at": None, "last_at": None, "context_tokens": None})
            v["requests"] += r.get("requests", 1)
            v["errors"] += r.get("errors", 0 if 200 <= r.get("status", 200) < 400 else 1)
            for k in sums:
                v[k] += r.get(k) or 0
            for k, pick in (("first_at", min), ("last_at", max)):
                at = r.get(k) or r.get("at")
                v[k] = at if v[k] is None else pick(v[k], at)

        ids = [t for t in dict.fromkeys(task_ids) if t]
        if not ids:
            return {}
        if self.pool is not None:
            cols = ", ".join(f"sum(coalesce({k}, 0)) AS {k}" for k in sums)
            for r in await self.pool.fetch(
                    f"SELECT task_id, model, count(*) AS requests, "
                    f"count(*) FILTER (WHERE status < 200 OR status >= 400) AS errors, {cols}, "
                    f"min(at) AS first_at, max(at) AS last_at FROM requests "
                    f"WHERE task_id = ANY($1::text[]) GROUP BY task_id, model", ids):
                add(dict(r))
            # The latest chat request's prompt per task and model: the window's size now.
            for r in await self.pool.fetch(
                    "SELECT DISTINCT ON (task_id, model) task_id, model, tokens_in FROM requests "
                    "WHERE task_id = ANY($1::text[]) AND tokens_in IS NOT NULL "
                    "AND endpoint NOT LIKE '%embeddings%' "
                    "ORDER BY task_id, model, at DESC, id DESC", ids):
                v = out.get((r["task_id"], r["model"]))
                if v is not None:
                    v["context_tokens"] = int(r["tokens_in"])
        # Rows not written yet, oldest first: the last of them is the newest, and
        # its prompt is the window's size now.
        for r in self.buffer:
            if r.get("task_id") in ids:
                add(r)
                tokens = r.get("tokens_in")
                if tokens is not None and not str(r.get("endpoint") or "").endswith("embeddings"):
                    v = out.get((r["task_id"], r["model"]))
                    if v is not None:
                        v["context_tokens"] = int(tokens)
        tasks: dict[str, list[dict[str, Any]]] = {}
        for (task, _), v in sorted(out.items()):
            v["first_at"], v["last_at"] = (v[k].astimezone().isoformat() for k in ("first_at", "last_at"))
            tasks.setdefault(task, []).append({k: float(x) if isinstance(x, Decimal) else x for k, x in v.items()})
        return tasks

    def budget_status(self) -> list[dict[str, Any]]:
        month = buckets(time.time())["month"]
        out = []
        for name, b in self.budgets.items():
            since, usd = self.spent.get(b.get("model") or ALL, (month, 0.0))
            used = usd if since == month else 0.0
            out.append({"name": name, "model": b.get("model"), "period": "month", "usd": b["usd"],
                        "month": month.isoformat(), "used_usd": round(used, 6),
                        "used_pct": round(100 * used / b["usd"], 4) if b["usd"] else None})
        return out

    async def totals(self) -> dict[str, dict[str, Any]]:
        """Each model's all-time sums (its year rollups together), derived like any rollup."""
        if self.pool is None:
            rows = [v for (lvl, _, m, k, st), v in rollup(self.buffer).items()
                    if lvl == "year" and m != ALL and k == ALL and st == ALL]
        else:
            rows = [dict(r) for r in await self.pool.fetch(
                f"SELECT model, {', '.join(f'sum({k})::double precision AS {k}' for k in SUMS)}, "
                "max(max_concurrent) AS max_concurrent, max(max_ram_gb) AS max_ram_gb "
                "FROM rollups WHERE level = 'year' AND model <> '*' AND api_key = '*' AND status = '*' GROUP BY model")]
        out = {}
        for r in rows:
            d = derive({**r, "level": "all", "bucket": None}, None)
            out[r["model"]] = {k: d.get(k) for k in (
                "requests", "errors", "loads", "tokens_in", "tokens_out", "cost_total", "in_tps", "out_tps",
                "avg_total_ms", "avg_watts", "max_ram_gb", "max_concurrent", "bytes_in", "bytes_out",
                "avg_gpu_util", "avg_dram_gbs", "avg_tflops", "avg_ram_gb")}
        return out

    async def benchmarks(self) -> dict[str, dict[str, Any]]:
        """Each model's latest benchmark run: when, how long its model took to load, each chat
        concurrency level and each embedding batch size; and how many runs it has had."""
        if self.pool is None:
            return {}
        rows = await self.pool.fetch(
            """WITH latest AS (SELECT DISTINCT ON (model) model, run FROM benchmarks ORDER BY model, at DESC)
               SELECT b.model, b.run, b.at, b.kind, b.data,
                      (SELECT count(DISTINCT run) FROM benchmarks c WHERE c.model = b.model) AS runs
               FROM benchmarks b JOIN latest l ON l.model = b.model AND l.run = b.run ORDER BY b.model, b.at""")
        return bench_runs([dict(r) for r in rows])

    def price_status(self) -> dict[str, Any]:
        return {m: {"id": pid, **p} for m, (pid, p) in self.prices.items()}


# ---------------------------------------------------------------- benchmarks


def bench_kind(row: dict[str, Any]) -> str | None:
    """What a benchmark line is (scripts/bench_router.py): the model's load and first reply, a chat
    concurrency level, an embedding batch, or an error. None: not a result (the end marker)."""
    if "job" in row:
        return "job"
    if "prefill" in row:
        return "prefill"
    if "concurrency" in row:
        return "chat"
    if "inputs" in row:
        return "embed"
    if row.get("step"):
        return "load"
    if row.get("error"):
        return "error"
    return None


async def save_benchmark(c: Any, run: str, rows: list[dict[str, Any]], at: float | None = None) -> int:
    """A benchmark run's lines into `benchmarks`, replacing any earlier copy of the same run, so
    importing a file twice is harmless. A line's own `at` (epoch seconds) wins over `at`."""
    keep = [(r, k) for r in rows if r.get("model") and (k := bench_kind(r))]
    async with c.transaction():
        await c.execute("DELETE FROM benchmarks WHERE run = $1", run)
        await c.executemany(
            "INSERT INTO benchmarks (run, at, model, kind, data) VALUES ($1, $2, $3, $4, $5::jsonb)",
            [(run, datetime.fromtimestamp(r.get("at") or at or time.time()).astimezone(), r["model"], k,
              json.dumps({x: v for x, v in r.items() if x not in ("model", "at")})) for r, k in keep])
    return len(keep)


def bench_runs(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Benchmark rows of one run per model, as each model's card shows them."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        data = r["data"] if isinstance(r["data"], dict) else json.loads(r["data"])
        b = out.setdefault(r["model"], {"run": r["run"], "at": r["at"], "runs": r.get("runs", 1),
                                        "load_s": None, "load": None, "prefill": [], "chat": [], "embed": [], "jobs": [],
                                        "errors": []})
        b["at"] = min(b["at"], r["at"])
        if r["kind"] == "load":
            b["load_s"] = data.get("seconds")
            b["load"] = data
        elif r["kind"] in ("chat", "embed", "prefill"):
            b[r["kind"]].append(data)
        elif r["kind"] == "job":
            b["jobs"].append(data)
        else:
            b["errors"].append(data.get("error"))
    for b in out.values():
        b["at"] = b["at"].astimezone().isoformat() if isinstance(b["at"], datetime) else b["at"]
        b["chat"].sort(key=lambda d: d.get("concurrency", 0))
        b["prefill"].sort(key=lambda d: (d.get("prefill", 0), d.get("concurrency", 0)))
        b["jobs"].sort(key=job_order)
        b["embed"].sort(key=lambda d: (d.get("inputs", 0), d.get("rep", 0)))
    return out


#: The jobs phase's buckets, smallest first (scripts/bench_datasets.py).
JOB_BUCKETS = ("small", "medium", "large")


def job_order(d: dict[str, Any]) -> tuple:
    """Jobs by size, then how many ran at once: a bucket of the dataset jobs by its place, an
    older single job (its `prompt_target`) by its prompt."""
    job = d.get("job")
    size = JOB_BUCKETS.index(job) if job in JOB_BUCKETS else d.get("prompt_target", 0)
    return (size, d.get("concurrency", 1))


#: Fewest output tokens for a request's decode speed to mean anything (see Stats.record).
MIN_DECODE_TOKENS = 2


def rollup(rows: list[dict[str, Any]]) -> dict[tuple, dict[str, Any]]:
    """The rows summed into each level's bucket, per model and for all, for all API keys and for
    the request's own, for every status and for the request's own: keyed (level, bucket, model,
    api_key, status), the status as text."""
    out: dict[tuple, dict[str, Any]] = {}
    for r in rows:
        ok = 200 <= r["status"] < 400
        add = {
            "requests": 1, "errors": 0 if ok else 1, "loads": 1 if r["loaded_fresh"] else 0,
            "tokens_in": r["tokens_in"] or 0, "tokens_cached": r["tokens_cached"] or 0,
            "tokens_out": r["tokens_out"] or 0, "tokens_reasoning": r["tokens_reasoning"] or 0,
            "prefill_tokens": (r["prefill_tokens"] or 0) if r["prefill_ms"] else 0,
            "decode_tokens": (r["tokens_out"] or 0) if r["decode_ms"] and (r["tokens_out"] or 0) >= MIN_DECODE_TOKENS else 0,
            **{k: r[k] or 0.0 for k in ("cost_input", "cost_cached", "cost_reasoning", "cost_output", "cost_total",
                                         "total_ms", "network_ms", "wait_ms", "load_ms", "prefill_ms", "decode_ms")},
            "watts_sum": r["watts"] or 0.0, "watts_n": 1 if r["watts"] is not None else 0,
            **{f"{k}_sum": r[c] or 0.0 for k, c in (("dram", "dram_gbs"), ("gpu", "gpu_util"), ("tflops", "tflops"))},
            **{f"{k}_n": 1 if r[c] is not None else 0
               for k, c in (("dram", "dram_gbs"), ("gpu", "gpu_util"), ("tflops", "tflops"))},
            "bytes_in": r.get("bytes_in") or 0, "bytes_out": r.get("bytes_out") or 0,
            "net_in_sum": r.get("net_in_mbs") or 0.0, "net_out_sum": r.get("net_out_mbs") or 0.0,
            "net_n": 1 if r.get("net_in_mbs") is not None else 0,
        }
        conc = (r["model_concurrent"] or 0, (r["model_concurrent"] or 0) + (r["other_concurrent"] or 0))
        ram = (r.get("model_ram_gb"), r.get("proxy_ram_gb"))   # a model's own; for all, the proxy's
        own, status = r.get("api_key") or DEFAULT_KEY, str(r["status"])
        for level, bucket in buckets(r["at"].timestamp()).items():
            for (model, c, gb), key, st in product(((r["model"], conc[0], ram[0]), (ALL, conc[1], ram[1])),
                                                   (ALL, own), (ALL, status)):
                v = out.setdefault((level, bucket, model, key, st), {
                    "level": level, "bucket": bucket, "model": model, "api_key": key, "status": st,
                    **dict.fromkeys(SUMS, 0), "max_concurrent": 0, "max_ram_gb": 0.0})
                for k, x in add.items():
                    v[k] += x
                if gb is not None:
                    v["ram_gb_sum"] += gb
                    v["ram_n"] += 1
                    v["max_ram_gb"] = max(v["max_ram_gb"], gb)
                v["max_concurrent"] = max(v["max_concurrent"], c)
    return out


#: Every logged request with its key's name (`api_key`), as rollup() takes them.
REQUESTS_WITH_KEYS = (f"SELECT r.*, coalesce(k.name, '{DEFAULT_KEY}') AS api_key FROM requests r "
                      "LEFT JOIN api_keys k ON k.id = r.api_key_id ORDER BY r.id")


async def key_ids(c: Any, names: set[str], known: dict[str, int]) -> dict[str, int]:
    """The `api_keys` id of each name, adding the names not there yet."""
    out = {n: known[n] for n in names if n in known}
    missing = sorted(names - out.keys())
    if missing:
        await c.execute("INSERT INTO api_keys (name) SELECT unnest($1::text[]) ON CONFLICT (name) DO NOTHING", missing)
        out.update({r["name"]: r["id"] for r in await c.fetch(
            "SELECT id, name FROM api_keys WHERE name = ANY($1::text[])", missing)})
    return out


ROLLUP_KEYS = ("level", "bucket", "model", "api_key", "status", *SUMS, "max_concurrent", "max_ram_gb")


async def rebuild_level(c: Any, level: str, write: bool = True) -> tuple[int, int]:
    """One level's rollups worked out again from every logged request, replacing what is there:
    for a level added after requests were logged. The requests table is share-locked meanwhile,
    so a flush (which inserts requests and adds to rollups in one transaction) waits for it.
    Gives (requests read, buckets written); with `write` false, only counts them."""
    if level not in LEVELS:
        raise ValueError(f"level is one of {', '.join(LEVELS)}")
    async with c.transaction():
        await c.execute("LOCK TABLE requests IN SHARE MODE")
        rows = [dict(r) for r in await c.fetch(REQUESTS_WITH_KEYS)]
        roll = [v for (lvl, *_), v in rollup(rows).items() if lvl == level]
        if write:
            await c.execute("DELETE FROM rollups WHERE level = $1", level)
            await c.executemany(
                f"INSERT INTO rollups ({', '.join(ROLLUP_KEYS)}) "
                f"VALUES ({', '.join(f'${i}' for i in range(1, len(ROLLUP_KEYS) + 1))})",
                [tuple(v[k] for k in ROLLUP_KEYS) for v in roll])
    return len(rows), len(roll)


def derive(r: dict[str, Any], budget: dict[str, Any] | None) -> dict[str, Any]:
    """A rollup with its averages and speeds worked out."""
    n = r["requests"] or 1
    out = _jsonable(r)
    for k in ("total_ms", "network_ms", "wait_ms", "load_ms", "prefill_ms", "decode_ms"):
        out[f"avg_{k}"] = round(r[k] / n, 1)
    out["in_tps"] = round(r["prefill_tokens"] / (r["prefill_ms"] / 1000), 1) if r["prefill_ms"] else None
    out["out_tps"] = round(r["decode_tokens"] / (r["decode_ms"] / 1000), 1) if r["decode_ms"] else None
    out["avg_watts"] = round(r["watts_sum"] / r["watts_n"], 1) if r["watts_n"] else None
    out["avg_ram_gb"] = round(r["ram_gb_sum"] / r["ram_n"], 2) if r.get("ram_n") else None
    for k, name in (("dram", "avg_dram_gbs"), ("gpu", "avg_gpu_util"), ("tflops", "avg_tflops")):
        out[name] = round(r[f"{k}_sum"] / r[f"{k}_n"], 2) if r.get(f"{k}_n") else None
    if r.get("net_n"):
        out["avg_net_in_mbs"] = round(r["net_in_sum"] / r["net_n"], 3)
        out["avg_net_out_mbs"] = round(r["net_out_sum"] / r["net_n"], 3)
    else:
        out["avg_net_in_mbs"] = out["avg_net_out_mbs"] = None
    out["cache_share"] = round(r["tokens_cached"] / r["tokens_in"], 4) if r["tokens_in"] else None
    if budget:
        out["budget_usd"] = budget["usd"]
        out["budget_pct"] = round(100 * r["cost_total"] / budget["usd"], 4) if budget["usd"] else None
    return out


def _jsonable(r: dict[str, Any]) -> dict[str, Any]:
    return {k: (v.astimezone().isoformat() if isinstance(v, datetime) else v) for k, v in r.items()}


def config_dsn(stats: dict[str, Any]) -> str | None:
    return os.environ.get("DEX_ROUTER_STATS_DSN") or stats.get("dsn")

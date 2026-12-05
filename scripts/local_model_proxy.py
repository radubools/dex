"""A local model server that frees its memory when idle and comes back on request.

dex runs local models (`oc:local/<id>`, ~/.dex/local-models.json) on vllm-metal.
vLLM never unloads by itself, so this proxy sits on the address dex knows
(127.0.0.1:8100) and owns the server, which listens on an internal port:

- a request wakes or starts the server first, then is forwarded (streaming);
- after SLEEP_AFTER idle seconds the server sleeps (vLLM sleep mode, level 1:
  the KV cache is freed, the weights stay; it wakes in under a second);
- after STOP_AFTER idle seconds the server is stopped (everything freed; the
  next request waits for it to load again, about two minutes for a 27B);
- `GET /v1/models` is answered here, without waking anything, because dex asks
  every 15 seconds whether the model is there; `GET /proxy/status` says what
  the server is doing;
- `GET /proxy/power` (also in `/proxy/status` as `machine`) is a snapshot, taken every
  POWER_EVERY seconds (`--power-every`, default 5; 0 reads on request instead), of:
  - power: what comes in from the power adapter, the estimate at the wall, and the battery's
    flow (positive while it charges, negative while it helps power the Mac), from the battery
    controller (`ioreg`, no root). macOS refreshes these about once a minute, so `fresh_s` says
    how long ago the reading last changed;
  - dram: average and p95 DRAM bandwidth, read, write and total, and gpu: its busy share,
    clock and the FP16 ceiling at that clock (scripts/mac_metrics.py, IOReport, no root);
  - tokens: the server's prompt and output tokens per second, from llama-server's `/metrics`
    counters (start it with `--metrics`) plus the running replies' tokens in `/slots`, or from
    Splash's `/metrics` counters, and the FP16 work they take in TFLOPS when the
    model's entry in ~/.dex/local-models.json gives `active_params_b`. llama.cpp dequantizes
    quantized weights to FP16 in its kernels, so its work is FLOPs, not integer TOPS.
  While requests are in flight each snapshot is logged as a `machine:` line.
- `--max-images N` leaves the oldest images out of a chat request that carries more than N
  (Splash refuses more than 64), half of N at a time so the prompt's start stays cached;
- `--replicas N` runs N copies of the server (backend port, +1, ...) and sends each request to the
  least busy, for a server that serves one request at a time; `--per-replica M` sends at most M
  to one copy at once, and the rest wait in the proxy; `--scale-at M` fills each copy up to M
  requests before the next one starts (a server that batches, such as Splash: one copy serves
  up to 8 as well as two would, and a second copy only helps past that);
- `--split-inputs N` sends an embeddings request with more than N inputs as parts of N, each
  its own request, and merges the replies in order: with `--replicas` and `--scale-at` a large
  batch fills one copy and then starts the next. For bge-m3 on llama-server (64 slots a copy),
  one copy did 48K tokens/s under load, two 60-65K, four ~70K, eight no more (2026-12-05);
- every chat completion it forwards carries the latest snapshot as an extra `dex_machine`
  field: in a stream, on the first `data:` chunk, on any chunk once a newer snapshot exists,
  and on the closing one (a finish reason or usage); in a JSON reply, at its top level.
  OpenAI-compatible clients ignore fields they do not know; dex's bridge reads it (dex_machine
  in antigravity.py) and shows it in the task's activity.

    python local_model_proxy.py --serve ~/.dex/vllm-qwen27b.sh --model qwen3.8-27b

The serve script starts the server on $PORT (the backend port) and answers
`GET /health` with 200 once ready (`--ready-path` names another: Splash's /health
answers at once, its /ready only once the model is loaded). For vLLM, start it with `--enable-sleep-mode`
(this sets VLLM_SERVER_DEV_MODE=1, which the sleep endpoints need). A server
with no sleep mode (llama.cpp's llama-server) runs with `--sleep-after 0`: it
is only stopped when idle.

Two servers are set up for dex's Local Qwen3.8 27B, one in use at a time on
port 8100: llama.cpp (pm2 `llama-local`, ~/.dex/llamacpp-qwen27b.sh, in use)
and vllm-metal (pm2 `vllm-local`, ~/.dex/vllm-qwen27b.sh, kept but stopped:
it wedged under dex's agent prompts, vllm-metal issue #479).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import time

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

log = logging.getLogger("local-model-proxy")

#: Not forwarded either way: they describe one hop, not the message.
HOP = {"host", "content-length", "transfer-encoding", "connection", "keep-alive"}

_FIELD = re.compile(r'"(SystemPowerIn|AdapterEfficiencyLoss|BatteryPower|SystemVoltageIn|SystemCurrentIn)"=(\d+)')
_RATING = re.compile(r'"AdapterVoltage"=\d+[^{}]*?"Watts"=(\d+)')


def parse_power(ioreg: str) -> dict | None:
    """The power fields of `ioreg -rw0 -c AppleSmartBattery`, in watts, or None off a battery Mac.

    `adapter_w` is what comes in from the power adapter (SystemPowerIn); `wall_w` adds the
    adapter's own loss; `battery_w` is the battery's flow, positive while it charges (from the
    adapter's watts) and negative while it helps power the Mac (ioreg prints the signed value as
    unsigned 64-bit). Seen on an M4 Max: +9.2 W with pmset saying "charging", -1 to -6 W while
    the battery slowly ran down from 80% to 75% under load."""
    fields = {k: int(v) for k, v in _FIELD.findall(ioreg)}
    if "SystemPowerIn" not in fields:
        return None
    if not fields["SystemPowerIn"] and not fields.get("BatteryPower") and not _RATING.search(ioreg):
        # A desktop (a Mac Studio) lists the controller with nothing in it: no adapter, no battery.
        # Its power comes from the SMC instead (Machine's `watts`).
        return None
    battery = fields.get("BatteryPower", 0)
    if battery >= 1 << 63:
        battery -= 1 << 64
    rating = _RATING.search(ioreg)
    return {
        "adapter_w": round(fields["SystemPowerIn"] / 1000, 1),
        "wall_w": round((fields["SystemPowerIn"] + fields.get("AdapterEfficiencyLoss", 0)) / 1000, 1),
        "battery_w": round(battery / 1000, 1),
        "volts": round(fields.get("SystemVoltageIn", 0) / 1000, 2),
        "amps": round(fields.get("SystemCurrentIn", 0) / 1000, 2),
        "adapter_rating_w": int(rating.group(1)) if rating else None,
    }


def battery_text(watts: float) -> str:
    """'battery charging 9.2 W', 'battery discharging 1.2 W' or 'battery idle'."""
    if watts > 0:
        return f"battery charging {watts:.1f} W"
    if watts < 0:
        return f"battery discharging {-watts:.1f} W"
    return "battery idle"


class Power:
    """The Mac's power draw, read when asked, with how long ago the reading last changed."""

    def __init__(self) -> None:
        self.last: dict | None = None
        self.changed = 0.0

    async def read(self) -> dict | None:
        try:
            proc = await asyncio.create_subprocess_exec(
                "ioreg", "-rw0", "-c", "AppleSmartBattery",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), 5)
        except (OSError, TimeoutError):
            return None
        now = parse_power(out.decode("utf8", "replace"))
        if now is None:
            return None
        if now != self.last:
            self.last, self.changed = now, time.time()
        return {**now, "fresh_s": round(time.time() - self.changed)}


_COUNTER = re.compile(r"^llamacpp:(prompt_tokens_total|tokens_predicted_total|prompt_seconds_total|"
                      r"tokens_predicted_seconds_total)\s+([\d.eE+]+)\s*$", re.M)
#: Splash's counters for the same two things, by the names llama-server's take here. Both move
#: while a request runs (input per prefill batch, output per decode cycle), so Splash needs no
#: /slots added.
_SPLASH_COUNTER = re.compile(r"^splash_(prefill_input_tokens_total|decode_output_tokens_total|"
                             r"prefill_wall_milliseconds_total|decode_wall_milliseconds_total)\s+([\d.eE+]+)\s*$",
                             re.M)
_SPLASH_NAMES = {"prefill_input_tokens_total": "prompt_tokens_total",
                 "decode_output_tokens_total": "tokens_predicted_total",
                 "prefill_wall_milliseconds_total": "prompt_seconds_total",
                 "decode_wall_milliseconds_total": "tokens_predicted_seconds_total"}
#: The token counters the throughput is over (the others are the time each phase took).
_TOKENS = ("prompt_tokens_total", "tokens_predicted_total")


def parse_counters(metrics: str) -> dict[str, float]:
    """The server's Prometheus token counters: llama-server's (`--metrics`: prompt tokens read,
    counted as they are read, and tokens written, counted when the request finishes), else
    Splash's, or MTPLX's JSON, under llama-server's names; and the seconds each phase took (`prompt_seconds_total`,
    `tokens_predicted_seconds_total`), from which the speeds come."""
    found = {k: float(v) for k, v in _COUNTER.findall(metrics)}
    if found:
        return found
    if metrics.lstrip().startswith("{"):
        return mtplx_counters(metrics)
    # Splash times its phases in milliseconds; the seconds keep llama-server's names.
    return {_SPLASH_NAMES[k]: float(v) / (1000 if k.endswith("_milliseconds_total") else 1)
            for k, v in _SPLASH_COUNTER.findall(metrics)}


def mtplx_counters(metrics: str) -> dict[str, float]:
    """MTPLX's `/metrics` is JSON about finished requests (`recent`, newest last, a capped list):
    summed, it reads as llama-server's counters, tokens and the seconds each phase took, moving
    when a request finishes. When the cap drops an old request the sums fall; a rate never goes
    below zero and a speed needs both tokens and time to rise, so that interval just has none."""
    try:
        recent = json.loads(metrics).get("recent") or []
    except (ValueError, AttributeError):
        return {}
    total = dict.fromkeys(("prompt_tokens_total", "prompt_seconds_total", "tokens_predicted_total",
                           "tokens_predicted_seconds_total"), 0.0)
    for r in recent if isinstance(recent, list) else []:
        if not isinstance(r, dict):
            continue
        total["prompt_tokens_total"] += float(r.get("new_prefill_tokens") or 0)
        total["prompt_seconds_total"] += float(r.get("prompt_eval_time_s") or 0)
        total["tokens_predicted_total"] += float(r.get("completion_tokens") or 0)
        total["tokens_predicted_seconds_total"] += float(r.get("decode_elapsed_s") or 0)
    return total if recent else {}


def is_splash(metrics: str) -> bool:
    return bool(_SPLASH_COUNTER.search(metrics))


def in_progress(slots: list) -> dict[str, float]:
    """What the requests still running have written so far, from llama-server's `/slots`
    (tokens decoded), keyed like the counters. llama-server counts prompt tokens as it reads
    them, but adds a reply's tokens only once the request finishes; finished totals plus this is
    all the output so far, and when a request finishes its count moves from here into the total,
    so the sum neither drops nor counts it twice."""
    decoded = 0.0
    for s in slots if isinstance(slots, list) else []:
        if isinstance(s, dict) and s.get("is_processing"):
            nxt = s.get("next_token")
            nxt = nxt[0] if isinstance(nxt, list) and nxt else nxt
            decoded += float((nxt or {}).get("n_decoded") or 0) if isinstance(nxt, dict) else 0.0
    return {"tokens_predicted_total": decoded}


def speeds(before: dict[str, float], now: dict[str, float]) -> dict[str, float]:
    """How fast each phase ran while it ran, between two readings of the finished counters:
    `prefill_tps`, input tokens per second of prompt reading, and `decode_tps`, output tokens per
    second of generating. Unlike `in_tps` and `out_tps` (tokens over the whole interval, idle time
    included), a prompt read in one second of a five-second interval counts at its real speed.
    A phase with no time in the interval has none."""
    out = {}
    for key, tokens, seconds in (("prefill_tps", "prompt_tokens_total", "prompt_seconds_total"),
                                 ("decode_tps", "tokens_predicted_total", "tokens_predicted_seconds_total")):
        spent = now.get(seconds, 0.0) - before.get(seconds, 0.0)
        made = now.get(tokens, 0.0) - before.get(tokens, 0.0)
        if spent > 0.01 and made > 0:
            out[key] = round(made / spent, 1)
    return out


def model_gflop_per_token(model: str, path: str | None = None) -> float:
    """2 x the model's active parameters (billions), from ~/.dex/local-models.json's
    `active_params_b`: the floating-point work one token takes through the weights. Attention is
    not counted, so long prompts do somewhat more. 0 when the entry gives no size."""
    import json
    path = path or os.environ.get("DEX_LOCAL_MODELS", os.path.expanduser("~/.dex/local-models.json"))
    try:
        entries = json.loads(open(path).read())
    except (OSError, ValueError):
        return 0.0
    for e in entries if isinstance(entries, list) else []:
        if isinstance(e, dict) and model in (e.get("served"), e.get("id")) and e.get("active_params_b"):
            return 2 * float(e["active_params_b"])
    return 0.0


class Machine:
    """One snapshot every few seconds of what the Mac and the server are doing: power draw (the
    battery controller's adapter reading, and `watts`: the whole Mac from the SMC), DRAM bandwidth, the GPU's busy share and clock (scripts/mac_metrics.py), the server's prompt and
    output tokens per second (its /metrics counters), and the work those tokens take in TFLOPS.

    Bandwidth, GPU and token rates are each over the time since the previous snapshot, so one
    loop takes them all and `/proxy/power` returns the latest one rather than reading again."""

    def __init__(self, backend: "Backend", gflop_per_token: float = 0.0) -> None:
        self.backend, self.gflop_per_token = backend, gflop_per_token
        self.power = Power()
        self.bw = self.gpu = self.system_power = None
        try:
            import sys
            here = os.path.dirname(os.path.abspath(__file__))
            if here not in sys.path:
                sys.path.insert(0, here)
            import mac_metrics
        except ImportError as e:
            log.info("no machine readings: %s", e)
            mac_metrics = None
        # Each on its own: a Mac that refuses one (an M5 Ultra names its bandwidth channels per
        # die) keeps the others.
        for attr, make in (("bw", "MemBW"), ("gpu", "GPUState"), ("system_power", "SystemPower")):
            try:
                setattr(self, attr, getattr(mac_metrics, make)() if mac_metrics else None)
            except OSError as e:
                log.info("no %s readings: %s", attr, e)
        self.counters: tuple[float, dict[str, float]] | None = None
        self.latest: dict | None = None
        self.clock = time.time

    async def _read(self, server) -> tuple[dict[str, float], dict[str, float]]:
        """One server's finished counters, and what its running requests add to them."""
        r = await server.http.get(f"{server.url}/metrics", timeout=3)
        done = parse_counters(r.text) if r.status_code == 200 else {}
        running = {}
        if done and not is_splash(r.text):
            with contextlib.suppress(httpx.HTTPError, ValueError):
                sr = await server.http.get(f"{server.url}/slots", timeout=3)
                running = in_progress(sr.json()) if sr.status_code == 200 else {}
        return done, running

    async def _rates(self) -> dict | None:
        if self.backend.state != "awake":
            self.counters = None
            return None
        servers = self.backend.awake() if hasattr(self.backend, "awake") else [self.backend]
        try:
            done: dict[str, float] = {}
            running: dict[str, float] = {}
            for server in servers:  # a pool's counters are the sum of its replicas'
                d, rn = await self._read(server)
                for k, v in d.items():
                    done[k] = done.get(k, 0.0) + v
                for k, v in rn.items():
                    running[k] = running.get(k, 0.0) + v
            now = (self.clock(), {k: v + running.get(k, 0.0) for k, v in done.items()}, done) if done else None
            if hasattr(self.backend, "awake"):
                # The set of replicas can change between readings; a sum that falls is not a rate.
                key = tuple(b.port for b in servers)
                if getattr(self, "_servers", key) != key:
                    self.counters = None
                self._servers = key
        except (httpx.HTTPError, ValueError):
            now = None
        if not now or not now[1]:
            return None
        before, self.counters = self.counters, now
        if not before or now[0] <= before[0]:
            return None
        dt = now[0] - before[0]
        rate = {k: max(0.0, (now[1].get(k, 0) - before[1].get(k, 0)) / dt) for k in _TOKENS}
        in_tps, out_tps = rate["prompt_tokens_total"], rate["tokens_predicted_total"]
        out = {"in_tps": round(in_tps, 1), "out_tps": round(out_tps, 1)}
        if self.gflop_per_token:
            out["tflops"] = round((in_tps + out_tps) * self.gflop_per_token / 1000, 2)
        out |= speeds(before[2] if len(before) > 2 else {}, now[2])
        return out

    async def snapshot(self) -> dict:
        snap: dict = {"at": round(time.time()), "power": await self.power.read()}
        if self.bw:
            snap["dram"] = await asyncio.to_thread(self.bw.read)
        if self.gpu:
            snap["gpu"] = await asyncio.to_thread(self.gpu.read)
        if self.system_power and (watts := await asyncio.to_thread(self.system_power.read)):
            snap["watts"] = watts
        snap["tokens"] = await self._rates()
        self.latest = snap
        return snap

    @staticmethod
    def describe(s: dict, active: int) -> str:
        parts = []
        if p := s.get("power"):
            parts.append(f"{p['adapter_w']:.1f} W from the adapter (~{p['wall_w']:.1f} W at the wall), "
                         f"{battery_text(p['battery_w'])} (reading {p['fresh_s']} s old)")
        if (w := s.get("watts")) and "system_w" in w:
            parts.append(f"system {w['system_w']:.1f} W ({w.get('source', 'SMC')})")
        if (d := s.get("dram")) and "total" in d:
            parts.append(f"DRAM {d['total']['avg_gbs']:.0f} GB/s (read {d.get('read', {}).get('avg_gbs', 0):.0f}, "
                         f"write {d.get('write', {}).get('avg_gbs', 0):.0f}, p95 {d['total']['p95_gbs']:.0f})")
        if g := s.get("gpu"):
            parts.append(f"GPU {g['active'] * 100:.0f}% busy at {g['mhz']} MHz "
                         f"(ceiling {g['busy_ceiling_tflops']:.1f} TFLOPS)")
        if t := s.get("tokens"):
            parts.append(f"{t['in_tps']:.0f} t/s in, {t['out_tps']:.1f} t/s out"
                         + (f", ~{t['tflops']:.2f} TFLOPS of FP16 work" if "tflops" in t else ""))
            if "prefill_tps" in t or "decode_tps" in t:
                parts.append("speed " + ", ".join(x for x in (
                    f"prefill {t['prefill_tps']:.0f} t/s" if "prefill_tps" in t else "",
                    f"decode {t['decode_tps']:.1f} t/s" if "decode_tps" in t else "") if x))
        return f"machine: {'; '.join(parts)}; {active} in flight"


class Backend:
    """The vLLM process: stopped, starting, awake or asleep."""

    def __init__(self, serve: str, port: int, model: str, sleep_after: float, stop_after: float,
                 start_timeout: float = 900, peers: list[str] | None = None, peer_wait: float = 1800,
                 stop_grace: float = 30, ready_path: str = "/health") -> None:
        self.stop_grace = stop_grace
        self.ready_path = "/" + ready_path.lstrip("/")
        self.peers, self.peer_wait = [u.rstrip("/") for u in peers or []], peer_wait
        self.serve, self.port, self.model = os.path.expanduser(serve), port, model
        self.sleep_after, self.stop_after, self.start_timeout = sleep_after, stop_after, start_timeout
        self.url = f"http://127.0.0.1:{port}"
        self.state = "stopped"
        self.proc: asyncio.subprocess.Process | None = None
        self.active = 0
        #: Requests waiting for the server to start or wake (not yet in flight).
        self.waiting = 0
        #: At most this many requests in flight on the server at once (a Pool's `--per-replica`);
        #: the rest wait in the proxy. None: no limit.
        self.slots: asyncio.Semaphore | None = None
        self.last = time.time()
        self.lock = asyncio.Lock()
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10))
        #: Added to the serve script's environment (model_router.py sets MAXMEM, a Splash budget).
        self.extra_env: dict[str, str] = {}

    async def ready(self) -> None:
        """Wake or start the server, whichever it needs. Requests wait here."""
        async with self.lock:
            if self.state == "awake" and self.proc and self.proc.returncode is None:
                return
            if self.proc is None or self.proc.returncode is not None:
                await self._release_peers()
                await self._start()
            elif self.state == "asleep":
                r = await self.http.post(f"{self.url}/wake_up")
                r.raise_for_status()
                log.info("woke the server")
            self.state = "awake"

    async def _release_peers(self) -> None:
        """Wait until every peer has stopped its server, so both never load at once."""
        for peer in self.peers:
            t0 = time.time()
            while True:
                try:
                    r = (await self.http.post(f"{peer}/proxy/release", timeout=60)).json()
                except (httpx.HTTPError, ValueError):
                    break  # the peer proxy is not running: nothing of it is loaded
                if r.get("stopped"):
                    break
                if time.time() - t0 > self.peer_wait:
                    raise RuntimeError(f"{peer} stayed busy for {self.peer_wait:.0f} s")
                log.info("waiting for %s to finish %s request(s) before loading", peer, r.get("busy"))
                await asyncio.sleep(5)

    async def release(self) -> dict:
        """A peer needs the memory: stop now unless requests are in flight."""
        async with self.lock:
            if self.active:
                return {"stopped": False, "busy": self.active}
            if self.proc is not None:
                log.info("a peer needs the memory: stopping")
                await self.stop()
            return {"stopped": True}

    async def _start(self) -> None:
        self.state = "starting"
        log.info("starting the server: %s", self.serve)
        env = {**os.environ, **self.extra_env, "PORT": str(self.port), "VLLM_SERVER_DEV_MODE": "1"}
        self.proc = await asyncio.create_subprocess_exec(self.serve, env=env, start_new_session=True)
        t0 = time.time()
        while time.time() - t0 < self.start_timeout:
            if self.proc.returncode is not None:
                self.state = "stopped"
                raise RuntimeError(f"the server exited while starting ({self.proc.returncode})")
            with contextlib.suppress(httpx.HTTPError):
                if (await self.http.get(f"{self.url}{self.ready_path}", timeout=3)).status_code == 200:
                    log.info("server up after %.0f s", time.time() - t0)
                    return
            await asyncio.sleep(2)
        await self.stop()
        raise RuntimeError("the server did not start in time")

    async def sleep(self) -> None:
        async with self.lock:
            if self.state != "awake" or self.active:
                return
            r = await self.http.post(f"{self.url}/sleep", params={"level": 1})
            if r.status_code < 300:
                self.state = "asleep"
                log.info("idle %.0f s: asleep (KV cache freed)", time.time() - self.last)
            else:
                log.warning("sleep refused: %s %s", r.status_code, r.text[:200])

    async def stop(self) -> None:
        proc, self.proc = self.proc, None
        self.state = "stopped"
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGINT)
        try:
            # A server whose stop is slow (a Colab runtime being released) gets its grace.
            await asyncio.wait_for(proc.wait(), self.stop_grace)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
        log.info("stopped the server (memory freed)")

    def pick(self) -> "Backend":
        """The server a request goes to: this one (a Pool picks among its replicas)."""
        return self

    async def watch(self) -> None:
        """Sleep, then stop, the server once nothing has used it for a while."""
        while True:
            await asyncio.sleep(20)
            if self.active or self.proc is None:
                continue
            idle = time.time() - self.last
            if idle >= self.stop_after:
                async with self.lock:
                    if not self.active and time.time() - self.last >= self.stop_after:
                        log.info("idle %.0f s: stopping", idle)
                        await self.stop()
            elif self.sleep_after > 0 and idle >= self.sleep_after and self.state == "awake":
                await self.sleep()


class Pool:
    """Several copies of one server behind one proxy (`--replicas N`): replica i listens on the
    backend port + i. A request goes to the replica with the fewest requests in flight or waiting,
    the lowest port on a tie, so one request at a time stays on the first copy and only concurrent
    ones start the others. For a server that serves one request at a time (MTPLX's default
    scheduler: Inkling 2 Mini's total throughput stayed at ~67 t/s from 2 to 16 requests, and its
    batched schedulers fail for that model, 2026-11-27), N copies serve N at once. `per_replica`
    caps the requests sent to one copy at once; the rest wait in the proxy for a free one (8 copies
    of Inkling with 16 requests ran out of memory: MTPLX refused 4 prompts). Releasing, for a
    peer, stops them all; idle copies stop on their own. Everything else reads like one Backend.

    `scale_at` is for a server that batches: a copy takes requests until it has that many, and
    only then does the next copy get one (and start, if it is stopped). Splash runs at most 8
    requests at once; Qwen4 35B-A3B on one copy gave 245 t/s at 8 at once, two copies sharing
    those 8 gave 277, and spread evenly from the second request two copies were slower than one
    (144 against 171 t/s at 2), 2026-12-04. Past every copy's share, the least busy one."""

    def __init__(self, replicas: list[Backend], per_replica: int = 0, scale_at: int = 0) -> None:
        if not replicas:
            raise ValueError("a pool needs at least one replica")
        self.replicas = replicas
        self.scale_at = scale_at
        if per_replica > 0:
            for b in replicas:
                b.slots = asyncio.Semaphore(per_replica)
        first = replicas[0]
        self.model, self.peers = first.model, first.peers
        self.sleep_after, self.stop_after = first.sleep_after, first.stop_after
        self.http, self.url = first.http, first.url

    def pick(self) -> Backend:
        if self.scale_at > 0:
            room = [b for b in self.replicas if b.active + b.waiting < self.scale_at]
            if room:
                return min(room, key=lambda b: b.port)
        return min(self.replicas, key=lambda b: (b.active + b.waiting, b.port))

    @property
    def state(self) -> str:
        states = {b.state for b in self.replicas}
        return next((s for s in ("awake", "starting", "asleep") if s in states), "stopped")

    @property
    def active(self) -> int:
        return sum(b.active for b in self.replicas)

    @property
    def waiting(self) -> int:
        return sum(b.waiting for b in self.replicas)

    @property
    def last(self) -> float:
        return max(b.last for b in self.replicas)

    @last.setter
    def last(self, value: float) -> None:
        for b in self.replicas:
            b.last = value

    def awake(self) -> list[Backend]:
        return [b for b in self.replicas if b.state == "awake"]

    async def release(self) -> dict:
        busy = self.active
        if busy:
            return {"stopped": False, "busy": busy}
        results = [await b.release() for b in self.replicas]
        return {"stopped": all(r.get("stopped") for r in results)}

    async def stop(self) -> None:
        for b in self.replicas:
            await b.stop()

    async def watch(self) -> None:
        await asyncio.gather(*(b.watch() for b in self.replicas))


class Done:
    """Ends one request's time in flight, once, whichever way the request ends. A count left
    behind keeps the server loaded for good and makes every peer wait on it (2026-11-21: a
    client that left while Qwen3.6 was starting kept it "busy" and Inkling waiting 30 min)."""

    def __init__(self, backend: Backend) -> None:
        self.backend, self.ended = backend, False

    def __call__(self) -> None:
        if not self.ended:
            self.ended = True
            self.backend.active -= 1
            self.backend.last = time.time()
            if self.backend.slots is not None:
                self.backend.slots.release()


#: The field a chat completion carries the machine snapshot in; OpenAI-compatible clients
#: ignore fields they do not know.
MACHINE_FIELD = "dex_machine"
#: A stream's closing chunk: it names a finish reason or carries the usage.
_CLOSING = re.compile(rb'"finish_reason"\s*:\s*"|"usage"\s*:\s*\{')


class Tagger:
    """Adds the latest machine snapshot to a chat completion on its way to the client.

    A stream gets it on its first `data:` chunk, on any chunk once a newer snapshot exists, and
    on its closing chunk (one with a finish reason or usage), so a client that reads only the
    end still sees it; a JSON reply gets it at its top level. Only whole lines are changed, so
    a chunk boundary inside a line is kept until the line ends."""

    def __init__(self, latest, stream: bool) -> None:
        self.latest, self.stream = latest, stream
        self.pending = b""
        self.sent_at: object = None

    def _tag(self, raw: bytes, force: bool = False) -> bytes:
        snap = self.latest()
        if not snap or (not force and snap.get("at") == self.sent_at):
            return raw
        try:
            obj = json.loads(raw)
        except ValueError:
            return raw
        if not isinstance(obj, dict):
            return raw
        obj[MACHINE_FIELD] = snap
        self.sent_at = snap.get("at")
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()

    def _line(self, line: bytes) -> bytes:
        body = line.rstrip(b"\r")
        if not body.startswith(b"data:") or body.strip().endswith(b"[DONE]"):
            return line
        payload = body[5:].strip()
        closing = bool(_CLOSING.search(payload))
        tagged = self._tag(payload, force=closing or self.sent_at is None)
        return line if tagged is payload else b"data: " + tagged + line[len(body):]

    def feed(self, chunk: bytes) -> bytes:
        if not self.stream:
            self.pending += chunk
            return b""
        self.pending += chunk
        *lines, self.pending = self.pending.split(b"\n")
        return b"".join(self._line(line) + b"\n" for line in lines)

    def close(self) -> bytes:
        rest, self.pending = self.pending, b""
        if not self.stream:
            return self._tag(rest, force=True) if rest else rest
        return self._line(rest) if rest else rest


class Forwarded(StreamingResponse):
    """The server's streamed reply. Ends the request's time in flight even when the client goes
    before the reply starts, when the body generator never runs and so never cleans up."""

    def __init__(self, done: Done, upstream: httpx.Response, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.done, self.upstream = done, upstream

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if not self.done.ended:
                await self.upstream.aclose()
                self.done()


DROPPED_IMAGE = "[an earlier image, left out: this model takes at most {limit} images a request]"


def trim_images(content: bytes, limit: int) -> tuple[bytes, int]:
    """A chat request with its oldest images left out, so that it carries at most `limit`.

    A request carries the whole conversation, so an agent's session that has opened
    many images (Splash takes at most 64 a request) would otherwise be refused on
    every request from then on, and could never go on. The oldest go first, in steps
    of half the limit: the images left out stay the same for the next limit/2
    images, so the start of the prompt, and the server's cache of it, holds between
    steps. Each is replaced by a short note saying so. Anything that is not a chat
    request with too many images is returned as it came. Returns (body, how many left out).
    """
    if limit <= 0 or b"image_url" not in content:
        return content, 0
    try:
        req = json.loads(content)
    except ValueError:
        return content, 0
    parts = [(m["content"], i) for m in req.get("messages") or [] if isinstance(m, dict)
             and isinstance(m.get("content"), list)
             for i, part in enumerate(m["content"]) if isinstance(part, dict) and part.get("type") == "image_url"]
    over = len(parts) - limit
    if over <= 0:
        return content, 0
    step = max(1, limit // 2)
    drop = min(len(parts), -(-over // step) * step)
    note = {"type": "text", "text": DROPPED_IMAGE.format(limit=limit)}
    for msg_content, i in parts[:drop]:
        msg_content[i] = dict(note)
    return json.dumps(req).encode(), drop


def split_embeddings(content: bytes, size: int) -> list[bytes] | None:
    """An embeddings request with more than `size` inputs, as requests of at most `size` each,
    in order; None for anything else (one string, one input given as token ids, a body that is
    not JSON), which goes on whole."""
    if size <= 0:
        return None
    try:
        req = json.loads(content)
    except ValueError:
        return None
    inputs = req.get("input") if isinstance(req, dict) else None
    if not isinstance(inputs, list) or len(inputs) <= size or all(isinstance(x, int) for x in inputs):
        return None
    return [json.dumps({**req, "input": inputs[i:i + size]}, ensure_ascii=False).encode()
            for i in range(0, len(inputs), size)]


def merge_embeddings(replies: list[dict]) -> dict:
    """The replies to a split request's parts as one reply: the embeddings in order, each
    `index` counted across the parts, and the usage added up."""
    data, usage, offset = [], {}, 0
    for reply in replies:
        part = sorted(reply["data"], key=lambda d: d["index"])
        data += [{**d, "index": d["index"] + offset} for d in part]
        offset += len(part)
        for k, v in (reply.get("usage") or {}).items():
            if isinstance(v, (int, float)):
                usage[k] = usage.get(k, 0) + v
    return {**replies[0], "data": data, "usage": usage}


def app_for(backend: Backend, power_every: float = 5, gflop_per_token: float = 0.0,
            max_images: int = 0, split_inputs: int = 0) -> Starlette:
    machine = Machine(backend, gflop_per_token)

    async def sample() -> None:
        """A snapshot every `power_every` seconds, logged while requests are in flight."""
        while True:
            await asyncio.sleep(power_every)
            try:
                snap = await machine.snapshot()
            except Exception:  # noqa: BLE001 - a reading must never take the proxy down
                log.exception("machine snapshot failed")
                continue
            if backend.active:
                log.info(Machine.describe(snap, backend.active))

    async def current() -> dict:
        # Without the loop (power_every 0) there is no shared interval to keep, so read now.
        return machine.latest if power_every > 0 and machine.latest else await machine.snapshot()

    async def power_now(_: Request) -> Response:
        return JSONResponse(await current())

    async def models(_: Request) -> Response:
        # Answered here: dex polls it, and asking must not wake or keep the model.
        return JSONResponse({"object": "list", "data": [
            {"id": backend.model, "object": "model", "owned_by": "local", "root": backend.model}]})

    async def status(_: Request) -> Response:
        return JSONResponse({"state": backend.state, "active": backend.active, "waiting": backend.waiting,
                             "peers": backend.peers,
                             "idle_s": round(time.time() - backend.last), "sleep_after_s": backend.sleep_after,
                             "stop_after_s": backend.stop_after, "machine": await current(),
                             **({"replicas": [{"port": b.port, "state": b.state, "active": b.active,
                                               "waiting": b.waiting} for b in backend.replicas]}
                                if isinstance(backend, Pool) else {})})

    async def enter(server: Backend) -> Done:
        """Waits for a place on the server (`--per-replica`) and for it to be ready; the request
        is in flight from then until the returned Done is called. The wait is counted from the
        first step, before anything yields, so the next request's pick already sees it."""
        server.waiting += 1
        server.last = time.time()
        slot = False  # a slot on the replica (`--per-replica`), held until Done
        try:
            if server.slots is not None:
                await server.slots.acquire()
                slot = True
            await server.ready()
            # In flight from here: counted before the lock is free for a peer's release.
            server.active += 1
        except BaseException:
            if slot:
                server.slots.release()
            raise
        finally:
            server.waiting -= 1
        return Done(server)

    def unavailable(e: Exception) -> Response:
        return JSONResponse({"error": {"message": f"local model server unavailable: {e}"}}, status_code=503)

    async def embed_in_parts(request: Request, parts: list[bytes]) -> Response:
        """An embeddings request cut into parts (`--split-inputs`), each sent as its own request
        to the copy the pool picks for it, and the replies merged in order. With `--scale-at` a
        copy takes that many parts before the next copy gets one (and starts)."""
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}

        async def one(body: bytes) -> httpx.Response:
            server = backend.pick()
            done = await enter(server)
            try:
                return await server.http.request(request.method, f"{server.url}{request.url.path}",
                                                 params=request.query_params, headers=headers, content=body)
            finally:
                done()

        try:
            replies = await asyncio.gather(*(one(p) for p in parts))
        except httpx.HTTPError as e:
            return JSONResponse({"error": {"message": f"local model server: {e}"}}, status_code=502)
        except Exception as e:  # noqa: BLE001 - a server that did not start
            return unavailable(e)
        failed = next((r for r in replies if r.status_code >= 400), None)
        if failed is not None:
            return Response(failed.content, status_code=failed.status_code,
                            media_type=failed.headers.get("content-type"))
        try:
            merged = merge_embeddings([r.json() for r in replies])
        except (ValueError, KeyError, TypeError) as e:
            return JSONResponse({"error": {"message": f"local model server: unreadable reply ({e})"}}, status_code=502)
        return JSONResponse(merged)

    async def forward(request: Request) -> Response:
        # The body is read before the wait for the server: a start takes a minute or more, and a
        # client that left meanwhile must not be found out only once the request counts as in flight.
        content = await request.body()
        if split_inputs and request.method == "POST" and request.url.path.endswith("/embeddings"):
            parts = split_embeddings(content, split_inputs)
            if parts:
                return await embed_in_parts(request, parts)
        # A Pool's replica with the fewest requests on it; a single Backend is itself.
        server = backend.pick()
        if max_images and request.url.path.endswith("/chat/completions"):
            content, dropped = trim_images(content, max_images)
            if dropped:
                log.info("left out the %d oldest images of a request (at most %d a request)", dropped, max_images)
        try:
            done = await enter(server)
        except Exception as e:  # noqa: BLE001 - anything else (the client left) goes on up
            return unavailable(e)
        try:
            headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
            upstream = server.http.build_request(request.method, f"{server.url}{request.url.path}",
                                                  params=request.query_params, headers=headers, content=content)
            r = await server.http.send(upstream, stream=True)
        except httpx.HTTPError as e:
            done()
            return JSONResponse({"error": {"message": f"local model server: {e}"}}, status_code=502)
        except BaseException:
            done()
            raise

        kind = r.headers.get("content-type", "")
        tag = (request.url.path.endswith("/chat/completions") and not r.headers.get("content-encoding")
               and ("text/event-stream" in kind or "application/json" in kind))
        tagger = Tagger(lambda: machine.latest, stream="text/event-stream" in kind) if tag else None

        async def body():
            try:
                async for chunk in r.aiter_raw():
                    yield tagger.feed(chunk) if tagger else chunk
                if tagger and (rest := tagger.close()):
                    yield rest
            finally:
                await r.aclose()
                done()

        return Forwarded(done, r, body(), status_code=r.status_code,
                         headers={k: v for k, v in r.headers.items() if k.lower() not in HOP})

    async def release(_: Request) -> Response:
        return JSONResponse(await backend.release())

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        watcher = asyncio.create_task(backend.watch())
        logger = asyncio.create_task(sample()) if power_every > 0 else None
        try:
            yield
        finally:
            watcher.cancel()
            if logger:
                logger.cancel()
            await backend.stop()

    app = Starlette(routes=[
        Route("/v1/models", models, methods=["GET"]),
        Route("/proxy/status", status, methods=["GET"]),
        Route("/proxy/power", power_now, methods=["GET"]),
        Route("/proxy/release", release, methods=["POST"]),
        Route("/{path:path}", forward, methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
    ], lifespan=lifespan)
    app.state.machine = machine
    return app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serve", required=True, help="script that starts vLLM on $PORT with --enable-sleep-mode")
    ap.add_argument("--model", required=True, help="the served model name")
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--backend-port", type=int, default=8101)
    ap.add_argument("--sleep-after", type=float, default=600,
                    help="idle seconds before sleeping (default 10 min); 0 never sleeps, for a server with no "
                         "sleep mode such as llama.cpp's")
    ap.add_argument("--stop-after", type=float, default=3600, help="idle seconds before stopping (default 1 h)")
    ap.add_argument("--start-timeout", type=float, default=900,
                    help="seconds a start may take before the request gets a 503 (default 15 min)")
    ap.add_argument("--power-every", type=float, default=5,
                    help="seconds between power-draw log lines while requests are in flight; 0 turns them off")
    ap.add_argument("--stop-grace", type=float, default=30,
                    help="seconds a stopping server gets before it is killed (default 30; more for a remote "
                         "server whose release takes a while)")
    ap.add_argument("--peer", action="append", default=[],
                    help="another proxy (e.g. http://127.0.0.1:8100) whose model must be unloaded before this one "
                         "loads; repeatable")
    ap.add_argument("--ready-path", default="/health",
                    help="the backend's path that answers 200 once it can serve (default /health; Splash: /ready)")
    ap.add_argument("--max-images", type=int, default=0,
                    help="images a chat request may carry; the oldest beyond it are left out, half the limit at a "
                         "time (Splash takes at most 64); default 0 leaves requests alone")
    ap.add_argument("--replicas", type=int, default=1,
                    help="copies of the server to run, on --backend-port, +1, ...; each request goes to the one "
                         "with the fewest requests on it, so a server that serves one request at a time serves "
                         "N at once (default 1)")
    ap.add_argument("--per-replica", type=int, default=0,
                    help="with --replicas: requests one copy serves at once; the rest wait in the proxy for a "
                         "free copy (default 0, no limit)")
    ap.add_argument("--scale-at", type=int, default=0,
                    help="with --replicas: requests a copy takes before the next copy gets one (and starts); for a "
                         "server that batches, e.g. 8 for Splash. Default 0: each request to the least busy copy")
    ap.add_argument("--split-inputs", type=int, default=0,
                    help="an embeddings request with more inputs than this is sent as parts of this many, each "
                         "its own request, so with --replicas and --scale-at a large batch fills one copy and "
                         "then starts the next; the replies are merged in order. Default 0: requests go whole")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    def one(port: int) -> Backend:
        return Backend(a.serve, port, a.model, a.sleep_after, a.stop_after, start_timeout=a.start_timeout,
                       peers=a.peer, stop_grace=a.stop_grace, ready_path=a.ready_path)
    backend = one(a.backend_port) if a.replicas <= 1 else Pool([one(a.backend_port + i) for i in range(a.replicas)],
                                                                   per_replica=a.per_replica, scale_at=a.scale_at)
    uvicorn.run(app_for(backend, a.power_every, model_gflop_per_token(a.model), a.max_images, a.split_inputs), host="127.0.0.1", port=a.port, log_level="warning",
                timeout_graceful_shutdown=max(40, a.stop_grace + 10))


if __name__ == "__main__":
    main()

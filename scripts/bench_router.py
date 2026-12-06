#!/usr/bin/env python
"""Benchmark the models behind the model router, for the Models tab of its cost page.

    .venv/bin/python scripts/bench_router.py                       # every model in the config
    .venv/bin/python scripts/bench_router.py --models Qwen4-35B-A3B-Q8_0 bge-m3
    .venv/bin/python scripts/bench_router.py --import results.jsonl --at 2026-12-05T14:16

One model at a time, each from cold: everything is unloaded first (`/router/unload`), so run it
when nothing else needs the local models. For a chat model, three phases, each timed by the
engine as the router logs it (`/router/requests`: its load, prefill and decode times) as well as
by this client:

- load: the first request loads the model; the router's load time, apart from the first reply;
- prefill: prompts of about 1k, 8k and 32k tokens, one at a time (two of each), and the 8k one at
  4 at once, each asking for a single token, each starting with something new so no prompt cache
  helps: prompt tokens a second;
- decode: 2 x N short prompts answered with 512 tokens at N = 1, 2, 4, 8 and 16 at once: output
  tokens a second, each request's (from the engine's decode time) and all together;
- jobs: real tasks from public datasets, the same prompts for every model (built once by
  `scripts/bench_datasets.py` into `--jobs`): HotpotQA questions (about 1k tokens in, 100 out) with
  no reasoning, LongBench government reports to summarise (10k in, 1k out) at medium, and
  InfiniteBench novels to summarise (100k in, 10k out) at high; 64 questions, 64 reports and 16
  books, each set sent 1, 2, 8 and 16 at once and answered at its natural length: prefill and decode speed, each request's time,
  and the tokens a second of all of them together.

Every request sends the API key "benchmark", by which the router's Metrics page tells them apart.
A request the engine cannot answer (502-504: it crashed and is restarting) waits for it and is
sent again (RETRY_FOR_S); a jobs line counts them (`retried`, `retries`).
Each line also carries the Mac's readings over its requests (`sys`: watts, GPU busy %, DRAM
GB/s and TFLOPS on average, the model's RAM at most), from the router's log of each request.

An embedding model (one with `split_inputs`) gets requests of 128, 256, 512 and 1024 inputs,
three of each. Each result is a JSON line (on stdout, and in `--out`)
and a row of the stats database's `benchmarks` table under one run id, written as it comes, so
the page shows a run while it goes on. `--import` saves the lines of an earlier run instead
(again under one run; importing the same file twice replaces it).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from datetime import datetime
from pathlib import Path

import asyncpg
import httpx

sys.path.insert(0, str(Path(__file__).parent))
import router_stats as rs  # noqa: E402

LEVELS = [1, 2, 4, 8, 16]
#: Prompt sizes for the prefill phase, in tokens (about), and those also sent 4 at once.
PREFILL = [1000, 8000, 32000]
PREFILL_AT_ONCE = {8000: 4}
#: The jobs phase: its buckets in order, and how many of a bucket's prompts are sent at once.
JOB_BUCKETS = ["small", "medium", "large"]
JOB_LEVELS = [1, 2, 8, 16]
#: Prompts of each bucket sent at each level: the books are 16, since each takes a minute or more.
JOB_EXAMPLES = {"small": 64, "medium": 64, "large": 16}
#: The sizes each bucket stands for, for its label: (prompt tokens, output tokens), about.
JOB_SIZES = {"small": (1000, 100), "medium": (10000, 1000), "large": (100000, 10000)}
BATCHES = [128, 256, 512, 1024]
#: The API key every request of a benchmark sends: how the router's log tells them apart.
API_KEY = "benchmark"
MAX_TOKENS = 512
TOPICS = ["TCP congestion control", "B-trees", "photosynthesis", "the French revolution", "GPU memory hierarchies",
          "garbage collection", "plate tectonics", "public-key cryptography", "the Krebs cycle", "compilers",
          "jazz harmony", "orbital mechanics", "relational joins", "immune memory", "Rust ownership", "tides"]


class Run:
    def __init__(self, router: str, out: str | None, conn: asyncpg.Connection | None, run: str,
                 jobs: dict[str, list[dict]] | None = None, phases: set[str] | None = None,
                 levels: list[int] | None = None) -> None:
        self.router, self.out, self.conn, self.run = router, out, conn, run
        self.jobs = jobs or {}
        self.phases = phases or {"prefill", "decode", "jobs"}
        #: How many requests at once the decode and jobs phases send (default LEVELS, JOB_LEVELS).
        self.levels, self.job_levels = levels or LEVELS, levels or JOB_LEVELS
        self.rows: list[dict] = []

    async def emit(self, row: dict) -> None:
        row = {**row, "at": round(time.time(), 3)}
        print(json.dumps(row), flush=True)
        if self.out:
            with open(self.out, "a") as f:
                f.write(json.dumps(row) + "\n")
        self.rows.append(row)
        if self.conn is not None:
            await rs.save_benchmark(self.conn, self.run, self.rows)


async def unload(c: httpx.AsyncClient, router: str) -> None:
    await c.post(f"{router}/router/unload", json={})
    for _ in range(120):
        if (await c.get(f"{router}/router/status")).json()["in_use_gb"] == 0:
            return
        await asyncio.sleep(2)


PASSAGE = ("The quick survey of distributed systems begins with clocks, which drift, and with networks, which "
           "drop, reorder and delay messages. Consensus protocols such as Paxos and Raft elect a leader, replicate "
           "a log and commit entries once a majority acknowledges them. Storage engines trade write amplification "
           "against read amplification: log-structured merge trees batch writes into sorted runs and compact them "
           "later, while B-trees update pages in place. Caches sit in front of everything and fail in interesting "
           "ways when they are cold, when they stampede, and when their invalidation lags the data they copy. ")


def long_prompt(tokens: int) -> str:
    """About `tokens` tokens of prose (about four characters a token), opened by a line no other
    prompt shares, so a prompt cache keyed on the start never helps."""
    head = f"Document {random.getrandbits(64):016x} written at {time.time()}.\n\n"
    body = (PASSAGE * (tokens * 4 // len(PASSAGE) + 1))[: tokens * 4]
    return head + body + "\n\nIn one word, what is this document about?"


#: An engine that crashed restarts and reloads its weights (minutes, for a big model off a USB
#: drive), answering 502-504 meanwhile: a request waits this long for it, trying every RETRY_EVERY_S.
RETRY_FOR_S = 900
RETRY_EVERY_S = 15


async def one_chat(c: httpx.AsyncClient, router: str, model: str, n: int, prompt: str | None = None,
                   max_tokens: int = MAX_TOKENS, effort: dict | None = None, wait: int = 600) -> dict:
    """One request; one the engine could not answer (it crashed and is restarting) is sent again
    once it is back, holding its place meanwhile so the rest do not fail in a burst. `retries`
    says how many times."""
    deadline = time.monotonic() + RETRY_FOR_S
    retries = 0
    while True:
        r = await chat_once(c, router, model, n, prompt, max_tokens, effort, wait)
        if r["status"] not in (502, 503, 504) or time.monotonic() > deadline:
            return {**r, "retries": retries}
        retries += 1
        await asyncio.sleep(RETRY_EVERY_S)


async def chat_once(c: httpx.AsyncClient, router: str, model: str, n: int, prompt: str | None = None,
                    max_tokens: int = MAX_TOKENS, effort: dict | None = None, wait: int = 600) -> dict:
    content = prompt or f"Request {n}: explain {TOPICS[n % len(TOPICS)]} in detail, with examples. ({time.time()})"
    body = {"model": model, "max_tokens": max_tokens, "stream": True, "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": content}], **(effort or {})}
    t0 = time.perf_counter()
    first = usage = None
    async with c.stream("POST", f"{router}/v1/chat/completions", json=body,
                        headers={"X-Capacity-Wait": str(wait)}) as r:
        if r.status_code in (400, 422) and effort:
            # An engine that does not take the reasoning fields is asked again without them.
            await r.aread()
            return {**await chat_once(c, router, model, n, prompt, max_tokens, None, wait), "effort_sent": False}
        if r.status_code != 200:
            return {"status": r.status_code}
        async for line in r.aiter_lines():
            if not line.startswith("data:") or line.endswith("[DONE]"):
                continue
            first = first or time.perf_counter()
            if '"usage"' in line:
                usage = json.loads(line[5:]).get("usage") or usage
    end = time.perf_counter()
    usage = usage or {}
    out = usage.get("completion_tokens", 0)
    return {"status": 200, "ttft": (first or end) - t0, "out": out, "tps": out / max(1e-6, end - (first or t0)),
            "prompt_tokens": usage.get("prompt_tokens", 0), "total": end - t0, "effort_sent": bool(effort),
            "reasoning": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            "stopped": out >= max_tokens}


def effort_fields(level: str, max_tokens: int) -> dict:
    """The reasoning effort as dex sends it to a local model (dex.opencode.local_budgets): the
    OpenAI name and Splash's thinking budget, and llama.cpp's budget, which ends the thinking."""
    budget = {"none": 0, "low": 1024, "medium": 2048, "high": 4096}[level]
    return {"reasoning_effort": level, "thinking_token_budget": budget, "thinking_budget_tokens": budget,
            "max_completion_tokens": max_tokens}


def read_jobs(path: Path, examples: dict[str, int]) -> dict[str, list[dict]]:
    """The jobs file's prompts by bucket, the first `examples[bucket]` of each (in the file's
    fixed order, so a smaller count is a subset of a larger one)."""
    out: dict[str, list[dict]] = {}
    for line in path.read_text().splitlines():
        if line.strip():
            job = json.loads(line)
            out.setdefault(job["bucket"], []).append(job)
    return {b: jobs[:examples.get(b, 64)] for b, jobs in out.items()}


async def logged(c: httpx.AsyncClient, router: str, model: str, since: float, n: int) -> list[dict]:
    """The router's rows for this model's requests since `since` (its log: engine timings)."""
    r = await c.get(f"{router}/router/requests", params={"model": model, "limit": max(50, 2 * n)})
    rows = r.json().get("requests", []) if r.status_code == 200 else []
    return [x for x in rows if datetime.fromisoformat(x["at"]).timestamp() >= since - 0.5]


def system(rows: list[dict]) -> dict:
    """The Mac's readings over a phase's requests, as the router logged them with each: watts,
    GPU busy share, DRAM bandwidth and TFLOPS on average, and the model's RAM at most."""
    ram = [x["model_ram_gb"] for x in rows if x.get("model_ram_gb") is not None]
    return {"watts": avg(rows, "watts"), "gpu_util": avg(rows, "gpu_util"), "dram_gbs": avg(rows, "dram_gbs"),
            "tflops": avg(rows, "tflops"), "ram_gb": round(max(ram), 2) if ram else None}


def avg(rows: list[dict], key: str, scale: float = 1.0) -> float | None:
    vals = [x[key] for x in rows if x.get(key) is not None]
    return round(sum(vals) / len(vals) * scale, 3) if vals else None


async def at_once(c: httpx.AsyncClient, run: Run, model: str, n: int, level: int, **kw) -> tuple[list, list, float]:
    """`n` requests, `level` at a time: the client's view of each, the router's rows, the wall time."""
    sem = asyncio.Semaphore(level)

    async def one(i: int) -> dict:
        async with sem:
            prompt = long_prompt(kw["tokens"]) if kw.get("tokens") else None
            return await one_chat(c, run.router, model, i, prompt, kw.get("max_tokens", MAX_TOKENS))
    since, t = time.time(), time.perf_counter()
    got = await asyncio.gather(*(one(i) for i in range(n)))
    wall = time.perf_counter() - t
    return got, await logged(c, run.router, model, since, n), wall


async def bench_chat(c: httpx.AsyncClient, run: Run, model: str) -> None:
    await unload(c, run.router)
    since, t = time.time(), time.perf_counter()
    warm = await one_chat(c, run.router, model, 999, max_tokens=16)     # loads the model
    total = time.perf_counter() - t
    rows = await logged(c, run.router, model, since, 1)
    load_s = avg(rows, "load_ms", 0.001)
    await run.emit({"model": model, "step": "load+first", "seconds": round(total, 1), "status": warm["status"],
                    "load_s": load_s, "wait_s": avg(rows, "wait_ms", 0.001),
                    "first_reply_s": round(total - (load_s or 0), 2), "sys": system(rows)})
    if warm["status"] != 200:
        return

    for size in PREFILL if "prefill" in run.phases else []:
        for level in (1, PREFILL_AT_ONCE.get(size)):
            if not level:
                continue
            got, logs, wall = await at_once(c, run, model, 2 * level, level, tokens=size, max_tokens=1)
            ok = [r for r in got if r["status"] == 200]
            prompt = sum(r["prompt_tokens"] for r in ok)
            await run.emit({"model": model, "prefill": size, "concurrency": level, "requests": len(got),
                            "ok": len(ok), "wall_s": round(wall, 1),
                            "prompt_tokens": round(prompt / max(1, len(ok))),
                            "ttft_s": round(sum(r["ttft"] for r in ok) / max(1, len(ok)), 2),
                            "prefill_s": avg(logs, "prefill_ms", 0.001), "prefill_tps": avg(logs, "in_tps"),
                            "agg_prefill_tps": round(prompt / wall, 1), "sys": system(logs)})

    for level in run.levels if "decode" in run.phases else []:
        got, logs, wall = await at_once(c, run, model, 2 * level, level)
        ok = [r for r in got if r["status"] == 200]
        out = sum(r["out"] for r in ok)
        await run.emit({"model": model, "concurrency": level, "requests": len(got), "ok": len(ok),
                        "wall_s": round(wall, 1), "agg_out_tps": round(out / wall, 1),
                        "per_req_tps": round(sum(r["tps"] for r in ok) / max(1, len(ok)), 1),
                        "decode_tps": avg(logs, "out_tps"), "wait_s": avg(logs, "wait_ms", 0.001),
                        "ttft_s": round(sum(r["ttft"] for r in ok) / max(1, len(ok)), 2), "out_tokens": out,
                        "sys": system(logs)})

    for bucket in JOB_BUCKETS if "jobs" in run.phases else []:
        jobs = run.jobs.get(bucket) or []
        for level in run.job_levels if jobs else []:
            await run.emit(await job_level(c, run, model, bucket, jobs, level))


async def job_level(c: httpx.AsyncClient, run: Run, model: str, bucket: str, jobs: list[dict], level: int) -> dict:
    """A bucket's prompts, `level` at a time: one result line for them all."""
    sem = asyncio.Semaphore(level)

    async def one(job: dict) -> dict:
        async with sem:
            # A line of its own first, so a prompt cache from the level before does not help.
            prompt = f"Request {random.getrandbits(64):016x}.\n\n{job['prompt']}"
            return await one_chat(c, run.router, model, 0, prompt, job["max_tokens"],
                                  effort_fields(job["effort"], job["max_tokens"]), wait=3600)
    since, t = time.time(), time.perf_counter()
    got = await asyncio.gather(*(one(j) for j in jobs))
    wall = time.perf_counter() - t
    logs = await logged(c, run.router, model, since, len(jobs))
    ok = [r for r in got if r["status"] == 200]
    n = max(1, len(ok))
    prompt, out = sum(r["prompt_tokens"] for r in ok), sum(r["out"] for r in ok)
    reasoning = [r["reasoning"] for r in ok if r.get("reasoning") is not None]
    p_in, p_out = JOB_SIZES[bucket]
    return {"model": model, "job": bucket, "dataset": jobs[0]["dataset"], "effort": jobs[0]["effort"],
            "label": f"{p_in // 1000}k in, {p_out / 1000:g}k out" if p_out >= 1000 else f"{p_in // 1000}k in, {p_out} out",
            "concurrency": level, "requests": len(got), "ok": len(ok),
            "statuses": sorted({r["status"] for r in got if r["status"] != 200}),
            "effort_sent": all(r.get("effort_sent") for r in ok) if ok else None,
            "wall_s": round(wall, 1), "prompt_tokens": round(prompt / n), "out_tokens": round(out / n),
            "out_max": max((r["out"] for r in ok), default=0),
            "reasoning_tokens": round(sum(reasoning) / len(reasoning)) if reasoning else None,
            "capped": sum(1 for r in ok if r.get("stopped")),
            "retries": sum(r.get("retries", 0) for r in got),
            "retried": sum(1 for r in got if r.get("retries")),
            "ttft_s": round(sum(r["ttft"] for r in ok) / n, 2), "total_s": round(sum(r["total"] for r in ok) / n, 1),
            "prefill_s": avg(logs, "prefill_ms", 0.001), "prefill_tps": avg(logs, "in_tps"),
            "decode_s": avg(logs, "decode_ms", 0.001), "decode_tps": avg(logs, "out_tps"),
            "wait_s": avg(logs, "wait_ms", 0.001),
            "agg_in_tps": round(prompt / wall, 1), "agg_out_tps": round(out / wall, 1), "sys": system(logs)}


async def bench_embed(c: httpx.AsyncClient, run: Run, model: str) -> None:
    await unload(c, run.router)
    text = ("Local models on a Mac Studio serve embeddings for retrieval over long technical documents, "
            "with batching across several copies of the server. ") * 6     # ~150 tokens
    since, t = time.time(), time.perf_counter()
    r = await c.post(f"{run.router}/v1/embeddings", json={"model": model, "input": ["warm"]})
    total = time.perf_counter() - t
    rows = await logged(c, run.router, model, since, 1)
    load_s = avg(rows, "load_ms", 0.001)
    await run.emit({"model": model, "step": "load+first", "seconds": round(total, 1), "status": r.status_code,
                    "load_s": load_s, "first_reply_s": round(total - (load_s or 0), 2), "sys": system(rows)})
    for n in BATCHES:
        for rep in range(3):
            since, t = time.time(), time.perf_counter()
            r = await c.post(f"{run.router}/v1/embeddings", json={"model": model, "input": [f"{i} {text}" for i in range(n)]})
            wall = time.perf_counter() - t
            d = r.json() if r.status_code == 200 else {}
            toks = (d.get("usage") or {}).get("prompt_tokens", 0)
            await run.emit({"model": model, "inputs": n, "rep": rep, "status": r.status_code,
                            "vectors": len(d.get("data", [])), "wall_s": round(wall, 2), "tokens": toks,
                            "tok_per_s": round(toks / wall), "inputs_per_s": round(n / wall),
                            "sys": system(await logged(c, run.router, model, since, 1))})


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="~/.dex/router.json")
    ap.add_argument("--router", default="http://127.0.0.1:8300")
    ap.add_argument("--dsn", help="the stats database (default: the config's stats.dsn)")
    ap.add_argument("--models", nargs="*", help="only these models (default: every one in the config)")
    ap.add_argument("--out", help="also append each result line to this file")
    ap.add_argument("--no-db", action="store_true", help="do not write the results to the database")
    ap.add_argument("--import", dest="imported", help="save an earlier run's result lines instead of running")
    ap.add_argument("--at", help="with --import, when that run took place (ISO time) for lines without one")
    ap.add_argument("--run", help="the run's id (default: its start time)")
    ap.add_argument("--jobs", default="~/.dex/bench-data/jobs.jsonl",
                    help="the jobs phase's prompts (scripts/bench_datasets.py builds it)")
    ap.add_argument("--examples", nargs="*", default=[],
                    help="prompts of a job bucket to send, as bucket=count (default small=64 medium=64 large=16; "
                         "at most 128)")
    ap.add_argument("--phases", nargs="*", default=["prefill", "decode", "jobs"],
                    help="which of prefill, decode and jobs to run after the load (default: all)")
    ap.add_argument("--concurrency", nargs="*", type=int, default=None,
                    help="requests at once for the decode and jobs phases, e.g. 2 4 "
                         f"(default: decode {' '.join(map(str, LEVELS))}, jobs {' '.join(map(str, JOB_LEVELS))})")
    a = ap.parse_args()
    config = json.loads(Path(a.config).expanduser().read_text())
    dsn = None if a.no_db else (a.dsn or rs.config_dsn(config.get("stats") or {}))
    conn = await asyncpg.connect(dsn) if dsn else None
    if conn is not None:
        await conn.execute(rs.SCHEMA)
    try:
        if a.imported:
            if conn is None:
                sys.exit("--import needs the database")
            path = Path(a.imported)
            at = datetime.fromisoformat(a.at).timestamp() if a.at else path.stat().st_mtime
            rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
            run = a.run or datetime.fromtimestamp(at).astimezone().isoformat(timespec="minutes")
            print(f"saved {await rs.save_benchmark(conn, run, rows, at)} results as run {run}")
            return
        jobs_file = Path(a.jobs).expanduser()
        counts = {**JOB_EXAMPLES, **{b: min(int(n), 128) for b, n in (x.split("=") for x in a.examples)}}
        jobs = read_jobs(jobs_file, counts) if jobs_file.exists() else {}
        if "jobs" in a.phases and not jobs:
            print(f"no jobs phase: {jobs_file} is missing (scripts/bench_datasets.py builds it)", file=sys.stderr)
        run = Run(a.router, a.out, conn, a.run or datetime.now().astimezone().isoformat(timespec="seconds"),
                  jobs, set(a.phases), sorted(set(a.concurrency)) if a.concurrency else None)
        specs = [m for m in config["models"] if not a.models or m["name"] in a.models]
        # Its requests carry the "benchmark" key, so the Metrics page can tell them from real use.
        async with httpx.AsyncClient(timeout=httpx.Timeout(1900), headers={"Authorization": f"Bearer {API_KEY}"}) as c:
            for spec in specs:
                try:
                    await (bench_embed if spec.get("split_inputs") else bench_chat)(c, run, spec["name"])
                except Exception as e:  # noqa: BLE001 - one model failing does not end the run
                    await run.emit({"model": spec["name"], "error": repr(e)})
            await unload(c, a.router)
    finally:
        if conn is not None:
            await conn.close()


if __name__ == "__main__":
    asyncio.run(main())

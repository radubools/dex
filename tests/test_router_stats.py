"""scripts/router_stats.py: what the model router served, priced, budgeted and rolled up."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import router_stats as rs  # noqa: E402

DSN = os.environ.get("DEX_STATS_TEST_DSN", "postgresql://127.0.0.1/dex_stats_test")

LISTED = {
    "huggingface/Qwen/Qwen3.6-35B-A3B": [{"input": 0.1, "output": 0.8, "cache": {"read": 0.05, "write": 0}}],
    "opencode-go/qwen3.6": [{"input": 9, "output": 9, "cache": {"read": 9, "write": 0}}],
    "opencode-go/flash": [{"input": 0.4, "output": 1.6, "cache": {"read": 0.04, "write": 0.5}},
                          {"tier": {"type": "context", "size": 1000}, "input": 1.2, "output": 4.8,
                           "cache": {"read": 0.12, "write": 1.5}}],
}


def trace(model="Q", **kw) -> rs.Trace:
    t = rs.Trace(model=model, endpoint="/v1/chat/completions", t0=time.perf_counter() - 1.0)
    t.status = 200
    t.usage = {"prompt_tokens": 1000, "completion_tokens": 200,
               "prompt_tokens_details": {"cached_tokens": 400}, "completion_tokens_details": {"reasoning_tokens": 50}}
    t.metrics = {"prefill": {"tokens": 600}, "request_latency": {"ttft_ms": 310, "queue_to_start_ms": 10,
                                                                  "first_token_to_done_ms": 500}}
    for k, v in kw.items():
        setattr(t, k, v)
    return t


def test_each_kind_of_token_is_priced_and_a_long_prompt_takes_its_tier() -> None:
    price = rs.price_of(LISTED["opencode-go/flash"])
    c = rs.cost_of(price, 900, 400, 200, 50)
    assert c["cost_input"] == pytest.approx(500 * 0.4 / 1e6)
    assert c["cost_cached"] == pytest.approx(400 * 0.04 / 1e6)
    assert c["cost_reasoning"] == pytest.approx(50 * 1.6 / 1e6)       # no reasoning rate: the output one
    assert c["cost_output"] == pytest.approx(150 * 1.6 / 1e6)
    assert c["cost_total"] == pytest.approx(sum(v for k, v in c.items() if k != "cost_total"))
    assert rs.cost_of(price, 1500, 0, 0, 0)["cost_input"] == pytest.approx(1500 * 1.2 / 1e6)
    assert rs.cost_of(None, 1, 1, 1, 1) is None


def test_a_stream_and_a_json_reply_give_their_usage_and_timings() -> None:
    t = rs.Trace(model="Q", endpoint="/v1/chat/completions")
    cap = rs.Capture(t, stream=True)
    lines = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n',
             b'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3},'
             b'"timings":{"prompt_ms":12.5,"predicted_ms":40}}\n', b"data: [DONE]\n"]
    joined = b"".join(lines)
    cap.feed(joined[:30])
    cap.feed(joined[30:])
    cap.close()
    assert t.usage == {"prompt_tokens": 7, "completion_tokens": 3} and t.timings["prompt_ms"] == 12.5
    assert t.t_first is not None

    big = {"object": "list", "usage": {"prompt_tokens": 9}, "data": [{"embedding": [0.1] * 40000}]}
    t2 = rs.Trace(model="E", endpoint="/v1/embeddings")
    cap = rs.Capture(t2, stream=False)
    raw = json.dumps(big).encode()
    for i in range(0, len(raw), 4096):
        cap.feed(raw[i:i + 4096])
    cap.close()
    assert t2.usage == {"prompt_tokens": 9}


def test_a_row_has_times_speeds_counts_cost_and_budget() -> None:
    s = rs.Stats(None, budgets=[{"name": "global", "usd": 1000}])
    s.budgets = {"global": {"id": None, "model": None, "usd": 1000.0}}
    s.prices["Q"] = (None, {"source": "x", **rs.price_of(LISTED["huggingface/Qwen/Qwen3.6-35B-A3B"])})
    row = s.finish(trace(wait_s=0.05, load_s=0.0, machine={"watts": {"system_w": 120.0}, "gpu": {"active": 0.5},
                                                             "dram": {"total": {"avg_gbs": 300.0}}},
                         model_tokens={"in_tps": 900, "out_tps": 80, "tflops": 1.5}, global_tokens=(1000, 100),
                         model_concurrent=2, other_concurrent=1))
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"], row["tokens_reasoning"]) == (1000, 400, 200, 50)
    assert row["prefill_ms"] == 300 and row["decode_ms"] == 500 and row["wait_ms"] == pytest.approx(60)
    assert row["in_tps"] == pytest.approx(2000) and row["out_tps"] == pytest.approx(400)
    assert row["network_ms"] == pytest.approx(row["total_ms"] - 860, abs=1)
    assert (row["model_in_tps"], row["global_out_tps"], row["tflops"]) == (900, 100, 1.5)
    assert (row["watts"], row["gpu_util"], row["dram_gbs"]) == (120, 50, 300)
    assert (row["model_requests"], row["global_requests"]) == (1, 1)
    assert row["cost_total"] == pytest.approx((600 * 0.1 + 400 * 0.05 + 200 * 0.8) / 1e6)
    assert row["budget_pct"] == pytest.approx(100 * row["cost_total"] / 1000)
    again = s.finish(trace(model="Other"))
    assert (again["model_requests"], again["global_requests"]) == (1, 2) and again["cost_total"] is None
    failed = s.finish(trace(status=503, usage=None, error="capacity_exceeded"))
    assert failed["model_requests"] == 1 and failed["tokens_in"] is None


def test_weeks_start_on_monday_and_months_on_the_first() -> None:
    b = rs.buckets(datetime(2026, 12, 5, 15, 42).timestamp())     # a Saturday
    assert b["week"].day == 30 and b["week"].month == 11 and b["month"].day == 1 and b["hour"].hour == 15
    assert b["year"].month == 1


# ------------------------------------------------------------------ database


@pytest.fixture
def stats_db():
    import asyncpg

    async def reset():
        try:
            c = await asyncpg.connect(DSN)
        except (OSError, asyncpg.PostgresError) as e:
            pytest.skip(f"no stats test database: {e}")
        await c.execute("DROP TABLE IF EXISTS requests, rollups, prices, budgets CASCADE")
        await c.close()
    asyncio.run(reset())
    return DSN


def test_rows_and_rollups_are_written_in_batches_and_prices_only_when_they_change(stats_db) -> None:
    listed = dict(LISTED)

    async def go():
        s = rs.Stats(stats_db, prices={"Q": ["huggingface/Qwen/Qwen3.6-35B-A3B", "opencode-go/qwen3.6"],
                                       "F": ["huggingface/missing", "opencode-go/flash"]},
                     budgets=[{"name": "global", "usd": 1000}, {"name": "q", "usd": 10, "model": "Q"}],
                     flush_s=3600, read_prices=lambda: listed)
        await s.start()
        assert s.prices["Q"][1]["source"] == "huggingface/Qwen/Qwen3.6-35B-A3B"   # the standard API first
        assert s.prices["F"][1]["source"] == "opencode-go/flash"                 # Go only when it is not listed
        for _ in range(3):
            s.finish(trace())
        s.finish(trace(model="F"))
        assert await s.flush() == 4
        await s.refresh_prices()                       # unchanged: no new row
        listed["huggingface/Qwen/Qwen3.6-35B-A3B"] = [{"input": 0.2, "output": 0.8, "cache": {"read": 0.05}}]
        await s.refresh_prices()                       # changed: a second row for Q
        del listed["opencode-go/flash"]
        await s.refresh_prices()                       # gone: F keeps its last price
        assert s.prices["F"][1]["input"] == 0.4
        row = s.finish(trace())
        days = await s.aggregates("day")
        months = await s.aggregates("month", "Q")
        recent = await s.recent(2)
        n_prices = await s.pool.fetchval("SELECT count(*) FROM prices")
        await s.stop()

        again = rs.Stats(stats_db, budgets=[{"name": "global", "usd": 1000}], read_prices=dict)
        await again.start()
        counts = (again.total, again.counts.get("Q"))
        await again.stop()
        return row, days, months, recent, n_prices, counts
    row, days, months, recent, n_prices, counts = asyncio.run(go())
    assert n_prices == 3
    assert row["model_requests"] == 4 and row["global_requests"] == 5 and row["model_budget_pct"] > row["budget_pct"]
    day = days[0]
    assert day["requests"] == 5 and day["tokens_in"] == 5000 and day["tokens_cached"] == 2000
    assert day["max_concurrent"] == 0 and day["in_tps"] == pytest.approx(2000) and day["avg_prefill_ms"] == 300
    assert months[0]["requests"] == 4 and months[0]["budget_usd"] == 10 and months[0]["budget_pct"] > 0
    assert recent[0]["model"] == "Q" and "content" not in recent[0]
    assert counts == (5, 4)                            # counts and spend come back after a restart


# ------------------------------------------------------------------- the router


def test_the_router_logs_a_request_with_its_usage_and_serves_the_aggregates(monkeypatch) -> None:
    import test_model_router as tm
    servers = {"started": [], "stopped": [], "gate": None}
    monkeypatch.setattr(tm.lmp.Backend, "_start", lambda self: _started(self, servers))
    monkeypatch.setattr(tm.lmp.Backend, "stop", lambda self: _stopped(self))
    router, app = tm.make(servers, 230, [dict(tm.SMALL, prices=["x/small"])])
    router.stats.prices["Small"] = (None, {"source": "x/small", **rs.price_of([{"input": 1, "output": 2}])})
    router.stats.budgets = {"global": {"id": None, "model": None, "usd": 1000.0}}

    async def go():
        r = await tm.chat(app, "Small")
        capacity = await tm.chat(app, "nope")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8300") as c:
            logged = (await c.get("/router/requests")).json()["requests"]
            hours = (await c.get("/router/stats", params={"level": "hour"})).json()
            bad = await c.get("/router/stats", params={"level": "fortnight"})
            budgets = (await c.get("/router/budgets")).json()["budgets"]
        return r, capacity, logged, hours, bad, budgets
    r, capacity, logged, hours, bad, budgets = asyncio.run(go())
    assert r.status_code == 200 and capacity.status_code == 404
    row = logged[0]
    assert row["model"] == "Small" and row["tokens_in"] == 10 and row["tokens_out"] == 4 and row["loaded_fresh"]
    assert row["copy_port"] == 8221 and row["model_concurrent"] == 1 and row["cost_total"] == pytest.approx(18 / 1e6)
    assert row["prefill_ms"] == 3 and row["decode_ms"] == 8
    assert hours["rows"][0]["requests"] == 1 and bad.status_code == 400
    assert budgets[0]["name"] == "global" and budgets[0]["used_usd"] == pytest.approx(18 / 1e6, abs=1e-6)


async def _started(self, servers):
    import test_model_router as tm
    self.proc = tm.FakeProc()
    servers["started"].append(self.port)


async def _stopped(self):
    self.proc, self.state = None, "stopped"

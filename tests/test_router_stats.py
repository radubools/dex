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
                         model_concurrent=2, other_concurrent=1, model_ram_gb=41.5, model_ram_held_gb=60,
                         proxy_ram_gb=190.2, proxy_ram_held_gb=220))
    assert (row["tokens_in"], row["tokens_cached"], row["tokens_out"], row["tokens_reasoning"]) == (1000, 400, 200, 50)
    assert row["prefill_ms"] == 300 and row["decode_ms"] == 500 and row["wait_ms"] == pytest.approx(60)
    assert row["in_tps"] == pytest.approx(2000) and row["out_tps"] == pytest.approx(400)
    assert row["network_ms"] == pytest.approx(row["total_ms"] - 860, abs=1)
    assert (row["model_in_tps"], row["global_out_tps"], row["tflops"]) == (900, 100, 1.5)
    assert (row["watts"], row["gpu_util"], row["dram_gbs"]) == (120, 50, 300)
    assert (row["model_requests"], row["global_requests"]) == (1, 1)
    assert (row["model_ram_gb"], row["model_ram_held_gb"], row["proxy_ram_gb"], row["proxy_ram_held_gb"]) == \
        (41.5, 60, 190.2, 220)
    roll = rs.rollup([row])
    day = next(v for (lvl, _, m, k, st), v in roll.items() if lvl == "day" and m == "Q" and k == rs.ALL and st == rs.ALL)
    every = next(v for (lvl, _, m, k, st), v in roll.items() if lvl == "day" and m == rs.ALL and k == rs.ALL and st == rs.ALL)
    assert (day["max_ram_gb"], every["max_ram_gb"]) == (41.5, 190.2)
    assert rs.derive(every, None)["avg_ram_gb"] == 190.2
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
    assert (b["minute"].hour, b["minute"].minute, b["minute"].second) == (15, 42, 0)


# ------------------------------------------------------------------ database


@pytest.fixture
def stats_db():
    import asyncpg

    async def reset():
        try:
            c = await asyncpg.connect(DSN)
        except (OSError, asyncpg.PostgresError) as e:
            pytest.skip(f"no stats test database: {e}")
        await c.execute("DROP TABLE IF EXISTS requests, rollups, prices, budgets, api_keys CASCADE")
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
        await s.flush()
        q = ("SELECT model, api_key, bucket, requests, tokens_in, cost_total FROM rollups WHERE level = 'minute' "
             "AND status = '*' ORDER BY 1, 2, 3")
        async with s.pool.acquire() as c:
            minutes_live = [tuple(r) for r in await c.fetch(q)]
            await c.execute("DELETE FROM rollups WHERE level = 'minute'")
            rebuilt = await rs.rebuild_level(c, "minute")
            minutes_rebuilt = [tuple(r) for r in await c.fetch(q)]
        await s.stop()

        again = rs.Stats(stats_db, budgets=[{"name": "global", "usd": 1000}], read_prices=dict)
        await again.start()
        counts = (again.total, again.counts.get("Q"))
        await again.stop()
        return row, days, months, recent, n_prices, counts, minutes_live, minutes_rebuilt, rebuilt
    row, days, months, recent, n_prices, counts, minutes_live, minutes_rebuilt, rebuilt = asyncio.run(go())
    assert n_prices == 3
    assert row["model_requests"] == 4 and row["global_requests"] == 5 and row["model_budget_pct"] > row["budget_pct"]
    day = days[0]
    assert day["requests"] == 5 and day["tokens_in"] == 5000 and day["tokens_cached"] == 2000
    assert day["max_concurrent"] == 0 and day["in_tps"] == pytest.approx(2000) and day["avg_prefill_ms"] == 300
    assert months[0]["requests"] == 4 and months[0]["budget_usd"] == 10 and months[0]["budget_pct"] > 0
    assert minutes_live == minutes_rebuilt and rebuilt[0] == 5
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
    router.network_mbs = (1.5, 0.25)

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
    assert row["model_ram_held_gb"] == 60 and row["proxy_ram_held_gb"] == 60
    assert row["copy_port"] == 8221 and row["model_concurrent"] == 1 and row["cost_total"] == pytest.approx(18 / 1e6)
    assert row["prefill_ms"] == 3 and row["decode_ms"] == 8
    assert row["bytes_in"] > 20 and row["bytes_out"] == len(r.content)
    assert (row["net_in_mbs"], row["net_out_mbs"]) == (1.5, 0.25)
    assert hours["rows"][0]["bytes_out"] == len(r.content) and hours["rows"][0]["avg_net_in_mbs"] == 1.5
    assert hours["rows"][0]["requests"] == 1 and bad.status_code == 400
    assert budgets[0]["name"] == "global" and budgets[0]["used_usd"] == pytest.approx(18 / 1e6, abs=1e-6)


async def _started(self, servers):
    import test_model_router as tm
    self.proc = tm.FakeProc()
    servers["started"].append(self.port)


async def _stopped(self):
    self.proc, self.state = None, "stopped"


def test_ram_is_each_copys_process_tree_and_splash_adds_what_it_holds(monkeypatch) -> None:
    import test_model_router as tm
    servers = {"started": [], "stopped": [], "gate": None}
    monkeypatch.setattr(tm.lmp.Backend, "_start", lambda self: _started(self, servers))
    monkeypatch.setattr(tm.lmp.Backend, "stop", lambda self: _stopped(self))
    router, app = tm.make(servers, 230, [dict(tm.SMALL, splash=True), dict(tm.BIG, ram_gb=100)])
    me = os.getpid()
    # The engines are the router's children: the router's own share is counted once, without them.
    table = {100: (me, 1024 * 1024), 101: (100, 512 * 1024), 200: (me, 3 * 1024 * 1024), me: (1, 256 * 1024)}
    monkeypatch.setattr(tm.router_mod, "process_table", lambda: table)

    async def held(copy):
        return 40.0
    monkeypatch.setattr(tm.router_mod, "splash_held_gb", held)

    async def go():
        await tm.chat(app, "Small")
        await tm.chat(app, "Big")
        small, big = router.models
        small.copies[0].proc.pid, big.copies[0].proc.pid = 100, 200
        small.copies[0].state = big.copies[0].state = "awake"
        await router.read_ram()
        return small.ram_now, big.ram_now, router.proxy_ram_gb
    assert asyncio.run(go()) == (41.5, 3.0, 44.75)


def test_a_series_fills_empty_buckets_sums_the_chosen_models_and_pages_back() -> None:
    s = rs.Stats(None, budgets=[{"name": "global", "usd": 1000}])
    now = time.time()
    s.finish(trace(at=now, model="A"))
    s.finish(trace(at=now, model="B"))
    s.finish(trace(at=now - 3 * 3600, model="A"))

    async def go():
        every = await s.series("hour", None, 6)
        both = await s.series("hour", ["A", "B"], 6)
        only = await s.series("hour", ["B"], 6)
        before = await s.series("hour", None, 6, offset=1)
        minutes = await s.series("minute", None, 60)
        return every, both, only, before, minutes
    every, both, only, before, minutes = asyncio.run(go())
    assert len(minutes["rows"]) == 60 and minutes["rows"][-1]["requests"] == 2 and sum(r["requests"] for r in minutes["rows"]) == 2
    assert len(every["rows"]) == 6 and [r["requests"] for r in every["rows"]] == [0, 0, 1, 0, 0, 2]
    assert [r["requests"] for r in both["rows"]][-1] == 2 and [r["requests"] for r in only["rows"]][-1] == 1
    assert every["rows"][-1]["tokens_in"] == 2000 and every["rows"][0]["bucket"] < every["rows"][-1]["bucket"]
    assert [r["requests"] for r in before["rows"]] == [0] * 6 and before["older"] is False
    with pytest.raises(ValueError):
        asyncio.run(s.series("fortnight"))


def test_a_series_sums_the_chosen_keys_and_counts_a_models_ram_once() -> None:
    """Several API keys at once, as the Metrics page's key dropdown chooses them: their requests
    add up, while RAM is the model's whichever client asked, so it is not counted per key."""
    s = rs.Stats(None, budgets=[{"name": "global", "usd": 1000}])
    now = time.time()
    for key in ("a", "b", "c"):
        s.finish(trace(at=now, model="A", api_key=key, model_ram_gb=40.0))

    async def go():
        return (await s.series("hour", None, 2, api_key=["a", "b"]),
                await s.series("hour", ["A"], 2, api_key=["a", "b"]),
                await s.series("hour", None, 2, api_key="c"),
                await s.series("hour", None, 2))
    two, two_a, one, every = asyncio.run(go())
    assert [r["requests"] for r in (two["rows"][-1], two_a["rows"][-1], one["rows"][-1], every["rows"][-1])] == [2, 2, 1, 3]
    assert two["api_keys"] == ["a", "b"] and every["api_keys"] == ["*"]
    assert two_a["rows"][-1]["max_ram_gb"] == 40.0


def test_buckets_start_at_the_offset_in_force_then_across_daylight_saving(monkeypatch) -> None:
    """A year back from December in a zone with DST: twelve distinct months, each at local
    midnight; and the two 1:30s of a fall-back night are two hours of the same day."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        starts = [rs.buckets(datetime.fromisoformat("2026-12-06T08:00:00-08:00").timestamp())["month"]]
        for _ in range(11):
            starts.append(rs.buckets(starts[-1].timestamp() - 1)["month"])
        assert [(d.month, d.hour, d.day) for d in sorted(starts)] == [(m, 0, 1) for m in range(1, 13)]
        assert sorted(starts)[10].isoformat() == "2026-11-01T00:00:00-07:00"
        early, late = (rs.buckets(datetime.fromisoformat(f"2026-11-01T01:30:00{z}").timestamp()) for z in ("-07:00", "-08:00"))
        assert early["day"] == late["day"] and early["hour"] != late["hour"]
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def _log_traces(s) -> float:
    now = time.time()
    for i, (model, key, out, status) in enumerate([("A", "x", 100, 200), ("B", "x", 300, 499), ("A", "y", 300, 200),
                                                    ("A", "x", 200, 200)]):
        t = trace(at=now - 60 + i, model=model, api_key=key, status=status,
                  endpoint="/v1/completions" if model == "B" else "/v1/chat/completions")
        t.usage = {**t.usage, "completion_tokens": out}
        s.finish(t)
    s.finish(trace(at=now - 3 * 86400, model="A", api_key="x"))     # before the day's window
    return now


def _check_logs(s, now, start=None) -> None:
    at = lambda t: datetime.fromtimestamp(t).astimezone()  # noqa: E731

    async def go():
        if start:
            await start()
        failed = await s.logs("hour", 24, statuses=["499"])
        both = await s.logs("hour", 24, statuses=[200, "499"])
        bar = await s.logs(start=at(now - 61), end=at(now - 58.5))       # one bar's own window
        bar_ok = await s.logs(start=at(now - 61), end=at(now - 58.5), statuses=["200"])
        with pytest.raises(ValueError):
            await s.logs(start=at(now), end=at(now - 60))
        minutes = [await s.series("minute", count=5, statuses=st) for st in (None, ["499"], ["200"], ["200", "499"])]
        x_failed = await s.series("minute", count=5, api_key=["x"], statuses=["499"])
        seen = await s.statuses_seen()
        plain = await s.logs("hour", 24, endpoints=["/v1/completions"])
        chat_ok = await s.logs("hour", 24, endpoints=["/v1/chat/completions"], statuses=["200"])
        paths = await s.endpoints_seen()
        every = await s.logs("hour", 24)
        a_x = await s.logs("hour", 24, models=["A"], api_keys=["x"])
        by = await s.logs("hour", 24, sort=[("tokens_out", "desc"), ("model", "asc")], size=2)
        page2 = await s.logs("hour", 24, sort=[("tokens_out", "desc"), ("model", "asc")], size=2, page=2)
        week = await s.logs("day", 7)
        with pytest.raises(ValueError):
            await s.logs("hour", 24, sort=[("nope; drop table", "asc")])
        if start:
            await s.stop()
        return every, a_x, by, page2, week, failed, both, bar, bar_ok, minutes, x_failed, seen, plain, chat_ok, paths
    (every, a_x, by, page2, week, failed, both, bar, bar_ok, minutes, x_failed, seen,
     plain, chat_ok, paths) = asyncio.run(go())
    assert plain["total"] == 1 and plain["rows"][0]["model"] == "B" and plain["endpoints"] == ["/v1/completions"]
    assert chat_ok["total"] == 3
    assert paths == ["/v1/chat/completions", "/v1/completions"]
    assert failed["total"] == 1 and failed["rows"][0]["model"] == "B" and failed["statuses"] == [499]
    assert both["total"] == 4
    assert bar["total"] == 2 and {r["model"] for r in bar["rows"]} == {"A", "B"} and bar["end"] is not None
    assert bar_ok["total"] == 1 and bar_ok["rows"][0]["model"] == "A"
    assert [sum(r["requests"] for r in m["rows"]) for m in minutes] == [4, 1, 3, 4]
    assert [sum(r["errors"] for r in m["rows"]) for m in minutes] == [1, 1, 0, 1]
    assert minutes[1]["statuses"] == ["499"] and minutes[0]["statuses"] == []
    assert sum(r["requests"] for r in x_failed["rows"]) == 1
    assert seen == [200, 499]
    assert every["total"] == 4 and every["end"] is None and "api_key" in every["columns"]
    # Ids pointing elsewhere come as what they point at; only the request's own id stays an id.
    assert {"price", "budget", "model_budget"} <= set(every["columns"])
    assert [c for c in every["columns"] if (c.endswith("_id") and c != "task_id") or c == "id"] == ["id"]   # task_id is no key

    assert [r["tokens_out"] for r in every["rows"]] == [200, 300, 300, 100], "newest first by default"
    assert a_x["total"] == 2 and {(r["model"], r["api_key"]) for r in a_x["rows"]} == {("A", "x")}
    assert [(r["tokens_out"], r["model"]) for r in by["rows"] + page2["rows"]] == [(300, "A"), (300, "B"), (200, "A"), (100, "A")]
    assert (by["pages"], page2["page"], by["total"]) == (2, 2, 4)
    assert week["total"] == 5


def test_the_logs_are_a_window_of_requests_filtered_sorted_and_paged() -> None:
    """The Logs tab: requests in the same window as the charts, by model and key, sorted by
    several columns (the first deciding first), a page at a time; in memory."""
    s = rs.Stats(None, budgets=[{"name": "global", "usd": 1000}])
    _check_logs(s, _log_traces(s))


def test_the_logs_come_the_same_from_the_database(stats_db) -> None:
    s = rs.Stats(stats_db, budgets=[{"name": "global", "usd": 1000}], flush_s=3600, read_prices=lambda: {})
    _check_logs(s, _log_traces(s), s.start)


def test_a_logged_requests_ids_come_as_what_they_point_at(stats_db) -> None:
    """The logs give a request's price and budgets as words, not ids."""
    s = rs.Stats(stats_db, budgets=[{"name": "global", "usd": 1000}], flush_s=3600,
                 prices={"Q": ["opencode-go/flash"]}, read_prices=lambda: LISTED)

    async def go():
        await s.start()
        await s.refresh_prices()
        s.finish(trace(api_key="opencode-mba"))
        out = await s.logs("hour", 24, sort=[("price", "asc"), ("budget", "desc")])
        await s.stop()
        return out
    out = asyncio.run(go())
    row = out["rows"][0]
    assert (row["api_key"], row["budget"], row["model_budget"]) == ("opencode-mba", "global", None)
    assert row["price"].startswith("opencode-go/flash · $0.4 in, $0.04 cached, $1.6 out")


def test_a_tasks_requests_are_summed_per_model_written_or_not(stats_db) -> None:
    """Requests sent with a task id add up per task and model, those still in the buffer included;
    requests without one belong to no task."""
    s = rs.Stats(stats_db, flush_s=3600, prices={"Q": ["opencode-go/flash"]}, read_prices=lambda: LISTED)

    async def go():
        await s.start()
        await s.refresh_prices()
        s.finish(trace(task_id="t1"))
        s.finish(trace(task_id="t1", status=500, usage=None))
        s.finish(trace())
        await s.flush()
        s.finish(trace(task_id="t1"))                       # not written yet
        s.finish(trace(model="R", task_id="t2"))
        out = await s.task_usage(["t1", "t2", "t3", ""])
        nulls = await s.pool.fetchval("SELECT count(*) FROM requests WHERE task_id IS NULL")
        await s.stop()
        return out, nulls
    out, nulls = asyncio.run(go())
    assert set(out) == {"t1", "t2"} and nulls == 1
    (q,) = out["t1"]
    assert (q["model"], q["requests"], q["errors"]) == ("Q", 3, 1)
    assert (q["tokens_in"], q["tokens_out"], q["tokens_cached"]) == (2000, 400, 800)
    assert q["cost_total"] > 0 and q["prefill_ms"] > 0 and q["first_at"] <= q["last_at"]
    # The context is the latest chat request's prompt, written or buffered: 1000 from
    # t1's newest row, not the summed 2000.
    assert q["context_tokens"] == 1000
    assert [m["model"] for m in out["t2"]] == ["R"]
    assert out["t2"][0]["context_tokens"] == 1000


def test_the_context_is_the_latest_chat_requests_prompt(stats_db) -> None:
    """A task's `context_tokens` is its newest chat request's prompt size, as the server
    counted it: an older row and an embeddings request do not move it, and it survives
    the rows being written."""
    s = rs.Stats(stats_db, flush_s=3600, read_prices=dict)

    async def go():
        await s.start()
        s.finish(trace(task_id="t1"))
        await s.flush()
        s.finish(trace(task_id="t1", usage={"prompt_tokens": 2500, "completion_tokens": 10}))
        s.finish(trace(task_id="t1", endpoint="/v1/embeddings", usage={"prompt_tokens": 9000}))
        buffered = await s.task_usage(["t1"])
        await s.flush()
        written = await s.task_usage(["t1"])
        await s.stop()
        return buffered, written
    buffered, written = asyncio.run(go())
    assert buffered["t1"][0]["context_tokens"] == 2500
    assert written["t1"][0]["context_tokens"] == 2500


def test_the_keys_of_the_last_window_come_from_written_and_buffered_requests(stats_db) -> None:
    s = rs.Stats(stats_db, flush_s=3600, read_prices=dict)

    async def go():
        await s.start()
        s.finish(trace(api_key="dex-ml"))
        s.finish(trace(api_key="dex-ml", at=time.time() - 3600))      # before the window
        await s.flush()
        s.finish(trace(api_key="opencode-mba", model="R"))
        s.finish(trace(api_key="dex-ml"))
        out = await s.keys_since(300)
        await s.stop()
        return out
    assert asyncio.run(go()) == {"dex-ml": {"Q": 2}, "opencode-mba": {"R": 1}}


def test_a_task_id_header_is_optional(monkeypatch) -> None:
    import test_model_router as tm
    servers = {"started": [], "stopped": [], "gate": None}
    monkeypatch.setattr(tm.lmp.Backend, "_start", lambda self: _started(self, servers))
    monkeypatch.setattr(tm.lmp.Backend, "stop", lambda self: _stopped(self))
    router, app = tm.make(servers, 230, [tm.SMALL])

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8300") as c:
            sent = await c.post("/v1/chat/completions", json={"model": "Small", "messages": []},
                                headers={"X-Task-Id": " 42 "})
            plain = await c.post("/v1/chat/completions", json={"model": "Small", "messages": []})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8310") as c:
            tasks = (await c.get("/api/tasks", params={"ids": "42,43"})).json()
        return sent, plain, tasks
    sent, plain, tasks = asyncio.run(go())
    assert sent.status_code == plain.status_code == 200
    assert [r["task_id"] for r in router.stats.buffer] == ["42", None]
    assert list(tasks["tasks"]) == ["42"] and tasks["tasks"]["42"][0]["requests"] == 1


def test_the_cost_page_has_a_port_of_its_own(monkeypatch) -> None:
    import test_model_router as tm
    servers = {"started": [], "stopped": [], "gate": None}
    monkeypatch.setattr(tm.lmp.Backend, "_start", lambda self: _started(self, servers))
    monkeypatch.setattr(tm.lmp.Backend, "stop", lambda self: _stopped(self))
    router, app = tm.make(servers, 230, [tm.SMALL])

    async def go():
        await tm.chat(app, "Small")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8310") as c:
            page = await c.get("/")
            series = (await c.get("/api/series", params={"level": "day", "count": 3, "models": "Small"})).json()
            listed = (await c.get("/api/models")).json()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8300") as c:
            on_main = (await c.get("/router/series", params={"level": "hour"})).json()
        return page, series, listed, on_main
    page, series, listed, on_main = asyncio.run(go())
    assert page.status_code == 200 and "<title>LLM Proxy</title>" in page.text and "Metrics" in page.text
    assert series["models"] == ["Small"] and series["rows"][-1]["requests"] == 1 and len(series["rows"]) == 3
    assert listed["models"] == ["Small"] and listed["loaded"] == ["Small"]
    assert on_main["rows"][-1]["requests"] == 1


def test_a_follower_wakes_when_a_request_is_recorded_and_not_before() -> None:
    s = rs.Stats(None)

    async def go():
        start = s.version
        quiet = await s.wait_for_change(start, 0.05)           # nothing recorded: times out
        waiter = asyncio.create_task(s.wait_for_change(start, 5))
        await asyncio.sleep(0.01)
        assert not waiter.done()
        s.finish(trace())
        woke = await asyncio.wait_for(waiter, 1)
        return start, quiet, woke
    start, quiet, woke = asyncio.run(go())
    assert quiet == start and woke == start + 1


NETSTAT = """Name       Mtu   Network       Address            Ipkts Ierrs     Ibytes    Opkts Oerrs     Obytes  Coll
lo0        16384 <Link#1>                        9000     0     900000     9000     0     900000     0
en0        1500  <Link#10>   7c:d6:2c:02:67:35       10     0   5000000       20     0    1000000     0
en0        1500  10/24         10.0.0.132            10     -   5000000       20     -    1000000     -
en1        1500  <Link#11>   7c:d6:2c:02:67:36        1     0    1000000        2     0     500000     0
utun4      1280  <Link#30>                          5     0    7777777        5     0    7777777     0
"""


def test_the_macs_network_speed_counts_ethernet_and_wifi_once(monkeypatch) -> None:
    import subprocess
    import test_model_router as tm
    listing = {"out": NETSTAT}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, listing["out"], ""))
    assert tm.router_mod.network_bytes() == (6_000_000, 1_500_000)      # en0 and en1 link rows only
    router, _ = tm.make({"started": [], "stopped": [], "gate": None}, 230, [tm.SMALL])
    clock = {"t": 1000.0}
    monkeypatch.setattr(tm.router_mod.time, "time", lambda: clock["t"])

    async def go():
        await router.read_network()
        first = router.network_mbs
        clock["t"] += 2
        listing["out"] = NETSTAT.replace("5000000", "9000000").replace(" 1000000     0", " 2000000     0", 1)
        await router.read_network()
        return first, router.network_mbs
    first, then = asyncio.run(go())
    assert first is None and then == (2.0, 0.5)


BENCH = [
    {"model": "Q", "step": "load+first", "seconds": 64.0, "status": 200},
    {"model": "Q", "concurrency": 2, "requests": 4, "ok": 4, "wall_s": 9.0, "agg_out_tps": 460.0, "per_req_tps": 247.0,
     "ttft_s": 0.01, "out_tokens": 4096},
    {"model": "Q", "concurrency": 1, "requests": 2, "ok": 2, "wall_s": 3.3, "agg_out_tps": 309.0, "per_req_tps": 311.0,
     "ttft_s": 0.0, "out_tokens": 1024},
    {"model": "E", "inputs": 128, "rep": 0, "status": 200, "vectors": 128, "wall_s": 0.6, "tokens": 24192,
     "tok_per_s": 40501, "inputs_per_s": 214},
    {"model": "F", "error": "ConnectError()"},
    {"done": True},
]


def test_a_benchmark_run_is_saved_once_and_the_latest_run_is_each_models_card(stats_db) -> None:
    async def go():
        s = rs.Stats(stats_db, read_prices=dict)
        await s.start()
        async with s.pool.acquire() as c:
            first = await rs.save_benchmark(c, "old", [dict(BENCH[2], agg_out_tps=100.0)], at=1_700_000_000)
            saved = await rs.save_benchmark(c, "new", BENCH, at=1_760_000_000)
            again = await rs.save_benchmark(c, "new", BENCH, at=1_760_000_000)     # an import run twice
        got = await s.benchmarks()
        s.finish(trace(model="Q"))
        await s.flush()
        totals = await s.totals()
        await s.stop()
        return first, saved, again, got, totals
    first, saved, again, got, totals = asyncio.run(go())
    assert (first, saved, again) == (1, 5, 5)                  # the end marker is not a result
    q = got["Q"]
    assert q["run"] == "new" and q["runs"] == 2 and q["load_s"] == 64.0
    assert [r["concurrency"] for r in q["chat"]] == [1, 2] and q["chat"][0]["agg_out_tps"] == 309.0
    assert got["E"]["embed"][0]["tok_per_s"] == 40501 and got["F"]["errors"] == ["ConnectError()"]
    assert totals["Q"]["requests"] == 1 and totals["Q"]["tokens_out"] == 200


def test_each_model_has_a_card_with_its_catalog_entry(monkeypatch, tmp_path) -> None:
    import test_model_router as tm
    servers = {"started": [], "stopped": [], "gate": None}
    monkeypatch.setattr(tm.lmp.Backend, "_start", lambda self: _started(self, servers))
    monkeypatch.setattr(tm.lmp.Backend, "stop", lambda self: _stopped(self))
    router, app = tm.make(servers, 230, [tm.SMALL, tm.BIG])
    catalog = tmp_path / "local-models.json"
    catalog.write_text(json.dumps([{"id": "small-q8", "served": "Small", "name": "Local Small", "context": 200000,
                                    "output": 16384, "released": "2026-11-17", "moe": True}]))
    router.config.catalog = str(catalog)

    async def bench():
        return {"Small": {"run": "r", "at": "2026-12-05T14:00:00-08:00", "runs": 1, "load_s": 2.0,
                          "chat": [{"concurrency": 1}], "embed": [], "errors": []}}
    monkeypatch.setattr(router.stats, "benchmarks", bench)

    async def go():
        await tm.chat(app, "Small")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8310") as c:
            return (await c.get("/api/cards")).json()
    cards = {m["name"]: m for m in asyncio.run(go())["models"]}
    small, big = cards["Small"], cards["Big"]
    assert small["catalog"]["released"] == "2026-11-17" and small["loaded"] == 1 and small["totals"]["requests"] == 1
    assert small["benchmark"]["load_s"] == 2.0 and small["engine"] == "llama.cpp"
    assert big["catalog"] is None and big["benchmark"] is None and big["loaded"] == 0


def test_prefill_lines_are_their_own_phase() -> None:
    at = datetime(2026, 12, 6, 9).astimezone()
    rows = [{"model": "Q", "run": "r", "at": at, "kind": rs.bench_kind(d), "data": d} for d in (
        {"step": "load+first", "seconds": 70.0, "load_s": 64.2, "first_reply_s": 5.8},
        {"prefill": 32000, "concurrency": 1, "prefill_tps": 2100.0},
        {"prefill": 8000, "concurrency": 4, "agg_prefill_tps": 5000.0},
        {"prefill": 8000, "concurrency": 1, "prefill_tps": 2600.0},
        {"concurrency": 1, "agg_out_tps": 300.0, "decode_tps": 310.0},
    )]
    q = rs.bench_runs(rows)["Q"]
    assert [(r["prefill"], r["concurrency"]) for r in q["prefill"]] == [(8000, 1), (8000, 4), (32000, 1)]
    assert q["load"]["load_s"] == 64.2 and q["load_s"] == 70.0 and q["chat"][0]["decode_tps"] == 310.0


def test_long_jobs_are_their_own_phase() -> None:
    at = datetime(2026, 12, 6, 9).astimezone()
    lines = [{"job": "100k in, 10k out", "prompt_target": 100000, "total_s": 300.0},
             {"job": "1k in, 1k out", "prompt_target": 1000, "total_s": 9.0}]
    q = rs.bench_runs([{"model": "Q", "run": "r", "at": at, "kind": rs.bench_kind(d), "data": d} for d in lines])["Q"]
    assert [j["prompt_target"] for j in q["jobs"]] == [1000, 100000] and q["errors"] == []


def test_dataset_jobs_sort_by_bucket_then_concurrency() -> None:
    at = datetime(2026, 12, 6, 9).astimezone()
    lines = [{"job": b, "concurrency": n, "dataset": "d", "effort": "low"}
             for b in ("large", "small", "medium") for n in (16, 1, 8, 2)]
    q = rs.bench_runs([{"model": "Q", "run": "r", "at": at, "kind": rs.bench_kind(d), "data": d} for d in lines])["Q"]
    assert [(j["job"], j["concurrency"]) for j in q["jobs"]] == [
        (b, n) for b in ("small", "medium", "large") for n in (1, 2, 8, 16)]
    assert q["chat"] == []


def test_a_single_token_reply_has_no_decode_speed() -> None:
    s = rs.Stats(None)
    one = trace(usage={"prompt_tokens": 8000, "completion_tokens": 1},
                metrics={"prefill": {"tokens": 8000}, "request_latency": {"ttft_ms": 2000, "first_token_to_done_ms": 0.02}})
    row = s.finish(one)
    assert row["out_tps"] is None and row["in_tps"] == pytest.approx(4000)
    at = datetime(2026, 12, 6, 9).astimezone()
    rows = [{**row, "at": at, "status": 200, "loaded_fresh": False, "model_concurrent": 1, "other_concurrent": 0}]
    minute = next(v for (lvl, _, m, k, st), v in rs.rollup(rows).items()
                  if lvl == "minute" and m == "Q" and k == rs.ALL and st == rs.ALL)
    assert minute["decode_tokens"] == 0


def test_requests_are_counted_by_api_key_as_well_as_for_all(stats_db) -> None:
    import asyncpg

    async def go():
        # A rollups table from before keys: its primary key gains the key, its rows are all keys'.
        c = await asyncpg.connect(stats_db)
        await c.execute(rs.SCHEMA)
        await c.execute("ALTER TABLE rollups DROP CONSTRAINT rollups_pkey, DROP COLUMN api_key, "
                        "ADD PRIMARY KEY (level, bucket, model)")
        await c.execute("ALTER TABLE requests DROP COLUMN api_key_id")
        await c.close()
        s = rs.Stats(stats_db, flush_s=3600, read_prices=dict)
        await s.start()
        s.finish(trace(api_key="dex-studio-ml"))
        s.finish(trace(api_key="dex-studio-ml"))
        s.finish(trace())                                    # sent no key: "local"
        s.finish(trace(model="F", api_key="opencode-studio"))
        await s.flush()
        out = (await s.aggregates("day"), await s.aggregates("day", api_key="dex-studio-ml"),
               await s.aggregates("day", "Q", api_key="local"), await s.keys_seen(),
               await s.recent(10, api_key="opencode-studio"),
               await s.series("day", ["Q", "F"], count=1, api_key="dex-studio-ml"), await s.totals(),
               await s.pool.fetchval("SELECT count(*) FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid "
                                     "AND a.attnum = ANY(i.indkey) WHERE i.indrelid = 'rollups'::regclass AND i.indisprimary"))
        await s.stop()
        return out
    every, ml, local, keys, oc, series, totals, pk = asyncio.run(go())
    assert every[0]["requests"] == 4 and ml[0]["requests"] == 2 and local[0]["requests"] == 1
    assert keys == ["dex-studio-ml", "local", "opencode-studio"]
    assert [r["model"] for r in oc] == ["F"] and oc[0]["api_key"] == "opencode-studio"
    assert series["rows"][-1]["requests"] == 2 and series["api_key"] == "dex-studio-ml"
    assert totals["Q"]["requests"] == 3 and totals["F"]["requests"] == 1      # not counted once per key too
    assert pk == 5


def test_each_request_points_at_its_key_in_api_keys(stats_db) -> None:
    import asyncpg

    async def go():
        s = rs.Stats(stats_db, flush_s=3600, read_prices=dict)
        await s.start()
        s.finish(trace(api_key="benchmark"))
        await s.flush()
        s.finish(trace(api_key="benchmark"))
        s.finish(trace())
        await s.flush()
        await s.stop()
        c = await asyncpg.connect(stats_db)
        keys = [tuple(r) for r in await c.fetch("SELECT name, count(*) FROM requests r JOIN api_keys k ON k.id = "
                                                 "r.api_key_id GROUP BY name ORDER BY name")]
        n_keys = await c.fetchval("SELECT count(*) FROM api_keys")
        await c.execute("DELETE FROM rollups")
        await rs.rebuild_level(c, "day")
        by_key = {r["api_key"]: r["requests"] for r in await c.fetch(
            "SELECT api_key, requests FROM rollups WHERE model = '*' AND status = '*'")}
        await c.close()
        return keys, n_keys, by_key
    keys, n_keys, by_key = asyncio.run(go())
    assert keys == [("benchmark", 2), ("local", 1)] and n_keys == 2
    assert by_key == {"*": 3, "benchmark": 2, "local": 1}         # rebuilt from the requests' keys



def test_a_series_splits_each_bucket_by_model_and_by_key() -> None:
    """The Metrics page's Models and API keys charts: requests per model (of the chosen keys)
    and per key (of the chosen models), in each bucket."""
    s = rs.Stats(None, budgets=[{"name": "global", "usd": 1000}])
    now = time.time()
    for model, key in (("A", "a"), ("A", "a"), ("A", "b"), ("B", "b")):
        s.finish(trace(at=now, model=model, api_key=key))
    s.finish(trace(at=now - 3 * 3600, model="B", api_key="a"))

    async def go():
        return (await s.series("hour", None, 6), await s.series("hour", ["A"], 6),
                await s.series("hour", None, 6, api_key=["b"]))
    every, only_a, key_b = asyncio.run(go())
    assert every["rows"][-1]["by_model"] == {"A": 3, "B": 1}
    assert every["rows"][-1]["by_key"] == {"a": 2, "b": 2}
    assert every["rows"][-4]["by_model"] == {"B": 1} and every["rows"][-4]["by_key"] == {"a": 1}
    assert every["rows"][0]["by_model"] == {} and every["rows"][0]["by_key"] == {}
    assert only_a["rows"][-1]["by_model"] == {"A": 3} and only_a["rows"][-1]["by_key"] == {"a": 2, "b": 1}
    assert key_b["rows"][-1]["by_model"] == {"A": 1, "B": 1} and key_b["rows"][-1]["by_key"] == {"b": 2}


def test_the_model_and_key_split_reads_the_same_from_postgres(stats_db) -> None:
    async def go():
        s = rs.Stats(stats_db, budgets=[{"name": "global", "usd": 1000}], flush_s=3600, read_prices=lambda: {})
        await s.start()
        now = time.time()
        for model, key in (("A", "a"), ("A", "a"), ("A", "b"), ("B", "b")):
            s.finish(trace(at=now, model=model, api_key=key))
        try:
            return (await s.series("hour", None, 2), await s.series("hour", ["A", "B"], 2, api_key=["a"]))
        finally:
            await s.stop()
    every, chosen = asyncio.run(go())
    assert every["rows"][-1]["by_model"] == {"A": 3, "B": 1}
    assert every["rows"][-1]["by_key"] == {"a": 2, "b": 2}
    assert chosen["rows"][-1]["by_model"] == {"A": 2} and chosen["rows"][-1]["by_key"] == {"a": 2}

"""scripts/model_router.py: one proxy for every local model, within a memory budget."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("model_router", SCRIPTS / "model_router.py")
router_mod = importlib.util.module_from_spec(spec)
sys.modules["model_router"] = router_mod   # dataclasses look their module up
spec.loader.exec_module(router_mod)
lmp = router_mod.lmp


class FakeProc:
    returncode = None
    pid = -1


@pytest.fixture
def servers(monkeypatch):
    """Copies that start and stop at once and answer from a fake server; what started and stopped."""
    log = {"started": [], "stopped": [], "gate": None}

    async def start(self):
        self.proc = FakeProc()
        log["started"].append(self.port)

    async def stop(self):
        if self.proc is not None:
            log["stopped"].append(self.port)
        self.proc, self.state = None, "stopped"

    monkeypatch.setattr(lmp.Backend, "_start", start)
    monkeypatch.setattr(lmp.Backend, "stop", stop)
    return log


def upstream(log, port):
    async def chat(request: Request):
        body = json.loads(await request.body() or b"{}")
        if log["gate"] is not None:
            await log["gate"].wait()
        return JSONResponse({"choices": [{"message": {"content": "hi"}}], "port": port, "model": body.get("model"),
                             "usage": {"prompt_tokens": 10, "completion_tokens": 4},
                             "timings": {"prompt_ms": 3, "predicted_ms": 8}})

    async def embed(request: Request):
        inputs = json.loads(await request.body())["input"]
        await asyncio.sleep(0.05)            # still in flight when the next part arrives
        return JSONResponse({"object": "list", "model": "e", "usage": {"prompt_tokens": len(inputs)},
                             "data": [{"index": i, "embedding": [port, t]} for i, t in enumerate(inputs)]})
    return Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"]),
                             Route("/v1/embeddings", embed, methods=["POST"])])


def make(servers, budget, models, evict=False):
    specs = [router_mod.ModelSpec(serve="true", **m) for m in models]
    router = router_mod.Router(router_mod.Config(budget_gb=budget, listen=8300, models=specs, evict=evict))
    for m in router.models:
        for c in m.copies:
            c.url = "http://upstream"
            c.http = httpx.AsyncClient(transport=httpx.ASGITransport(upstream(servers, c.port)), timeout=10)
    return router, router_mod.app_for(router, power_every=0)


BIG = dict(name="Big", port=8190, backend_port=8191, ram_gb=190)
MID = dict(name="Mid", port=8200, backend_port=8201, ram_gb=95, copies=2, scale_at=1, aliases=["mid-alias"])
SMALL = dict(name="Small", port=8220, backend_port=8221, ram_gb=60)


async def chat(app, model, port=8300, wait=None):
    headers = {"x-capacity-wait": str(wait)} if wait is not None else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=f"http://127.0.0.1:{port}") as c:
        return await c.post("/v1/chat/completions", json={"model": model, "messages": []}, headers=headers)


def test_models_that_fit_load_side_by_side(servers):
    router, app = make(servers, 230, [BIG, MID, SMALL])

    async def go():
        assert (await chat(app, "Small")).json()["port"] == 8221
        assert (await chat(app, "mid-alias")).json()["port"] == 8201   # by alias, any case
        return router.in_use_gb()
    assert asyncio.run(go()) == 155
    assert servers["started"] == [8221, 8201] and servers["stopped"] == []


def test_by_default_nothing_is_unloaded_and_the_list_says_what_can_load(servers):
    router, app = make(servers, 230, [BIG, MID, SMALL])

    async def go():
        await chat(app, "Mid")               # 95
        await chat(app, "Small")             # 155: both idle now
        r = await chat(app, "Big")           # 190 would need them gone
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8300") as c:
            listed = (await c.get("/v1/models")).json()
        return r, listed
    r, listed = asyncio.run(go())
    assert r.status_code == 503 and servers["stopped"] == [] and router.in_use_gb() == 155
    assert r.json()["error"]["can_load_now"] == []
    by = {m["id"]: m for m in listed["data"]}
    assert listed["free_gb"] == 75
    assert (by["Big"]["loaded"], by["Big"]["can_load"]) == (False, False)
    assert by["Mid"]["accepting"] and by["Mid"]["can_load"] and by["mid-alias"]["root"] == "Mid"
    assert by["Small"]["ram_gb"] == 60 and by["Small"]["loaded"]


def test_idle_models_are_unloaded_least_recent_first_to_make_room(servers):
    router, app = make(servers, 230, [BIG, MID, SMALL], evict=True)

    async def go():
        await chat(app, "Mid")
        await chat(app, "Small")
        r = await chat(app, "Big")          # 190 GB: both idle ones have to go
        return r.status_code, router.in_use_gb()
    assert asyncio.run(go()) == (200, 190)
    assert servers["stopped"] == [8201, 8221]  # Mid was used first, so it went first


def test_only_as_much_as_needed_is_unloaded(servers):
    router, app = make(servers, 230, [BIG, MID, SMALL, dict(name="Tiny", port=8210, backend_port=8211, ram_gb=20)],
                       evict=True)

    async def go():
        await chat(app, "Mid")               # 95
        await chat(app, "Small")             # 155
        await chat(app, "Tiny")              # 175
        await chat(app, "Mid", port=8200)    # Mid used again: now the most recent
        r = await chat(app, "Small")         # still loaded: nothing changes
        return r.status_code
    assert asyncio.run(go()) == 200
    assert servers["stopped"] == []


def test_a_busy_model_is_never_unloaded_and_the_error_says_what_can_take_requests(servers):
    router, app = make(servers, 230, [BIG, SMALL])
    servers["gate"] = asyncio.Event()

    async def go():
        busy = asyncio.create_task(chat(app, "Small"))
        while not router.models[1].active:
            await asyncio.sleep(0.01)
        r = await chat(app, "Big")
        servers["gate"].set()
        await busy
        return r
    r = asyncio.run(go())
    assert r.status_code == 503 and r.headers["retry-after"] == "30"
    err = r.json()["error"]
    assert err["type"] == "capacity_exceeded" and err["needed_gb"] == 190 and err["in_use_gb"] == 60
    assert [a["model"] for a in err["available_models"]] == ["Small"]
    assert "Small (1 in flight, 60 GB)" in err["message"] and "Loaded and taking requests now: Small" in err["message"]
    assert servers["stopped"] == []


def test_a_request_may_wait_for_room(servers):
    router, app = make(servers, 230, [BIG, SMALL], evict=True)
    servers["gate"] = asyncio.Event()

    async def go():
        busy = asyncio.create_task(chat(app, "Small"))
        while not router.models[1].active:
            await asyncio.sleep(0.01)
        waiting = asyncio.create_task(chat(app, "Big", wait=30))
        await asyncio.sleep(0.2)
        assert not waiting.done()           # Small is busy: Big waits rather than fails
        servers["gate"].set()               # Small finishes, goes idle, is unloaded for Big
        return await busy, await waiting
    small, big = asyncio.run(go())
    assert small.status_code == 200 and big.status_code == 200 and big.json()["port"] == 8191
    assert servers["stopped"] == [8221]


def test_traffic_loads_another_copy_and_without_room_shares_the_loaded_one(servers):
    router, app = make(servers, 230, [MID, SMALL])
    servers["gate"] = asyncio.Event()

    async def two(budget):
        router.budget = budget
        first = asyncio.create_task(chat(app, "Mid"))
        while not router.models[0].active:
            await asyncio.sleep(0.01)
        second = asyncio.create_task(chat(app, "Mid"))   # the first copy is full (scale_at 1)
        await asyncio.sleep(0.1)
        servers["gate"].set()
        return [(await t).json()["port"] for t in (first, second)]

    assert asyncio.run(two(230)) == [8201, 8202]       # room: a second copy
    asyncio.run(router.stop_all())
    servers["gate"] = asyncio.Event()
    assert asyncio.run(two(150)) == [8201, 8201]       # no room for 95 more: both on the first


def test_a_model_port_serves_its_model_and_the_main_port_routes_by_name(servers):
    router, app = make(servers, 230, [BIG, SMALL])

    async def go():
        pinned = await chat(app, "anything", port=8220)
        named = await chat(app, "nope")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8220") as c:
            one = (await c.get("/v1/models")).json()["data"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8300") as c:
            every = (await c.get("/v1/models")).json()["data"]
            status = (await c.get("/router/status")).json()
        return pinned, named, one, every, status
    pinned, named, one, every, status = asyncio.run(go())
    assert pinned.json()["port"] == 8221
    assert named.status_code == 404 and named.json()["error"]["type"] == "model_not_found"
    assert [m["id"] for m in one] == ["Small"] and one[0]["loaded"] is True
    assert [m["id"] for m in every] == ["Big", "Small"]
    assert status["in_use_gb"] == 60 and status["budget_gb"] == 230
    assert [c["state"] for c in status["models"][1]["copies"]] == ["awake"]


def test_one_model_on_several_ports_answers_to_each_name_and_the_engine_gets_its_own(servers):
    ink = dict(name="inkling-2-mini", port=8140, extra_ports=[8150], backend_port=8141, ram_gb=40,
               aliases=["inkling-2-mini-mtplx"])
    router, app = make(servers, 230, [ink, SMALL])

    async def go():
        old = await chat(app, "inkling-2-mini-mtplx", port=8150)
        named = await chat(app, "inkling-2-mini-mtplx")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8150") as c:
            listed = (await c.get("/v1/models")).json()["data"]
        return old, named, listed
    old, named, listed = asyncio.run(go())
    assert old.json()["port"] == named.json()["port"] == 8141
    assert old.json()["model"] == named.json()["model"] == "inkling-2-mini"
    assert [m["id"] for m in listed] == ["inkling-2-mini", "inkling-2-mini-mtplx"]
    assert servers["started"] == [8141] and router.in_use_gb() == 40


def test_an_idle_copy_is_unloaded_after_its_time_and_a_splash_one_gets_its_budget(servers):
    router, app = make(servers, 230, [dict(SMALL, stop_after=60, splash=True)])

    async def go():
        await chat(app, "Small")
        copy = router.models[0].copies[0]
        await router.sweep()
        assert copy.loaded                   # used just now
        copy.last -= 61
        await router.sweep()
        return copy
    copy = asyncio.run(go())
    assert not copy.loaded and router.in_use_gb() == 0 and servers["stopped"] == [8221]
    assert copy.extra_env["MAXMEM"] == "60G"


def test_an_embeddings_batch_spreads_over_copies_through_the_ledger(servers):
    router, app = make(servers, 10, [dict(name="bge-m3", port=8210, backend_port=8211, ram_gb=2, copies=4,
                                          scale_at=2, split_inputs=4)])

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8210") as c:
            return await c.post("/v1/embeddings", json={"input": [f"t{i}" for i in range(20)]})
    r = asyncio.run(go())
    d = r.json()
    assert [x["embedding"][1] for x in d["data"]] == [f"t{i}" for i in range(20)]
    assert router.in_use_gb() <= 10 and len(servers["started"]) >= 2


def test_the_config_must_give_every_model_its_own_ports_and_fit_the_budget(tmp_path):
    p = tmp_path / "router.json"
    p.write_text(json.dumps({"budget_gb": 230, "models": [
        {"name": "A", "serve": "x", "port": 8190, "backend_port": 8191, "ram_gb": 10},
        {"name": "B", "serve": "x", "port": 8190, "backend_port": 8201, "ram_gb": 10}]}))
    with pytest.raises(ValueError, match="own port"):
        router_mod.Config.load(str(p))
    p.write_text(json.dumps({"budget_gb": 230, "models": [
        {"name": "A", "serve": "x", "port": 8190, "backend_port": 8191, "ram_gb": 10},
        {"name": "B", "serve": "x", "port": 8200, "extra_ports": [8190], "backend_port": 8201, "ram_gb": 10}]}))
    with pytest.raises(ValueError, match="own port"):
        router_mod.Config.load(str(p))
    p.write_text(json.dumps({"budget_gb": 230, "models": [
        {"name": "A", "serve": "x", "port": 8190, "backend_port": 8191, "ram_gb": 300}]}))
    with pytest.raises(ValueError, match="more than"):
        router_mod.Config.load(str(p))
    p.write_text(json.dumps({"budget_gb": 230, "models": [
        {"name": "A", "serve": "x", "port": 8190, "backend_port": 8191, "ram_gb": 10, "ramgb": 3}]}))
    with pytest.raises(ValueError, match="unknown keys"):
        router_mod.Config.load(str(p))


def test_with_eviction_idle_models_count_as_room_and_busy_ones_do_not(servers):
    router, app = make(servers, 230, [BIG, MID, SMALL], evict=True)

    async def listed():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8300") as c:
            return {m["id"]: m for m in (await c.get("/v1/models")).json()["data"]}

    async def go():
        await chat(app, "Mid")
        await chat(app, "Small")                      # 155 of 230 held, both idle
        idle = await listed()
        servers["gate"] = asyncio.Event()             # replies wait from here on
        busy = asyncio.create_task(chat(app, "Small"))
        while not router.models[2].active:
            await asyncio.sleep(0.01)
        held = await listed()                         # Small busy: 75 free + Mid's 95 idle = 170 < 190
        servers["gate"].set()
        await busy
        return idle, held
    idle, held = asyncio.run(go())
    assert idle["Big"]["can_load"] is True
    assert held["Big"]["can_load"] is False


def test_ports_listen_on_ipv4_and_ipv6_loopback() -> None:
    import socket as so
    probe = so.socket(); probe.bind(("127.0.0.1", 0)); port = probe.getsockname()[1]; probe.close()
    socks = router_mod.sockets([port])
    try:
        assert ("127.0.0.1", port) in [s.getsockname()[:2] for s in socks]
        if any(s.family == so.AF_INET6 for s in socks):
            assert ("::1", port) in [s.getsockname()[:2] for s in socks]
    finally:
        for s in socks:
            s.close()


def test_each_request_is_logged_with_the_key_its_client_sent(servers):
    router, app = make(servers, 230, [SMALL])

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8300") as c:
            for headers in ({"authorization": "Bearer dex-studio-ml"}, {"x-api-key": "opencode-studio"}, {}):
                await c.post("/v1/chat/completions", json={"model": "Small", "messages": []}, headers=headers)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8310") as c:
            keys = (await c.get("/api/models")).json()["api_keys"]
            mine = (await c.get("/api/requests", params={"api_key": "dex-studio-ml"})).json()["requests"]
        return keys, mine
    keys, mine = asyncio.run(go())
    assert sorted(keys) == ["dex-studio-ml", "local", "opencode-studio"]
    assert [r["api_key"] for r in mine] == ["dex-studio-ml"]
    assert router.in_flight == {}, "a logged request is no longer active"


def test_the_summary_names_the_keys_with_requests_in_flight(servers):
    """The header's key pills: each client answered now, most requests first; a request left
    unlogged too long stops counting."""
    router, _ = make(servers, 230, [SMALL])
    for i, (key, age) in enumerate([("opencode-mba", 5), ("dex-studio-ml", 1), ("opencode-mba", 60),
                                    ("benchmark", router_mod.IN_FLIGHT_MAX_S + 10)]):
        router.in_flight[i] = router_mod.rs.Trace(model="Small", endpoint="/v1/chat/completions", t0=0.0,
                                       api_key=key, at=time.time() - age)
    assert router.now()["keys"] == [{"key": "opencode-mba", "running": 2}, {"key": "dex-studio-ml", "running": 1}]
    assert len(router.in_flight) == 3


def test_the_summary_is_what_runs_now_and_reads_zero_when_nothing_does(servers, monkeypatch):
    router, app = make(servers, 230, [SMALL, BIG])
    monkeypatch.setattr(router_mod, "system_memory", lambda: {"used_gb": 179.0, "total_gb": 512.0})

    async def summary():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8310") as c:
            return (await c.get("/api/summary")).json()
    idle = asyncio.run(summary())
    router.machine_latest = {"watts": {"system_w": 130.1}, "dram": {"total": {"avg_gbs": 196.0}}}
    small, big = router.models
    for m, r in ((small, {"in_tps": 3000.0, "out_tps": 40.0, "tflops": 12.0}),
                 (big, {"in_tps": 500.0, "out_tps": 20.0, "tflops": 3.5})):
        m.copies[0].proc, m.copies[0].state, m.copies[0].held = FakeProc(), "awake", True
        m.history.append((time.time(), r))
    small.copies[0].active, small.copies[0].waiting, big.copies[0].active = 2, 1, 1
    big.history.append((time.time() - 10, {"in_tps": 1.0, "out_tps": 1.0, "tflops": 1.0}))  # stale: not now
    big.history.rotate(1)
    busy = asyncio.run(summary())
    assert idle == {"running": 0, "waiting": 0, "keys": [], "exclusive": {"keys": [], "since": None}, "in_tps": 0, "out_tps": 0, "tflops": 0,
                    "memory_gb": 179.0, "memory_total_gb": 512.0, "watts": None, "dram_gbs": None}
    assert (busy["watts"], busy["dram_gbs"]) == (130.1, 196.0)
    assert busy["running"] == 3 and busy["waiting"] == 1
    assert (busy["in_tps"], busy["out_tps"], busy["tflops"]) == (3500, 60, 15.5)


def test_each_card_names_its_maker_and_the_page_serves_only_listed_logos(servers):
    router, app = make(servers, 230, [dict(SMALL, name="Qwen4-35B-A3B-Q8_0"), dict(BIG, name="Mystery-1")])

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8310") as c:
            cards = (await c.get("/api/cards")).json()["models"]
            logo = await c.get("/" + cards[0]["maker"]["logo"])
            other = await c.get("/logos/makers.json")
            sneaky = await c.get("/logos/..%2Frouter_ui.html")
        return cards, logo, other, sneaky
    cards, logo, other, sneaky = asyncio.run(go())
    assert cards[0]["maker"]["org"] == "Qwen" and cards[1]["maker"] is None
    assert logo.status_code == 200 and logo.headers["content-type"] == "image/webp" and logo.content[:4] == b"RIFF"
    assert other.status_code == 404 and sneaky.status_code == 404


# ------------------------------------------------------------- exclusive access

async def as_key(app, key, model="Mid", path="/v1/chat/completions", wait=None, method="POST", port=8300):
    headers = {**({"authorization": f"Bearer {key}"} if key else {}),
               **({"x-capacity-wait": str(wait)} if wait is not None else {})}
    body = {"model": model, "input": ["a", "b"]} if path.endswith("embeddings") else {"model": model, "messages": []}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=f"http://127.0.0.1:{port}") as c:
        return await c.request(method, path, json=body, headers=headers)


async def set_keys(app, keys, port=8300, path="/router/exclusive"):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=f"http://127.0.0.1:{port}") as c:
        return await c.post(path, json={"keys": keys})


def test_exclusive_keys_are_served_and_every_other_is_asked_to_try_later(servers):
    from dex.usage import is_usage_limit_error
    router, app = make(servers, 230, [MID, dict(name="Emb", port=8220, backend_port=8221, ram_gb=5, split_inputs=1)])

    async def go():
        assert (await set_keys(app, ["a", "b", "a"])).json()["keys"] == ["a", "b"]
        assert [(await as_key(app, k)).status_code for k in ("a", "b")] == [200, 200]
        refused = [await as_key(app, "c"), await as_key(app, None), await as_key(app, "c", port=8200),
                   await as_key(app, "c", "Emb", "/v1/embeddings"), await as_key(app, "c", path="/v1/x", method="PUT")]
        assert (await as_key(app, "a", "Emb", "/v1/embeddings")).status_code == 200
        assert (await set_keys(app, [])).json() == {"keys": [], "since": None}
        assert (await as_key(app, "c")).status_code == 200
        return refused
    for r in asyncio.run(go()):
        assert r.status_code == 503 and r.headers["retry-after"] == "60"
        assert r.json()["error"]["code"] == "exclusive_access" and "try again later" in r.json()["error"]["message"]
        assert not is_usage_limit_error(r.text)      # dex would hold every OpenCode task for an hour
    rows = [r for r in router.stats.buffer if r["error"] == "exclusive_access"]
    assert len(rows) == 4 and {r["api_key"] for r in rows} == {"c", "local"} and not router.in_flight


def test_a_refused_key_loads_nothing(servers):
    router, app = make(servers, 230, [MID])

    async def go():
        await set_keys(app, ["a"])
        return (await as_key(app, "c", wait=600)).status_code
    assert asyncio.run(go()) == 503
    assert servers["started"] == [] and router.in_use_gb() == 0


def test_a_running_request_finishes_and_one_queued_for_a_slot_is_refused(servers):
    router, app = make(servers, 230, [dict(SMALL, per_replica=1)])

    async def go():
        servers["gate"] = asyncio.Event()
        running = asyncio.create_task(as_key(app, "c", "Small"))
        await asyncio.sleep(0.05)
        queued = asyncio.create_task(as_key(app, "c", "Small"))
        await asyncio.sleep(0.05)
        await set_keys(app, ["a"])
        mine = asyncio.create_task(as_key(app, "a", "Small"))
        await asyncio.sleep(0.05)
        servers["gate"].set()
        return [r.status_code for r in await asyncio.wait_for(asyncio.gather(running, queued, mine), 5)]
    assert asyncio.run(go()) == [200, 503, 200]
    assert all(c.active == c.waiting == 0 for m in router.models for c in m.copies) and not router.in_flight


def test_a_request_waiting_for_room_is_refused_at_once_when_exclusive_access_begins(servers):
    router, app = make(servers, 230, [BIG, SMALL])

    async def go():
        servers["gate"] = asyncio.Event()
        running = asyncio.create_task(as_key(app, "a", "Big"))
        await asyncio.sleep(0.05)
        waiting = asyncio.create_task(as_key(app, "c", "Small", wait=600))
        await asyncio.sleep(0.05)
        await set_keys(app, ["a"])
        refused = (await asyncio.wait_for(waiting, 1)).status_code
        servers["gate"].set()
        return refused, (await running).status_code
    assert asyncio.run(go()) == (503, 200)
    assert servers["started"] == [8191]


def test_exclusive_access_survives_a_restart_and_is_set_from_the_page_as_json_only(servers, tmp_path):
    config = router_mod.Config(budget_gb=230, listen=8300, models=[router_mod.ModelSpec(serve="true", **MID)],
                               exclusive_file=str(tmp_path / "router-exclusive.json"))
    router = router_mod.Router(config)
    app = router_mod.app_for(router, power_every=0)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url=f"http://127.0.0.1:{router.ui_port}") as c:
            assert (await c.post("/api/exclusive", content='{"keys": ["evil"]}',
                                 headers={"content-type": "text/plain"})).status_code == 415
            for bad in ({}, {"keys": "a"}, {"keys": [1]}, {"keys": [" "]}, []):
                assert (await c.post("/api/exclusive", json=bad)).status_code == 400
            assert router.exclusive == []
            assert (await c.post("/api/exclusive", json={"keys": ["a"]})).status_code == 200
            assert (await c.get("/api/exclusive")).json()["keys"] == ["a"]
            assert (await c.get("/api/summary")).json()["exclusive"]["keys"] == ["a"]
    asyncio.run(go())
    again = router_mod.Router(config)
    assert again.exclusive == ["a"] and again.exclusive_since == router.exclusive_since
    again.set_exclusive([])
    assert router_mod.Router(config).exclusive == []

"""The start/stop iMessages: a key starts or stops only across whole windows."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_model_router as tm  # noqa: E402
import router_notify as rn  # noqa: E402

router_mod = tm.router_mod
from test_model_router import servers  # noqa: E402,F401 - the fixture


def test_a_key_starts_once_and_a_pause_within_the_window_is_not_a_stop() -> None:
    w = rn.KeyWatch()
    w.seen("dex-ml", "Qwen3.6")
    assert list(w.tick(now=300)[0]) == ["dex-ml"]
    w.seen("dex-ml", "Qwen3.6")                     # paused, came back, within the next window
    assert w.tick(now=600) == ({}, {})
    w.seen("dex-ml", "Qwen4")
    w.seen("dex-ml", "Qwen4")
    assert w.tick(now=900) == ({}, {})
    started, stopped = w.tick(now=1200)             # a whole window without a request
    assert started == {} and list(stopped) == ["dex-ml"]
    assert stopped["dex-ml"].models == {"Qwen3.6": 2, "Qwen4": 2} and stopped["dex-ml"].since == 300
    assert w.active == {}


def test_a_request_still_running_keeps_its_key_working() -> None:
    w = rn.KeyWatch()
    w.seen("bench", "Inkling")
    w.tick(now=300)
    assert w.tick({"bench": {"Inkling"}}, now=600) == ({}, {})
    assert list(w.tick(now=900)[1]) == ["bench"]


def test_keys_from_before_a_restart_and_ignored_keys_are_not_announced() -> None:
    w = rn.KeyWatch(ignore=["benchmark"])
    w.baseline({"dex-ml": {"Qwen4": 3}, "benchmark": {"Qwen4": 1}}, now=0)
    w.seen("dex-ml", "Qwen4")
    w.seen("benchmark", "Qwen4")
    w.seen("opencode-mba", "Qwen3.6")
    started, stopped = w.tick(now=300)
    assert list(started) == ["opencode-mba"] and stopped == {}


def test_the_messages_name_the_model_the_others_and_the_ram() -> None:
    w = rn.KeyWatch()
    w.seen("dex-ml", "Qwen3.6")
    w.tick(now=300)
    w.seen("dex-ml", "Qwen3.6")
    w.seen("opencode-mba", "Qwen4")
    started, _ = w.tick(now=600)
    ram = {"held_gb": 155, "budget_gb": 230, "used_gb": 180.2, "total_gb": 256, "loaded": ["Qwen3.6", "Qwen4"]}
    text = rn.started_text("opencode-mba", started["opencode-mba"], w, ram, 300)
    assert text.startswith("LLM Proxy: opencode-mba started (1 requests in the last 5m) on Qwen4.")
    assert "Also working: dex-ml (Qwen3.6)" in text
    assert "models hold 155 of 230 GB; Mac 180.2 of 256 GB in use; loaded: Qwen3.6, Qwen4" in text
    w.seen("opencode-mba", "Qwen4")
    _, stopped = w.tick(now=900)
    text = rn.stopped_text("dex-ml", stopped["dex-ml"], w, ram, 300, 900)
    assert text.startswith("LLM Proxy: dex-ml stopped: no requests in the last 5m. It worked about 10m on Qwen3.6, 2 requests.")
    assert "Also working: opencode-mba (Qwen4)" in text


def test_the_router_sends_a_notice_per_window(servers, monkeypatch) -> None:  # noqa: F811
    sent = []

    async def fake(to, text):
        sent.append((to, text))
        return True
    monkeypatch.setattr(rn, "imessage", fake)
    specs = [router_mod.ModelSpec(serve="true", **tm.SMALL)]
    config = router_mod.Config(budget_gb=230, listen=8300, models=specs,
                               notify={"imessage": "+15550000000", "every_s": 0.2})
    router = router_mod.Router(config)
    for m in router.models:
        for c in m.copies:
            c.url = "http://upstream"
            c.http = tm.httpx.AsyncClient(transport=tm.httpx.ASGITransport(tm.upstream(servers, c.port)), timeout=10)
    app = router_mod.app_for(router, power_every=0)

    async def go():
        loop = asyncio.create_task(router.notify_loop())
        await asyncio.sleep(0.05)
        async with tm.httpx.AsyncClient(transport=tm.httpx.ASGITransport(app), base_url="http://127.0.0.1:8300") as c:
            await c.post("/v1/chat/completions", json={"model": "Small", "messages": []},
                         headers={"Authorization": "Bearer opencode-mba"})
        await asyncio.sleep(0.5)                     # the window with it, then one without
        loop.cancel()
    asyncio.run(go())
    assert [to for to, _ in sent] == ["+15550000000", "+15550000000"]
    assert "opencode-mba started" in sent[0][1] and "on Small" in sent[0][1]
    assert "opencode-mba stopped" in sent[1][1]


def test_no_number_no_watching() -> None:
    specs = [router_mod.ModelSpec(serve="true", **tm.SMALL)]
    assert router_mod.Router(router_mod.Config(budget_gb=230, listen=8300, models=specs)).keywatch is None

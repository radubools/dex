"""scripts/bench_router.py: a request the engine cannot answer while it restarts is sent again."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import bench_router as b  # noqa: E402


def test_a_request_waits_out_an_engine_restart_and_counts_its_retries(monkeypatch) -> None:
    replies = iter([{"status": 503}, {"status": 502}, {"status": 200, "out": 5}])

    async def engine(*_a, **_k):
        return next(replies)
    monkeypatch.setattr(b, "chat_once", engine)
    monkeypatch.setattr(b, "RETRY_EVERY_S", 0)
    r = asyncio.run(b.one_chat(None, "http://router", "M", 0))
    assert r["status"] == 200 and r["retries"] == 2


def test_it_gives_up_once_the_engine_stays_down_too_long(monkeypatch) -> None:
    async def down(*_a, **_k):
        return {"status": 503}
    monkeypatch.setattr(b, "chat_once", down)
    monkeypatch.setattr(b, "RETRY_EVERY_S", 0)
    monkeypatch.setattr(b, "RETRY_FOR_S", 0)
    r = asyncio.run(b.one_chat(None, "http://router", "M", 0))
    assert r["status"] == 503 and r["retries"] <= 1


def test_any_other_answer_is_not_retried(monkeypatch) -> None:
    calls = []

    async def engine(*_a, **_k):
        calls.append(1)
        return {"status": 400}
    monkeypatch.setattr(b, "chat_once", engine)
    assert asyncio.run(b.one_chat(None, "http://router", "M", 0)) == {"status": 400, "retries": 0}
    assert len(calls) == 1

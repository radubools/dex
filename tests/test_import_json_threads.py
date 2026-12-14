"""A malformed thread file is skipped, never fatal: the import runs at startup,
so one bad file must not take the whole server down (DEX-423)."""

import json

from dex.db import import_json_threads


def _write(directory, name, payload):
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


async def test_malformed_thread_files_are_skipped(db, tmp_path):
    threads = tmp_path / "threads"
    threads.mkdir()

    _write(threads, "b-good.json", {
        "id": "thread-good",
        "title": "Good thread",
        "createdAt": 1000,
        "updatedAt": 2000,
        "messages": [
            {"id": "m1", "role": "dex", "kind": "text", "text": "hello", "ts": 1000},
            {
                "id": "m2",
                "kind": "tasks",
                "data": {"tasks": [
                    {"id": "task-1", "slug": "good-package", "state": "succeeded",
                     "createdAt": 1500},
                ]},
                "ts": 1500,
            },
        ],
    })
    # Valid JSON, wrong shape: an array where a thread object belongs.
    _write(threads, "a-array.json", ["not", "an", "object"])
    # A tasks message whose data is a list: the message is skipped, but the
    # thread and its other messages still import.
    _write(threads, "c-listdata.json", {
        "id": "thread-bad-data",
        "messages": [
            {"id": "m-bad", "kind": "tasks", "data": ["oops"], "ts": 100},
            {"id": "m-ok", "kind": "text", "text": "still here", "ts": 200},
        ],
    })
    # A messages list containing something that is not a message object.
    _write(threads, "d-junk-messages.json", {
        "id": "thread-junk",
        "messages": ["not a message", {"id": "m-real", "kind": "text", "text": "x", "ts": 1}],
    })

    count = await import_json_threads(db, threads)

    assert count == 3  # every file but the array
    assert sorted(r["id"] for r in await db.pool.fetch("SELECT id FROM threads")) == [
        "thread-bad-data", "thread-good", "thread-junk",
    ]
    assert [r["slug"] for r in await db.pool.fetch("SELECT slug FROM tasks")] == [
        "good-package",
    ]
    assert sorted(r["id"] for r in await db.pool.fetch("SELECT id FROM messages")) == [
        "m-ok", "m-real", "m1", "m2",
    ]  # m-bad (tasks data not an object) is the one message that did not import


async def test_unusable_field_skips_the_file_without_partial_rows(db, tmp_path):
    threads = tmp_path / "threads"
    threads.mkdir()
    # createdAt cannot be a float: the failure lands mid-transaction and the
    # whole file is skipped, leaving nothing behind.
    _write(threads, "weird.json", {
        "id": "thread-weird",
        "createdAt": "not-a-number",
        "messages": [{"id": "m1", "kind": "text", "text": "x", "ts": 1}],
    })

    assert await import_json_threads(db, threads) == 0
    assert await db.pool.fetchval(
        "SELECT count(*) FROM threads WHERE id = 'thread-weird'"
    ) == 0
    assert await db.pool.fetchval("SELECT count(*) FROM messages") == 0

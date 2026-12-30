"""Write the request text into the task documents already mirrored.

The bridge mirrors a task's `problem` with the task now, so every task
document written since carries the request the page's task card shows beside
the steps. Documents mirrored before that have no `problem`: this walks the
mirrored task documents and writes the request into those missing one — from
the local `tasks` table, the same text the card shows.

It never overwrites a `problem` that is there (a request sent from the page
carries its own text, written at acceptance), so there is nothing to undo;
it is rerunnable, and `--dry-run` only reports. Documents the backfill pass
has not mirrored yet are skipped — the bridge writes their request when it
does mirror them.

    .venv/bin/python scripts/backfill_task_problem.py --dry-run
    .venv/bin/python scripts/backfill_task_problem.py
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Never write .pyc files into src/dex: the user's server runs with --reload
# watching that directory, and this script must not be a reason it restarts.
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402

from dex.config import Config  # noqa: E402
from dex.db import Database  # noqa: E402
from dex.remote import Google, RemoteConfig  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    remote = RemoteConfig.load()
    if remote is None:
        sys.exit("no remote config (~/.config/dex/remote.json) — nowhere to backfill into")
    config = Config()
    db = Database(config.database_url)
    await db.connect()
    async with httpx.AsyncClient() as http:
        google = Google(remote, http)
        try:
            projects = [r["project"] for r in await db.pool.fetch(
                "SELECT DISTINCT project FROM remote_tasks ORDER BY project")]
            missing: list[tuple[str, str]] = []
            scanned = 0
            for project in projects:
                # The documents that exist: everything the mirror pass has
                # written so far, each with its fields.
                docs = await google.list_docs(f"projects/{project}/tasks")
                scanned += len(docs)
                ids = [task_id for task_id, fields in docs.items() if "problem" not in fields]
                if not ids:
                    continue
                rows = await db.pool.fetch(
                    "SELECT id, problem FROM tasks WHERE id = ANY($1::text[])", ids)
                by_id = {r["id"]: r["problem"] for r in rows}
                for task_id in ids:
                    if by_id.get(task_id):
                        missing.append((f"projects/{project}/tasks/{task_id}", by_id[task_id]))
            print(f"scanned {scanned} mirrored task documents; "
                  f"{len(missing)} have no request and the local task still has one")
            if args.dry_run:
                for path, text in missing[:10]:
                    print(f"  would write: {path} <- {text[:60]!r}")
                return
            # commit() writes in batches of 400.
            await google.commit([google.update(path, {"problem": text}, mask=["problem"])
                                 for path, text in missing])
            print(f"wrote the request into {len(missing)} documents")
        finally:
            await google.close()
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())

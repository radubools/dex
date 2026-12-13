"""Give existing ideas a TL;DR at the top of their SPEC.md, and sync it to Linear.

From 2026-12-13 ideation writes a `**TL;DR:**` paragraph above an idea's
estimate and severity (todos.write_idea_files). This gives the ideas proposed
before then one: a local model (the router, on this machine: no subscription
usage) reads each SPEC.md and writes two or three plain sentences, which go in
as the first paragraph. A mirrored idea's Linear issue then gets the new SPEC.md
as its description (with dex's footer), and its spec_hash is updated so the
next pull does not take the change for an edit made in Linear.

Ideas made from an issue the operator wrote in Linear are left as written. By
default only ideas mirrored to Linear are done; `--all` takes every proposed
idea that has a SPEC.md. Each file is copied first to
~/.dex/backups/spec-tldr-<time>/, under the same ideas/<project>/<slug>/ path.
Rerunnable: a SPEC.md that already opens with a TL;DR is left alone, only
synced to Linear if its issue does not open with the TL;DR (an earlier run's
sync failed). Run it with the Linear
credentials dex uses (an old LINEAR_API_KEY in the shell wins over ~/.zshrc):
`env -u LINEAR_API_KEY`.

    env -u LINEAR_API_KEY .venv/bin/python scripts/backfill_spec_tldr.py --dry-run
    env -u LINEAR_API_KEY .venv/bin/python scripts/backfill_spec_tldr.py --limit 3
    env -u LINEAR_API_KEY .venv/bin/python scripts/backfill_spec_tldr.py
    env -u LINEAR_API_KEY .venv/bin/python scripts/backfill_spec_tldr.py --undo ~/.dex/backups/spec-tldr-<time>
"""

from __future__ import annotations

import argparse
import asyncio
import re
import shutil
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dex.config import Config  # noqa: E402
from dex.db import Database  # noqa: E402
from dex.linear import Client, LinearStore, Mapping, credentials, footer, spec_hash, strip_footer  # noqa: E402
from dex.opencode import ROUTER_URL, local_api_key  # noqa: E402
from dex.store import TaskStore  # noqa: E402
from dex.todos import SPEC_FILE, TLDR_MARK  # noqa: E402

MODEL = "splash-qwen4-35b-a3b-q8"
#: Requests to the router at once (it runs two copies and adds more under load).
PARALLEL = 4
PROMPT = (
    "Below is the SPEC.md of a proposed change. Write its TL;DR: two or three plain sentences saying "
    "what is wrong or missing and what the change does. No heading, no list, no Markdown emphasis, "
    "no preamble: only the sentences.\n\n---\n\n{spec}"
)


def has_tldr(text: str) -> bool:
    return text.lstrip().startswith(TLDR_MARK)


def with_tldr(text: str, tldr: str) -> str:
    return f"{TLDR_MARK} {tldr}\n\n{text.strip()}\n"


def clean(answer: str) -> str:
    """One paragraph: the model's thinking, a "TL;DR:" of its own and emphasis taken out."""
    answer = re.sub(r"<think>.*?</think>", "", answer, flags=re.S)
    answer = re.sub(r"^\s*\**\s*TL;?DR:?\s*\**\s*:?", "", answer.strip(), flags=re.I)
    return " ".join(answer.replace("**", "").split())


async def summarise(http: httpx.AsyncClient, spec: str, project: str | None) -> str:
    response = await http.post(f"{ROUTER_URL}/v1/chat/completions", headers={
        "Authorization": f"Bearer {local_api_key(project)}"}, json={
        "model": MODEL, "temperature": 0.2, "max_tokens": 400,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [{"role": "user", "content": PROMPT.format(spec=spec[:20000])}]})
    response.raise_for_status()
    return clean(response.json()["choices"][0]["message"]["content"] or "")


async def descriptions(client: Client, issue_ids: list[str]) -> dict[str, str]:
    """Each issue's description, by issue id, 100 at a time."""
    found: dict[str, str] = {}
    for start in range(0, len(issue_ids), 100):
        data = await client.gql("""query($ids: [ID!]) {
          issues(first: 100, filter: {id: {in: $ids}}) { nodes { id description } } }""",
                                {"ids": issue_ids[start:start + 100]})
        found.update({n["id"]: n.get("description") or "" for n in data["issues"]["nodes"]})
    return found


async def push_description(client: Client, store: LinearStore, task, text: str, dex_url: str) -> None:
    row = await store.get(task.id)
    if row is None:
        return
    body = strip_footer(text)[0]
    await client.gql("""mutation($id: String!, $input: IssueUpdateInput!) {
      issueUpdate(id: $id, input: $input) { success } }""",
                     {"id": row.issue_id, "input": {"description": body + footer(task, dex_url)}})
    await store.update(task.id, spec_hash=spec_hash(body))


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--all", action="store_true", help="every proposed idea, not only those in Linear")
    parser.add_argument("--limit", type=int, help="at most this many ideas")
    parser.add_argument("--undo", metavar="BACKUP", help="put back the files saved in this backup directory "
                        "and their Linear descriptions")
    args = parser.parse_args()
    config = Config()
    db = Database(config.database_url)
    await db.connect()
    tasks, store, mapping = TaskStore(db), LinearStore(db), Mapping.load()
    client = Client(credentials())
    try:
        rows = await store.rows()
        if args.undo:
            backup = Path(args.undo).expanduser()
            saved = sorted(backup.rglob(SPEC_FILE))
            by_dir = {}
            for row in rows.values():
                task = await tasks.get(row.task_id)
                if task is not None:
                    by_dir[task.output_dir(config.assets_dir, config.default_project)] = task
            for f in saved:
                target = config.ideas_dir / f.relative_to(backup / "ideas")
                if args.dry_run:
                    continue
                shutil.copy2(f, target)
                if (task := by_dir.get(target.parent)) is not None:
                    await push_description(client, store, task, f.read_text(encoding="utf-8"), mapping.dex_url)
            print(f"{'would put' if args.dry_run else 'put'} back {len(saved)} files from {backup}")
            return

        if args.all:
            found = await db.pool.fetch("""SELECT id FROM tasks WHERE scope = 'power'
                                           AND options->>'proposed' = 'true' ORDER BY created_at""")
            ids = [r["id"] for r in found]
        else:
            ids = list(rows)
        todo, unsynced = [], []
        for task_id in ids:
            task = await tasks.get(task_id)
            if task is None or str((task.options or {}).get("todo") or "").startswith("linear:"):
                continue  # gone, or written by the operator in Linear: their own words stay as they are
            path = task.output_dir(config.assets_dir, config.default_project) / SPEC_FILE
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if text.strip() and not has_tldr(text):
                todo.append((task, path, text))
            elif has_tldr(text) and task.id in rows:
                unsynced.append((task, text))  # written by an earlier run: synced unless Linear lacks it
        if args.limit is not None:
            todo = todo[:args.limit]
        # Linear rewrites the Markdown it is given and dex's pull keeps the hash of
        # its version, so only the issue itself says whether a sync went through.
        described = await descriptions(client, [rows[t.id].issue_id for t, _ in unsynced])
        unsynced = [(t, text) for t, text in unsynced if not has_tldr(described.get(rows[t.id].issue_id, ""))]
        if args.dry_run:
            print(f"would write a TL;DR into {len(todo)} SPEC.md files "
                  f"({sum(1 for t, _, _ in todo if t.id in rows)} of them mirrored to Linear), "
                  f"and sync {len(unsynced)} written before")
            return
        resynced = 0
        for task, text in unsynced:
            try:
                await push_description(client, store, task, text, mapping.dex_url)
                resynced += 1
            except Exception as exc:
                print(f"  {task.slug}: not synced to Linear ({exc})", flush=True)
        if unsynced:
            print(f"synced {resynced} of {len(unsynced)} written before", flush=True)

        backup = Path.home() / ".dex" / "backups" / f"spec-tldr-{time.strftime('%Y%m%d-%H%M%S')}"
        gate = asyncio.Semaphore(PARALLEL)
        done = failed = synced = 0

        async def one(http: httpx.AsyncClient, task, path: Path, text: str) -> None:
            nonlocal done, failed, synced
            async with gate:
                try:
                    tldr = await summarise(http, strip_footer(text)[0], task.project)
                except Exception as exc:
                    failed += 1
                    print(f"  {task.slug}: no TL;DR ({exc})", flush=True)
                    return
            if not tldr:
                failed += 1
                return
            saved = backup / "ideas" / path.relative_to(config.ideas_dir)
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, saved)
            new = with_tldr(text, tldr)
            path.write_text(new, encoding="utf-8")
            done += 1
            if task.id in rows:
                try:
                    await push_description(client, store, task, new, mapping.dex_url)
                    synced += 1
                except Exception as exc:
                    print(f"  {task.slug}: written, not synced to Linear ({exc})", flush=True)
            if done % 25 == 0:
                print(f"  {done} of {len(todo)} done", flush=True)

        async with httpx.AsyncClient(timeout=300) as http:
            await asyncio.gather(*(one(http, *item) for item in todo))
        print(f"wrote a TL;DR into {done} SPEC.md files, {synced} synced to Linear, {failed} failed; "
              f"backup: {backup}")
    finally:
        await client.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

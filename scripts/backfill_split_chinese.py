#!/usr/bin/env python
"""Move the Chinese levels out of the `romans` project into the `chinese` project.

Romans grew three groups of Chinese lessons: hanzi stroke tracing
(`hanzi-strokes*`), the three-character phrase quizzes (`quiz-*`) and the
chengyu idioms (`chengyu-*`). They became their own game, ~/games/chinese,
with its own dex project `chinese` (made first by ~/games/tools/new_game.py
"Chinese"). This moves what dex holds of them:

- the tasks (title, slug or package naming hanzi, chengyu, Chinese, idioms,
  "stroke by stroke" or one of the quiz-* stories; never a running one), each
  into the `chinese` thread of the same title (made when missing, as is the
  Remote · <email> thread, with its `remote_thread:chinese:<email>` setting),
  with their events and the thread messages that list only them;
- their packages, assets/romans/<dir> -> assets/chinese/<dir>, with the paths
  inside them rewritten (dex/assets/romans/<dir>, dex/datasets/romans/hanzi-strokes),
  and their package_tags / topic_reviews rows;
- the hanzi dataset, datasets/romans/hanzi-strokes -> datasets/chinese/hanzi-strokes;
- the story catalog: the hanzi, quiz and chengyu sections leave catalog-romans
  (catalog.json, manifest.json and build.py's SECTIONS) and become
  catalog-chinese, the Chinese game's map.

The Firestore mirror of past remote requests is left where it is (under
romans in dex-remote); remote_tasks rows are not touched.

    .venv/bin/python scripts/backfill_split_chinese.py --dry-run
    .venv/bin/python scripts/backfill_split_chinese.py
    .venv/bin/python scripts/backfill_split_chinese.py --undo

Rerunnable: a second run finds nothing left to move. Every change is written to
~/.dex/backfill_split_chinese/journal.json (catalog files backed up beside it),
which --undo plays back in reverse. Afterwards pull the packages into both
games: `pull_dex_assets.py chinese` and `pull_dex_assets.py romans --prune`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import uuid
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parent.parent
SRC, DST = "romans", "chinese"
ASSETS = ROOT / "assets"
DATASETS = ROOT / "datasets"
JOURNAL_DIR = Path.home() / ".dex" / "backfill_split_chinese"
JOURNAL = JOURNAL_DIR / "journal.json"

TASK_RE = r"(hanzi|chengyu|chinese|idiom|quiz-(everyday|historical|modern|people|social|wuxia|xianxia)|stroke by stroke)"
DIR_RE = re.compile(r"^((story|voice|e2e)-(hanzi|chengyu|quiz)-|chengyu-|story-undefined)")
SECTIONS = ("hanzi", "quiz", "chengyu")
TEXT = {".py", ".json", ".md", ".txt", ".mjs", ".js", ".html"}


def rewrite(path: Path, pairs: list[tuple[str, str]]) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return False
    new = text
    for a, b in pairs:
        new = new.replace(a, b)
    if new == text:
        return False
    path.write_text(new, encoding="utf-8")
    return True


def path_pairs(dirs: list[str], forward: bool = True) -> list[tuple[str, str]]:
    pairs = [(f"dex/datasets/{SRC}/hanzi-strokes", f"dex/datasets/{DST}/hanzi-strokes")]
    pairs += [(f"dex/assets/{SRC}/{d}", f"dex/assets/{DST}/{d}") for d in dirs]
    # Longest first, so assets/romans/x-1 never rewrites inside assets/romans/x-10.
    pairs.sort(key=lambda p: -len(p[0]))
    return pairs if forward else [(b, a) for a, b in pairs]


def split_build_py(text: str) -> tuple[str, str]:
    """catalog-romans/build.py without the Chinese sections, and catalog-chinese/build.py with only them."""
    head, rest = text.split("SECTIONS = [\n", 1)
    body, tail = rest.split("\n]\n\n\ndef build()", 1)
    at = body.index('    ("hanzi",')
    romans = head + "SECTIONS = [\n" + body[:at].rstrip() + "\n]\n\n\ndef build()" + tail
    chinese = head + "SECTIONS = [\n" + body[at:] + "\n]\n\n\ndef build()" + tail
    chinese = (chinese
               .replace('"""Build the Romans story catalog: thirteen sections of tiles on a winding path."""',
                        '"""Build the Chinese story catalog: writing characters, phrase quizzes and chengyu."""')
               .replace('Path.home() / "games" / "romans"', 'Path.home() / "games" / "chinese"')
               .replace(f"datasets/{SRC}/hanzi-strokes", f"datasets/{DST}/hanzi-strokes")
               .replace('sc.new_catalog("romans", "Romans", layout="linear",\n                             blurb="Rise through Roman society, from the Forum to the Senate.")',
                        'sc.new_catalog("chinese", "Chinese", layout="linear",\n                             blurb="Write Chinese characters stroke by stroke, then the phrases and idioms behind them.")')
               .replace('name="romans", title="Romans"', 'name="chinese", title="Chinese"'))
    return romans, chinese


def split_catalog() -> dict:
    """Writes catalog-chinese and trims catalog-romans; returns what to undo."""
    sys.path.insert(0, str(ASSETS / SRC))
    from utils import story_catalog as sc  # noqa: PLC0415

    src = ASSETS / SRC / "catalog-romans"
    dst = ASSETS / DST / "catalog-chinese"
    backup = JOURNAL_DIR / "catalog-romans"
    backup.mkdir(parents=True, exist_ok=True)
    for f in ("catalog.json", "manifest.json", "build.py"):
        shutil.copy2(src / f, backup / f)
    cat = json.loads((src / "catalog.json").read_text(encoding="utf-8"))
    mine = [s for s in cat["sections"] if s["id"] in SECTIONS]
    rest = [s for s in cat["sections"] if s["id"] not in SECTIONS]
    if mine:
        mine[0].pop("after", None)
    chinese = {**cat, "id": DST, "title": "Chinese",
               "blurb": "Write Chinese characters stroke by stroke, then the phrases and idioms behind them.",
               "sections": mine}
    romans = {**cat, "sections": rest}
    dst.mkdir(parents=True, exist_ok=True)
    sc.write_catalog(dst, chinese, name=DST, title="Chinese")
    sc.write_catalog(src, romans, name=SRC, title="Romans")
    rb, cb = split_build_py((backup / "build.py").read_text(encoding="utf-8"))
    (src / "build.py").write_text(rb, encoding="utf-8")
    (dst / "build.py").write_text(cb, encoding="utf-8")
    return {"catalog_backup": str(backup), "catalog_new": str(dst)}


async def apply(db: asyncpg.Connection, dry: bool) -> None:
    if not await db.fetchval("SELECT 1 FROM projects WHERE slug = $1", DST):
        raise SystemExit(f"no dex project {DST!r}: run ~/games/tools/new_game.py \"Chinese\" first")
    tasks = await db.fetch(
        f"""SELECT id, thread_id, coalesce(output_slug, slug) AS package FROM tasks
            WHERE project = $1 AND state <> 'running'
              AND (coalesce(output_slug,'') || ' ' || coalesce(slug,'') || ' ' || title) ~* '{TASK_RE}'""", SRC)
    ids = [t["id"] for t in tasks]
    journal = json.loads(JOURNAL.read_text()) if JOURNAL.exists() else {"runs": []}
    run: dict = {"tasks": [], "threads_made": [], "settings": [], "messages": [], "dirs": [], "rewritten": [],
                 "datasets": [], "rows": []}

    # Threads: the chinese thread of the same title, made when missing.
    src_threads = {r["id"]: r for r in await db.fetch(
        "SELECT id, title, kind, skill FROM threads WHERE id = ANY($1)", list({t["thread_id"] for t in tasks}))}
    thread_map: dict[str, str] = {}
    for tid, th in src_threads.items():
        found = await db.fetchval(
            "SELECT id FROM threads WHERE project = $1 AND title = $2 AND kind = $3 ORDER BY created_at LIMIT 1",
            DST, th["title"], th["kind"])
        if not found:
            found = uuid.uuid4().hex[:12]
            run["threads_made"].append(found)
            if not dry:
                await db.execute(
                    """INSERT INTO threads (id, title, created_at, updated_at, project, kind, skill)
                       VALUES ($1, $2, now(), now(), $3, $4, $5)""", found, th["title"], DST, th["kind"], th["skill"])
            m = re.match(r"Remote · (.+)$", th["title"])
            if m:
                key = f"remote_thread:{DST}:{m.group(1)}"
                run["settings"].append(key)
                if not dry:
                    await db.execute(
                        "INSERT INTO settings (key, value) VALUES ($1, $2::jsonb) ON CONFLICT (key) DO NOTHING",
                        key, json.dumps({"v": found}))
        thread_map[tid] = found
    print(f"tasks     {len(ids)} to move, into {len(thread_map)} threads ({len(run['threads_made'])} new)")

    for t in tasks:
        run["tasks"].append([t["id"], t["thread_id"]])
    if not dry and ids:
        for old, new in thread_map.items():
            await db.execute("UPDATE tasks SET project = $1, thread_id = $2 WHERE id = ANY($3) AND thread_id = $4",
                             DST, new, ids, old)
            await db.execute("UPDATE events SET project = $1, thread_id = $2 WHERE task_id = ANY($3) AND thread_id = $4",
                             DST, new, ids, old)
        await db.execute("UPDATE events SET project = $1 WHERE task_id = ANY($2) AND project = $3", DST, ids, SRC)
    events = await db.fetchval("SELECT count(*) FROM events WHERE task_id = ANY($1)", ids) if ids else 0
    print(f"events    {events} with them")

    # Thread messages: the task lists naming only moved tasks, and the notes naming a moved package.
    idset, packages = set(ids), {t["package"] for t in tasks if t["package"]}
    for m in await db.fetch("SELECT id, thread_id, kind, body, data FROM messages WHERE thread_id = ANY($1)",
                            list(thread_map)):
        data = json.loads(m["data"]) if isinstance(m["data"], str) else (m["data"] or {})
        listed = {x.get("id") for x in data.get("tasks", []) if isinstance(x, dict)}
        if (m["kind"] == "tasks" and listed and listed <= idset) or \
           (m["kind"] == "text" and any(f"({p})" in (m["body"] or "") for p in packages)):
            run["messages"].append([m["id"], m["thread_id"]])
            if not dry:
                await db.execute("UPDATE messages SET thread_id = $1 WHERE id = $2", thread_map[m["thread_id"]], m["id"])
    print(f"messages  {len(run['messages'])} with them")

    # Packages.
    src_root, dst_root = ASSETS / SRC, ASSETS / DST
    dirs = sorted(d.name for d in src_root.iterdir()
                  if d.is_dir() and (d.name in packages or DIR_RE.match(d.name)) and d.name != "catalog-romans")
    clash = [d for d in dirs if (dst_root / d).exists()]
    if clash:
        raise SystemExit(f"already in assets/{DST}: {', '.join(clash[:5])}")
    print(f"packages  {len(dirs)} directories to assets/{DST}/")
    run["dirs"] = dirs
    pairs = path_pairs(dirs)
    if not dry:
        for d in dirs:
            shutil.move(str(src_root / d), str(dst_root / d))
            for f in (dst_root / d).rglob("*"):
                if f.is_file() and f.suffix in TEXT and "__pycache__" not in f.parts and rewrite(f, pairs):
                    run["rewritten"].append(str(f))
        for table in ("package_tags", "topic_reviews"):
            n = await db.execute(f"UPDATE {table} SET project = $1 WHERE project = $2 AND slug = ANY($3)", DST, SRC, dirs)
            run["rows"].append([table, dirs])
            print(f"{table:9} {n}")
    print(f"rewritten {len(run['rewritten'])} files' paths")

    # The hanzi dataset.
    ds_src, ds_dst = DATASETS / SRC / "hanzi-strokes", DATASETS / DST / "hanzi-strokes"
    if ds_src.exists() and not ds_dst.exists():
        print(f"dataset   {ds_src} -> {ds_dst}")
        run["datasets"].append([str(ds_src), str(ds_dst)])
        if not dry:
            ds_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(ds_src), str(ds_dst))
            for f in ds_dst.rglob("*"):
                if f.is_file() and f.suffix in TEXT and rewrite(f, pairs):
                    run["rewritten"].append(str(f))

    # The catalog.
    cat = json.loads((src_root / "catalog-romans" / "catalog.json").read_text(encoding="utf-8"))
    if any(s["id"] in SECTIONS for s in cat["sections"]):
        print(f"catalog   sections {', '.join(SECTIONS)} -> catalog-chinese")
        if not dry:
            JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
            run["catalog"] = split_catalog()

    if dry:
        print("dry run: nothing changed")
        return
    JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    journal["runs"].append(run)
    JOURNAL.write_text(json.dumps(journal, indent=1))
    print(f"journal   {JOURNAL}")


async def undo(db: asyncpg.Connection, dry: bool) -> None:
    if not JOURNAL.exists():
        raise SystemExit("nothing to undo: no journal")
    journal = json.loads(JOURNAL.read_text())
    for run in reversed(journal["runs"]):
        print(f"undo      {len(run['tasks'])} tasks, {len(run['messages'])} messages, {len(run['dirs'])} packages")
        if dry:
            continue
        if run.get("catalog"):
            backup, new = Path(run["catalog"]["catalog_backup"]), Path(run["catalog"]["catalog_new"])
            for f in ("catalog.json", "manifest.json", "build.py"):
                shutil.copy2(backup / f, ASSETS / SRC / "catalog-romans" / f)
            shutil.rmtree(new, ignore_errors=True)
        pairs = path_pairs(run["dirs"], forward=False)
        for f in run["rewritten"]:
            rewrite(Path(f), pairs)
        for src, dst in run["datasets"]:
            shutil.move(dst, src)
        for d in run["dirs"]:
            shutil.move(str(ASSETS / DST / d), str(ASSETS / SRC / d))
        for table, slugs in run["rows"]:
            await db.execute(f"UPDATE {table} SET project = $1 WHERE project = $2 AND slug = ANY($3)", SRC, DST, slugs)
        for mid, old in run["messages"]:
            await db.execute("UPDATE messages SET thread_id = $1 WHERE id = $2", old, mid)
        for tid, old in run["tasks"]:
            await db.execute("UPDATE tasks SET project = $1, thread_id = $2 WHERE id = $3", SRC, old, tid)
            await db.execute("UPDATE events SET project = $1, thread_id = $2 WHERE task_id = $3", SRC, old, tid)
        for key in run["settings"]:
            await db.execute("DELETE FROM settings WHERE key = $1", key)
        for th in run["threads_made"]:
            if not await db.fetchval("SELECT 1 FROM tasks WHERE thread_id = $1", th):
                await db.execute("DELETE FROM messages WHERE thread_id = $1", th)
                await db.execute("DELETE FROM threads WHERE id = $1", th)
    if not dry:
        JOURNAL.rename(JOURNAL.with_suffix(".undone.json"))
        print("undone")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--undo", action="store_true")
    args = parser.parse_args()
    db = await asyncpg.connect(os.environ.get("DEX_DATABASE_URL", "postgresql://127.0.0.1/dex"))
    try:
        async with db.transaction():
            await (undo if args.undo else apply)(db, args.dry_run)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

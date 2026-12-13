"""Move model overrides still on a local Qwen3.8 model onto Qwen4.

Every `model`, `model:<project>` and `skill_model:<skill>` setting whose value is
a Qwen3.8 model on the local router (`oc:local/splash-qwen3.8-…`) is set to
`oc:local/splash-qwen4-35b-a3b-q8`. On the first instance that was the `qa` and
`traduceri` projects; no skill had an override.

    .venv/bin/python scripts/backfill_qwen4_overrides.py --dry-run
    .venv/bin/python scripts/backfill_qwen4_overrides.py
    .venv/bin/python scripts/backfill_qwen4_overrides.py --undo

Rerunnable: a setting already on Qwen4 is left alone. What it changes is
journalled to ~/.dex/backfill_qwen4_overrides.json, which --undo puts back
(only where the setting still holds the Qwen4 value it wrote).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

import asyncpg

QWEN4 = "oc:local/splash-qwen4-35b-a3b-q8"
OLD_PREFIX = "oc:local/splash-qwen3.8-"
JOURNAL = Path.home() / ".dex" / "backfill_qwen4_overrides.json"


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")
    p.add_argument("--undo", action="store_true", help="put back what the journal says was changed")
    a = p.parse_args()
    db = await asyncpg.connect(os.environ.get("DEX_DATABASE_URL", "postgresql://127.0.0.1/dex"))
    try:
        journal: dict[str, str] = json.loads(JOURNAL.read_text()) if JOURNAL.exists() else {}
        if a.undo:
            for key, old in journal.items():
                now = await db.fetchval("SELECT value->>'v' FROM settings WHERE key = $1", key)
                if now != QWEN4:
                    print(f"skip {key}: now {now!r}, not the value this script wrote")
                    continue
                print(f"{key}: {QWEN4} -> {old}")
                if not a.dry_run:
                    await db.execute("UPDATE settings SET value = $2::jsonb, updated_at = now() WHERE key = $1",
                                     key, json.dumps({"v": old}))
            if not a.dry_run and JOURNAL.exists():
                JOURNAL.unlink()
            return
        rows = await db.fetch(
            "SELECT key, value->>'v' AS v FROM settings "
            "WHERE (key = 'model' OR key LIKE 'model:%' OR key LIKE 'skill_model:%') AND value->>'v' LIKE $1",
            OLD_PREFIX + "%")
        if not rows:
            print("nothing on Qwen3.8")
        for r in rows:
            print(f"{r['key']}: {r['v']} -> {QWEN4}")
            if not a.dry_run:
                journal.setdefault(r["key"], r["v"])
                JOURNAL.parent.mkdir(parents=True, exist_ok=True)
                JOURNAL.write_text(json.dumps(journal, indent=1))
                await db.execute("UPDATE settings SET value = $2::jsonb, updated_at = now() WHERE key = $1",
                                 r["key"], json.dumps({"v": QWEN4}))
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

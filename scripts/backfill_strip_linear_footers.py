"""Take the Linear footer back out of ideas' SPEC.md (design/32).

Until 2026-12-13 dex's pull from Linear did not recognise its own footer once
Linear had rewritten its Markdown, and adding the "dex idea" link to an issue
counted as an edit, so every mirrored idea's SPEC.md got Linear's description
written into it: the footer ("Mirrored from dex: task ... open in dex") at the
end, and the body in Linear's formatting (code spans on one line, `*`
bullets), the same words. This removes the footer. The formatting stays: the
originals are not kept anywhere else.

Each file it changes is copied first to ~/.dex/backups/linear-footers-<time>/,
under the same ideas/<project>/<slug>/ path. Rerunnable: a file with no footer
is left alone.

    .venv/bin/python scripts/backfill_strip_linear_footers.py --dry-run
    .venv/bin/python scripts/backfill_strip_linear_footers.py
    .venv/bin/python scripts/backfill_strip_linear_footers.py --undo ~/.dex/backups/linear-footers-<time>
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dex.config import Config  # noqa: E402
from dex.linear import strip_footer  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--undo", metavar="BACKUP", help="put back the files saved in this backup directory")
    args = parser.parse_args()
    ideas = Config().ideas_dir
    if args.undo:
        backup = Path(args.undo).expanduser()
        saved = sorted(backup.rglob("SPEC.md"))
        for f in saved:
            target = ideas / f.relative_to(backup / "ideas")
            if not args.dry_run:
                shutil.copy2(f, target)
        print(f"{'would put' if args.dry_run else 'put'} back {len(saved)} files from {backup}")
        return
    backup = Path.home() / ".dex" / "backups" / f"linear-footers-{time.strftime('%Y%m%d-%H%M%S')}"
    changed = 0
    for spec in sorted(ideas.glob("*/*/SPEC.md")):
        text = spec.read_text(encoding="utf-8")
        body, task_id = strip_footer(text)
        if task_id is None:
            continue
        changed += 1
        if args.dry_run:
            continue
        saved = backup / "ideas" / spec.relative_to(ideas)
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(spec, saved)
        spec.write_text(body + "\n", encoding="utf-8")
    if args.dry_run:
        print(f"would take the footer out of {changed} SPEC.md files")
    else:
        print(f"took the footer out of {changed} SPEC.md files; backup: {backup}")


if __name__ == "__main__":
    main()

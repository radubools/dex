"""Join a document's translation part files into the one translation mapping.

A long translation is normally authored in pieces — `work/<slug>.part1.json`,
`part2.json`, … — so each piece is a separate write, and the parts are joined
into the single `work/<slug>.ro.json` that `bitext_build.merge_translation`
reads. Parts are numbered, and they join in numeric order: a lexicographic sort
would put `part10` before `part2`.

Mechanism only: it reads and returns a mapping; where the joined translation is
written, and what happens when there are no parts, is the caller's.
"""

import json
import re
from pathlib import Path

# `<slug>.part<N>.json` — only a bare number makes a part file a part file.
PART = re.compile(r"\.part(\d+)\.json$")


def part_files(work: Path, slug: str) -> list[Path]:
    """Return the document's translation part files in `work`, in numeric part order."""
    found: list[tuple[int, Path]] = []
    for path in sorted(Path(work).glob(f"{slug}.part*.json")):
        number = PART.search(path.name)
        if number:
            found.append((int(number.group(1)), path))
    return [path for _, path in sorted(found)]


def join_parts(work: Path, slug: str) -> dict:
    """Return the translation read from `work/<slug>.part*.json`; `{}` when there are none."""
    joined: dict = {}
    for path in part_files(work, slug):
        joined.update(json.loads(path.read_text(encoding="utf-8")))
    return joined

"""The three steps every captions task repeats: fill a runtime text's slots with inferred values, rewrite phrases the way a narrator says them, and keep the reading that still speaks live.

A voice package's own content — which numbers a beat shows, which Latin to
respell, which figures to write out — stays in the package; this is the
mechanism those tables are applied with, so one package's build script is not
rewritten six ways.
"""

from __future__ import annotations

import re
from typing import Iterable, Sequence

from . import voice as _voice

# One runtime value in a story text: `{expr}` outside maths.
SLOT = re.compile(r"\{[^{}]+\}")


def read_filled(text: str, values: Sequence[str]) -> str:
    """The skill's reading of a runtime story text with each `{…}` slot replaced by its value, in order."""
    reading = _voice.speakable(text)
    slots = SLOT.findall(reading)
    if len(values) != len(slots):
        raise ValueError(f"{len(slots)} slots in {text!r}, {len(values)} values given")
    seen = iter(values)
    return SLOT.sub(lambda _: next(seen), reading)


def apply_readings(words: str, rules: Iterable[tuple[str, str]], source: str | None = None) -> str:
    """Rewrite `words` by (pattern, what to say) rules: case-insensitive, keeping a capital a match replaced."""
    for find, replace in rules:
        words = re.sub(find, lambda m, r=replace: r[:1].upper() + r[1:] if m.group(0)[:1].isupper() else r,
                       words, flags=re.IGNORECASE)
    if source:
        # a sentence that opened with a figure the caller wrote out still opens with a capital
        opens = source[:1].isupper() or (source[:1].isdigit() and words[:1].isalpha())
        at = next((i for i, ch in enumerate(words) if ch.isalpha()), -1)
        if opens and at >= 0 and words[at].islower():
            words = words[:at] + words[at].upper() + words[at + 1:]
    return words


def pick_words(text: str, candidates: Sequence[str]) -> str:
    """The first candidate that leaves `text` a live `{…}` template the game fills; the last when none does."""
    for words in candidates:
        if _voice.live_words(text, words):
            return words
    return candidates[-1] if candidates else ""

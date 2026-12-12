"""Spoken readings for a voice package: respellings applied safely, live templates kept.

A captions package's own work is a table of *what to say instead* — Latin and
Greek words, personal and place names, era dates, button glyphs — applied to the
reading the skill already made, plus the numbers inferred for runtime texts no
play-through filled in. Two things go wrong there, quietly, so they are handled
here once: a respelling written into a runtime card can cost that card its live
`{…}` template, and with it the numbers the player actually sees; and a rule
whose phrase matches no card is a typo doing nothing.
"""

from __future__ import annotations

import re
from typing import Iterable

from .voice import live_words

__all__ = ["respell", "keep_live", "fill_slots", "unused_rules"]

_SLOT = re.compile(r"\{\$?[^}]+\}")
_WORD = re.compile(r"[\w'.]+")


def respell(words: str, rules: dict[str, str]) -> str:
    """`words` with each key of `rules` replaced by its reading: longest phrase first, single words only whole, the card's capital kept."""
    for find, replace in sorted(rules.items(), key=lambda kv: -len(kv[0])):
        if len(find.split()) == 1 and _WORD.fullmatch(find):
            # whole word only, so "aedile" cannot bite into "aediles'" (and a rule
            # ending in an apostrophe has no `\b` after it in the card's own text),
            # and a name at the start of a sentence keeps its capital there.
            def keep_case(m: re.Match, replace: str = replace) -> str:
                return replace[0].upper() + replace[1:] if m.group(0)[:1].isupper() and replace[:1].islower() else replace

            words = re.sub(rf"(?<!\w){re.escape(find)}(?!\w)", keep_case, words)
        else:
            words = words.replace(find, replace)
    return words


def keep_live(text: str, plain: str, pretty: str, *, known: dict[str, bool] | None = None) -> str:
    """`pretty` when it still leaves `text` a live `{…}` template the game can fill, else `plain`: a respelling is not worth a card's real numbers.

    `known` ({placeholder: holds a number}, from the package's *other* cards) is
    passed to `live_words`: a slot another card shows a number for is still a
    number here even though this card's respelled words no longer match a reader.
    """
    if not _SLOT.search(text):
        return pretty
    return pretty if live_words(text, pretty, known=known) is not None else plain


def fill_slots(reading: str, values: Iterable[str]) -> str:
    """A runtime text read out with each `{…}` slot replaced by the next of `values`, in order; raises when the two counts differ."""
    found = _SLOT.findall(reading)
    got = list(values)
    if len(found) != len(got):
        raise ValueError(f"{len(found)} slots, {len(got)} values: {reading[:60]!r}")
    left = iter(got)
    return _SLOT.sub(lambda _: str(next(left)), reading)


def unused_rules(rules: dict[str, str], forms: Iterable[str]) -> list[str]:
    """The keys of `rules` that match none of `forms` — a respelling that would do nothing — in `rules`' own order."""
    seen: set[str] = set()
    for form in forms:
        if not form:
            continue
        for find in rules:
            if find in seen:
                continue
            whole = len(find.split()) == 1 and _WORD.fullmatch(find)
            hit = re.search(rf"(?<!\w){re.escape(find)}(?!\w)", form) if whole else find in form
            if hit:
                seen.add(find)
    return [find for find in rules if find not in seen]

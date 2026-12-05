"""Answer the questions a finished bitext has to pass, as lists of problems.

Every function here takes data a caller has already loaded and returns a list of
strings describing what is wrong, empty when nothing is. None of them reads a
file, prints, raises on a bad document, or decides that a package has failed —
the caller counts what comes back and decides what it means. That is what lets
one package treat an untranslated segment as fatal while another, building the
same document section by section, treats it as work still to do.
"""

import re
import unicodedata
from collections import Counter


def numbering_problems(segments: list[dict]) -> list[str]:
    """Report whether `n` runs 1..N with no gaps, no repeats and in reading order."""
    numbers = [segment["n"] for segment in segments]
    expected = list(range(1, len(segments) + 1))
    if numbers == expected:
        return []
    counts = Counter(numbers)
    missing = [n for n in expected if n not in counts]
    repeats = sorted(n for n, times in counts.items() if times > 1)
    return [f"numbering is not 1..{len(segments)} in order"
            + (f"; missing {missing}" if missing else "")
            + (f"; repeated {repeats}" if repeats else "")]


def source_drift_problems(segments: list[dict], sources: dict[int, str]) -> list[str]:
    """Report any `source` that no longer matches the extractor's, keyed by segment number."""
    problems: list[str] = []
    seen = {segment["n"] for segment in segments}
    for segment in segments:
        n = segment["n"]
        if n not in sources:
            problems.append(f"#{n}: not in the skeleton")
        elif segment["source"] != sources[n]:
            problems.append(f"#{n}: `source` differs from the skeleton — it has been edited")
    for n in sorted(set(sources) - seen):
        problems.append(f"#{n}: in the skeleton but missing from the bitext")
    return problems


def proofread_problems(segments: list[dict]) -> list[str]:
    """Report any `suggestion` lacking a `note`, or identical to the draft it replaces."""
    problems: list[str] = []
    for segment in segments:
        if "suggestion" not in segment:
            continue
        if not segment.get("note"):
            problems.append(f"#{segment['n']}: `suggestion` without a `note`")
        if segment["suggestion"] == segment.get("target", ""):
            problems.append(f"#{segment['n']}: `suggestion` is identical to the draft")
    return problems


def untranslated(segments: list[dict]) -> list[int]:
    """Return the numbers of the segments with neither a `target` nor a `note` explaining why."""
    return [segment["n"] for segment in segments
            if not segment.get("target") and not segment.get("note")]


def spelling_problems(segments: list[dict], terms: list[dict]) -> list[str]:
    """Report terms whose agreed spelling is missing from, or contradicted by, the targets.

    Each term is `{"source": "…", "renderings": ["…"], "forbidden": ["…"]}`: a term
    absent from the sources says nothing, and only the sources decide whether a
    rendering had better turn up. It spans the whole batch of segments it is given,
    so one document — or one chapter at a time — is checked the same way.
    """
    source_text = "\n".join(segment["source"] for segment in segments)
    target_text = "\n".join(segment.get("target", "") for segment in segments)
    if not target_text.strip():
        return []

    problems: list[str] = []
    for term in terms:
        if term["source"] not in source_text:
            continue
        renderings = term.get("renderings") or []
        if renderings and not any(form in target_text for form in renderings):
            problems.append(f"{term['source']} appears in the source but none of "
                            f"{'/'.join(renderings)} appears in the target")
        for bad in term.get("forbidden", []):
            if bad in target_text:
                problems.append(f"{bad!r} is not the agreed spelling of {term['source']}")
    return problems


# Words that are English and never Romanian.
ENGLISH_WORDS = set(
    "the and with that this from have would could they there their where when "
    "what which about after before because been being really something nothing "
    "someone anyone people thing things man woman boy girl said told asked "
    "answered looked seemed felt thought he she it we you your his her our my "
    "are was were is".split())

DIACRITIC = re.compile(r"[ăâîșțĂÂÎȘȚ]")


def not_translated_problems(segments: list[dict], words: set[str] = ENGLISH_WORDS,
                            diacritic: re.Pattern = DIACRITIC, at_least: int = 2) -> list[str]:
    """Report any target that reads as English rather than Romanian.

    Two signals, both required: `at_least` of `words` in one target, and no
    character matched by `diacritic` anywhere in it. The second is what keeps a
    name in pinyin — "He Zhongyi" — from reading as the pronoun "he"; a package
    whose target language carries different marks passes its own.
    """
    problems: list[str] = []
    for segment in segments:
        target = segment.get("target", "")
        if not target or diacritic.search(target):
            continue
        seen = set(re.findall(r"[A-Za-z]+", target.lower()))
        if len(seen & words) >= at_least:
            problems.append(f"#{segment['n']}: target reads as English, not Romanian")
    return problems


def quote_style_problems(segments: list[dict], straight: str = '"') -> list[str]:
    """Report any target still using a straight quote, where the text uses „…”.

    A straight quote is what an authored target is left with when the closing
    book quote is mistyped: it renders, so nothing else notices, and one segment
    ends up quoting itself differently from the chapter around it.
    """
    return [f"#{segment['n']}: target uses a straight quote"
            for segment in segments
            if straight in segment.get("target", "")]


# Han characters and their punctuation/halfwidth forms: fine in a `source`,
# never in a finished target.
CJK = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef\uf900-\ufaff]")


def cjk_residue_problems(segments: list[dict], pattern: re.Pattern = CJK) -> list[str]:
    """Report any target that still holds CJK characters (a half-translated chunk).

    A target of a Latin-script translation is never expected to carry Han
    characters or CJK punctuation; `note` is not looked at, because recording
    a new glossary term quotes the Chinese form there on purpose. A package
    whose target language is not CJK-from-Latin passes its own `pattern`.
    """
    return [f"#{segment['n']}: CJK characters survive in the target"
            for segment in segments
            if pattern.search(segment.get("target", ""))]


def codepoint_problems(segments: list[dict], allowed: set[str]) -> list[str]:
    """Report any non-ASCII code point in a target outside `allowed`, naming each.

    A hand-authored target can silently carry a degraded character that still
    renders: one package typed a CJK 暂 (U+6682) where the n of a pinyin name
    belonged, and it read fine on screen. `cjk_residue` catches only the CJK
    ranges; this is the general net — the caller supplies its own whitelist of
    the non-ASCII characters the finished target may legitimately hold (its
    letters with diacritics, its quotes, a scene-break marker), which is why
    there is no default: what is legitimate is the package's to decide.
    """
    problems: list[str] = []
    for segment in segments:
        bad = {ch for ch in segment.get("target", "")
               if ord(ch) > 127 and ch not in allowed}
        for ch in sorted(bad):
            problems.append(f"#{segment['n']}: non-ASCII {ch!r} "
                            f"(U+{ord(ch):04X} {unicodedata.name(ch, '?')})")
    return problems

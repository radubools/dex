"""Split Latin-script prose into sentences and paragraph chunks at those boundaries.

`chunking.split_at_sentences` is CJK-aware: it cuts on 。！？…, which never appear
in an English, French or Romanian document, so it hands a Latin paragraph back
whole however long it is. This is the same mechanism for a script that marks a
sentence with a period the reader also uses for abbreviations and initials, and
closes it with a quotation mark that must travel with the sentence it closes —
that is the extra care it takes.

Mechanism, not policy: each function takes text and returns a list of strings,
and neither judges anything. The paragraph length limit and the smallest tail
worth cutting are keyword arguments, so a caller that needs different numbers
passes them instead of editing this file.
"""

import re

# Terminal punctuation, plus any closing quotes or brackets, which belong to the
# sentence they close and so stay on the left of a cut.
SENT_END = re.compile(r"""[.!?…]+["'’”\)\]\}]*""", re.VERBOSE)

# What a new sentence starts with: a capital, or an opening quote or bracket.
# Never a digit or a lowercase letter, which is what keeps `3.5`, a swallowed
# space (`force.Yu Changxuan`) and an ellipsis-trail (`… nine… ten.`) from
# looking like a boundary.
NEXT_BEGINS = re.compile(r"""\s+["'‘“\(\[]*[A-Z]""", re.VERBOSE)

# Periods that do not end a sentence, matched at the end of the left piece.
ABBREVIATION = re.compile(
    r"""(?:
        \b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|No|vs|etc|e\.g|i\.e|cf|Fig|Pt|Ch|approx|Ave|Blvd|Maj|Col|Gen|Capt|Lt|Hon)\.
      | \b[A-Z]\.[A-Za-z]*\.?          # an initial, alone or in "T. S. Eliot"
      | \b\d{1,2}(?::\d{2})?\.\d+      # a decimal
    )$""", re.VERBOSE)

# Only a bare period needs the abbreviation guard: `…`, `?` and `!` are never
# used inside an abbreviation.
NEEDS_GUARD = re.compile(r"\.$")

# A paragraph longer than this is worth splitting before translating it.
DEFAULT_LIMIT = 600
# A tail shorter than this is absorbed into the piece before it, not cut off.
DEFAULT_MIN_TAIL = 120


def sentences(text: str) -> list[str]:
    """Split Latin prose into sentences, keeping every byte of it.

    Joining the result with single spaces reproduces `text` with its whitespace
    runs collapsed, and no closing quote is stranded on the next piece, so every
    sentence returned is still an exact piece of what the extractor produced.
    """
    parts: list[str] = []
    start = pos = 0
    while (m := SENT_END.search(text, pos)):
        end = m.end()
        if not NEXT_BEGINS.match(text[end:end + 3]) or (
                NEEDS_GUARD.fullmatch(m.group())
                and ABBREVIATION.search(text[start:end].strip()[-24:])):
            pos = end
            continue
        parts.append(text[start:end].strip())
        start = pos = end
    parts.append(text[start:].strip())
    parts = [p for p in parts if p]
    return parts or [text.strip()]


def split_at_sentences_latin(text: str, limit: int = DEFAULT_LIMIT,
                             min_tail: int = DEFAULT_MIN_TAIL) -> list[str]:
    """Cut a paragraph longer than `limit` at sentence ends, never mid-sentence."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur = ""
    for s in sentences(text):
        piece = f"{cur} {s}".strip() if cur else s
        if cur and len(piece) > limit:
            chunks.append(cur)
            cur = s
        else:
            cur = piece
    if cur:
        chunks.append(cur)
    if len(chunks) > 1 and len(chunks[-1]) < min_tail:
        chunks[-2:] = [f"{chunks[-2]} {chunks[-1]}"]
    return chunks

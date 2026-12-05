"""Recover a shuffled chapter's reading order by aligning it with an ordered copy of the same text.

Some hetushu chapters are served with their paragraphs permuted
(`data-randomtype="substep"`) while the site no longer publishes an order
token for them — then the permutation can be induced from any clean,
correctly ordered copy of the same novel: match each served paragraph to
its counterpart in the copy (exact on a punctuation-normalized form, else
by similarity) and read the order off the copy's positions. The reference
text is used only to order whole paragraphs, never to write their content,
so a bitext built this way keeps its own byte-for-byte `source`.
`align` refuses unless the matching covers both sides exactly once.

Mechanism: takes lists of strings, returns a list of indices or None;
fetching the corpus and renumbering segments is the caller's job (pair it
with `hetushu.chapter_body` and `hetushu_order.decode_permutation`).
"""

import re
from difflib import SequenceMatcher

DEFAULT_MIN_SIMILARITY = 0.90

_PUNCT = r"[，。！？；：、“”‘’…—－\-·,\.!\?;:\"'~﹑（）()《》<>【】\[\]/／•∙|]"


def norm(s: str) -> str:
    """Return a paragraph stripped of whitespace and CJK/Latin punctuation."""
    s = re.sub(r"\s+", "", s)
    return re.sub(_PUNCT, "", s)


def chapter_paragraphs(corpus_text: str, chapter: str) -> list[str]:
    """Return one chapter's paragraphs from a plain-text corpus, in file order.

    `chapter` is the heading line to find (e.g. 第三章); a short title line
    directly under the heading is dropped, as it is not prose.
    """
    m = re.search(rf"^{chapter}\s*\n(.*?)(?=^第[一二三四五六七八九十百千零〇]+章\s*$|\Z)",
                  corpus_text, re.M | re.S)
    if not m:
        return []
    paras = [p.strip() for p in re.split(r"\n+", m.group(1)) if norm(p)]
    if paras and len(paras[0]) <= 12 and not re.search(r"[，。！？；：“”]", paras[0]):
        paras = paras[1:]
    return paras


def align(source_paras: list[str], true_paras: list[str],
          min_similarity: float = DEFAULT_MIN_SIMILARITY) -> list[int] | None:
    """Return order[t] = index into source_paras of reading position t, or None.

    Every paragraph on either side must find exactly one counterpart —
    exact after `norm`, else by similarity ≥ `min_similarity` taken in
    corpus order — or the whole alignment is refused.
    """
    src_norm = [norm(p) for p in source_paras]
    tgt_norm = [norm(p) for p in true_paras]

    used = [False] * len(source_paras)
    assigned: dict[int, int] = {}

    for j, t in enumerate(tgt_norm):
        free = [i for i, s in enumerate(src_norm) if s == t and not used[i]]
        if not free:
            continue
        i = free[0]
        used[i] = True
        assigned[j] = i

    for j, t in enumerate(tgt_norm):
        if j in assigned:
            continue
        best, best_r = None, 0.0
        for i, s in enumerate(src_norm):
            if used[i]:
                continue
            r = SequenceMatcher(None, s, t).ratio() if s and t else 0.0
            if r > best_r:
                best, best_r = i, r
        if best is not None and best_r >= min_similarity:
            used[best] = True
            assigned[j] = best

    if any(not u for u in used) or len(assigned) != len(tgt_norm):
        return None
    order = [assigned[j] for j in sorted(assigned)]
    if sorted(order) != list(range(len(source_paras))):
        return None
    return order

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


def break_positions(corpus_text: str, chapter: str) -> list[int]:
    """Return, for each punctuation-only line of one chapter in the corpus (a site scene break like ……), the number of substantive paragraphs before it, counted exactly as chapter_paragraphs counts them; [] if the chapter is not found."""
    m = re.search(rf"^{chapter}\s*\n(.*?)(?=^第[一二三四五六七八九十百千零〇]+章\s*$|\Z)",
                  corpus_text, re.M | re.S)
    if not m:
        return []
    lines = m.group(1).splitlines()
    kept = [ln.strip() for ln in lines if norm(ln)]
    # chapter_paragraphs drops a short title line directly under the heading.
    drop_title = bool(kept) and len(kept[0]) <= 12 and not re.search(r"[，。！？；：“”]", kept[0])
    breaks: list[int] = []
    seen = substantive = 0
    for ln in lines:
        if not norm(ln):
            if ln.strip():  # punctuation-only: a scene break, not a blank line
                breaks.append(substantive)
            continue
        seen += 1
        if drop_title and seen == 1:
            continue
        substantive += 1
    return breaks


def align_with_breaks(served: list[str], reference: list[str],
                      breaks: list[int],
                      min_similarity: float = DEFAULT_MIN_SIMILARITY) -> list[int] | None:
    """Return the full reading order over `served` — indices of served paragraphs in reading position — when some served paragraphs are punctuation-only scene breaks (no text to match): the substantive paragraphs align as in `align`, each break is placed where the copy says a break stands, and anything but one break per side is refused, because which served break answers to which position is not determinable. None on any refusal, so the caller can fall back to another method or report."""
    break_idx = [i for i, p in enumerate(served) if not norm(p)]
    subst_idx = [i for i in range(len(served)) if i not in set(break_idx)]
    if len(breaks) != len(break_idx) or len(breaks) > 1:
        return None
    sub_order = align([served[i] for i in subst_idx], reference, min_similarity)
    if not sub_order:
        return None
    order: list[int] = []
    placed = 0
    for t in sub_order:
        if breaks and breaks[0] == placed:
            order.append(break_idx[0])
        order.append(subst_idx[t])
        placed += 1
    if breaks and breaks[0] == placed:
        order.append(break_idx[0])
    if sorted(order) != list(range(len(served))):
        return None
    return order

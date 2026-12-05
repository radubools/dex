"""Extract a hetushu chapter at div level and re-lay it in reading order.

Mechanism: the site serves chapter paragraphs shuffled
(`data-randomtype="substep"`) and its browser reader un-shuffles them from the
order token on `/book/<id>/r<sid>.json`. Two facts that `hetushu` +
`hetushu_order` alone get wrong for any chapter containing blank paragraphs:
the token counts **every** class-less content div after the last `<h2>` — the
author's empty `<div><br/></div>` scene breaks included, not the extracted
paragraph count — and the permutation therefore indexes the div list, not the
segment list. Handing `decode_permutation` the paragraph count returns `[]`
and looks exactly like a chapter whose key the site no longer publishes.

This module is the div-level extraction (`div_paragraphs`, `heading_texts`)
and the order application (`skeleton_segments`): whole paragraphs (and breaks)
are permuted, blank divs become `kind: "break"` segments with an empty `source`
or are dropped, and every prose `source` stays byte for byte what the extractor
produced. Pair it with `hetushu_order.fetch_token` + `decode_permutation`; it
decides nothing about caching, translating or checking. Needs `bs4`.
"""

from bs4 import BeautifulSoup

from . import hetushu

# The tags hetushu was seen wrapping inline watermarks in across its books —
# the documented six plus wrappers observed slipping through on live pages.
# A caller meeting another wrapper extends the tuple; the check is the
# `watermark_leftovers` / `spaced_watermark_leftovers` pair in `utils.hetushu`.
WATERMARK_TAGS = (*hetushu.WATERMARK_TAGS,
                  "kbd", "cite", "big", "q", "code", "strike", "var")


def _soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one("#content")
    if body is None:
        raise SystemExit("the page has no #content body: parsing failed")
    return body


def _tail_divs(html: str) -> list:
    """Return the class-less content divs after the last `<h2>`, in served order."""
    body = _soup(html)
    kids = [c for c in body.children if getattr(c, "name", None)]
    heads = [i for i, k in enumerate(kids) if k.name == "h2"]
    start = (max(heads) + 1) if heads else 0
    return [k for k in kids[start:] if k.name == "div" and not k.get("class")]


def div_paragraphs(html: str,
                   watermark_tags: tuple[str, ...] = WATERMARK_TAGS) -> list[str]:
    """Return one string per content div the order token counts, in served order.

    Watermark tags are stripped as `hetushu.chapter_body` strips them; a div
    left empty is returned as "" — the author's scene break, which the site
    permutes along with the text. Its length is the count
    `hetushu_order.decode_permutation` needs.
    """
    out = []
    for d in _tail_divs(html):
        clone = BeautifulSoup(str(d), "html.parser")
        for t in clone.find_all(watermark_tags):
            t.decompose()
        out.append(clone.get_text().strip())
    return out


def heading_texts(html: str) -> list[str]:
    """Return the `<h2>` texts of one chapter page, in served order."""
    return [h.get_text(strip=True) for h in _soup(html).find_all("h2", recursive=False)]


def skeleton_segments(html: str, origin: str, order: list[int] | None = None,
                      keep_breaks: bool = False,
                      watermark_tags: tuple[str, ...] = WATERMARK_TAGS) -> list[dict]:
    """Return the chapter's segments 1..N: headings, then divs permuted by `order`.

    `order` is `hetushu_order.decode_permutation(token, len(div_paragraphs(html)))`
    — applied over whole divs, never over pre-split paragraphs — or None, when
    the page publishes no key and the served order stands, as it does in the
    site's own reader. A blank div becomes no segment unless `keep_breaks`,
    which records it as `kind: "break"` with an empty `source` so a translation
    can mark the scene change instead of silently losing it.
    """
    divs = div_paragraphs(html, watermark_tags)
    if order is None:
        order = list(range(len(divs)))
    if sorted(order) != list(range(len(divs))):
        raise SystemExit("the order is not a permutation of the page's divs")
    segs = [{"n": 0, "kind": "heading", "level": 2, "ref": origin,
             "source": h, "target": ""} for h in heading_texts(html)]
    n = len(segs)
    for pos in order:
        text = divs[pos]
        if not text:
            if not keep_breaks:
                continue
            n += 1
            segs.append({"n": n, "kind": "break", "ref": origin,
                         "source": "", "target": ""})
            continue
        n += 1
        segs.append({"n": n, "ref": origin, "source": text, "target": ""})
    for i, s in enumerate(segs, 1):
        s["n"] = i
    return segs

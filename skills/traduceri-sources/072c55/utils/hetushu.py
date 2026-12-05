"""Pull a novel chapter out of a hetushu.com reading page as numbered segments.

Mechanism: it takes the HTML of one chapter page and returns the title plus
the segments of the chapter body — the two `<h2>` headings and the class-less
`<div>` paragraphs of `#content` — in the order the server served them, with
the site's anti-scraping watermarks stripped. It decides nothing about caching,
merging translations or what a finished bitext must pass.

The site marks its pages `data-randomtype="substep"` and serves the
paragraphs shuffled, reassembling them client-side from an order token —
`hetushu_order` decodes that token; this extractor itself returns the
served order and changes nothing else, leaving the caller to re-lay the
paragraphs (and to record the shuffle in a `note`). Needs `bs4`.
"""

from bs4 import BeautifulSoup

import re
import unicodedata

from . import chunking

# Tags hetushu uses to hide its watermarks inside a paragraph (site URLs,
# 和_图_书, …); their text is stripped before the paragraph is read out.
WATERMARK_TAGS = ("s", "dfn", "acronym", "u", "tt", "samp", "bdo")

# Text the site leaves behind when a watermark tag slips through removal: its
# domain in any width, its bullet, its book-name mark (和图书 / 和_图_书 /
# 和*图*书 — the separator character changes from page to page; a bare 图 is
# not the mark: ordinary prose says 意图, "intention").
WATERMARK_TEXT = ("hetushu", "ｃｏｍ", "•", "和图", "图_书", "图*书")

# Punctuation the site scatters through its marks — 和_图_书, 和*图*书 — and the
# full-width Latin it types its URLs with, so a fixed substring of `WATERMARK_TEXT`
# can miss a watermark that survived the tag strip. A caller that must trust a
# skeleton flattens the text past these before testing (see `spaced_watermarks`).
WATERMARK_SPACERS = "*_-·.．,，、 　•"

# A paragraph longer than this is cut at sentence ends so it can be
# translated in one go.
DEFAULT_LIMIT = 600


def chapter_body(html: str, origin: str, chunk_limit: int = DEFAULT_LIMIT,
                 watermark_tags: tuple[str, ...] = WATERMARK_TAGS) -> list[dict]:
    """Return hetushu chapter segments (numbered, empty targets) in served order."""
    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one("#content")
    if body is None:
        raise SystemExit("the page has no #content body: parsing failed")

    segments: list[dict] = []
    n = 0
    for h2 in body.find_all("h2", recursive=False):
        n += 1
        segments.append({"n": n, "kind": "heading", "level": 2, "ref": origin,
                         "source": h2.get_text(strip=True), "target": ""})

    for div in body.find_all("div", recursive=False):
        if div.get("class"):  # the mask layer, not prose
            continue
        for tag in div.find_all(watermark_tags):
            tag.decompose()
        text = div.get_text().strip()
        if not text:
            continue
        for chunk in chunking.split_at_sentences(text, limit=chunk_limit):
            n += 1
            segments.append({"n": n, "ref": origin, "source": chunk, "target": ""})

    return segments


def reorder_for_reading(segments: list[dict], order: list[int],
                        chunk_limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Return the chapter re-laid in reading order: whole paragraphs permuted, long ones split after, renumbered from 1.

    `segments` are div-level ones — `chapter_body` run at a `chunk_limit` no
    paragraph reaches — and `order` the permutation from
    `hetushu_order.decode_permutation`, which counts the page's divs, so it
    must be applied before any paragraph is split at sentence ends. Heading
    segments keep their place at the head; every `source` stays byte for byte
    what the extractor yielded, and every target comes back empty.
    """
    heads = [s for s in segments if s.get("kind") == "heading"]
    paras = [s for s in segments if s.get("kind") != "heading"]
    if sorted(order) != list(range(len(paras))):
        raise SystemExit("the order is not a permutation of the extracted paragraphs")
    body = list(heads)
    for i in order:
        seg = paras[i]
        for chunk in chunking.split_at_sentences(seg["source"], limit=chunk_limit):
            body.append(dict(seg, source=chunk))
    for n, seg in enumerate(body, 1):
        seg["n"] = n
        seg["target"] = ""
    return body


def watermark_leftovers(segments: list[dict],
                        marks: tuple[str, ...] = WATERMARK_TEXT) -> list[int]:
    """Return the numbers of segments whose `source` still holds watermark text.

    The site hides its watermarks in a random choice of inline tags, so no
    fixed `WATERMARK_TAGS` list is ever complete; a caller extends the list
    and refuses its skeleton while this returns anything, rather than
    retidying a `source` by hand.
    """
    return [s["n"] for s in segments
            if any(m in s["source"].lower() for m in marks)]


def flatten_watermarks(text: str) -> str:
    """Return `text` folded to a form a watermark survives punctuation-spaced in.

    The site hides its marks not only in a random inline tag but also behind
    punctuation and full-width Latin — 和_图_书, 和*图*书, ｈetushu — so a plain
    substring of `WATERMARK_TEXT` can miss a watermark that slipped past the tag
    strip. Normalising to NFKC (full-width → half-width) and dropping the
    spacers before comparing catches every spacing the page chose. Returns the
    flattened string; it decides nothing about whether the segment is clean.
    """
    folded = unicodedata.normalize("NFKC", text)
    return re.sub(f"[{re.escape(WATERMARK_SPACERS)}]", "", folded).lower()


def spaced_watermark_leftovers(segments: list[dict]) -> list[int]:
    """Return the numbers of segments whose `source` holds a watermark the
    contiguous `watermark_leftovers` can miss — one the site spaced out or
    typed full-width (和*图*书, 和_图_书, ｈetushu)."""
    return [s["n"] for s in segments
            if any(m in flatten_watermarks(s["source"])
                   for m in ("hetushu", "com", "和图书"))]


def page_title(html: str) -> str:
    """Return the page's `<title>` text, for the bitext title."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.select_one("title")
    if title is None:
        raise SystemExit("the page has no <title>: parsing failed")
    return title.get_text(strip=True)

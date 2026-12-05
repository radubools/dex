"""Pull a novel chapter out of a hetushu.com reading page as numbered segments.

Mechanism: it takes the HTML of one chapter page and returns the title plus
the segments of the chapter body — the two `<h2>` headings and the class-less
`<div>` paragraphs of `#content` — in the order the server served them, with
the site's anti-scraping watermarks stripped. It decides nothing about caching,
merging translations or what a finished bitext must pass.

The site marks its pages `data-randomtype="substep"` and serves the
paragraphs shuffled, reassembling them client-side from a token; this
extractor deliberately keeps the served order, because the true narrative
order is not recoverable from the HTML alone and any hand re-ordering after
extraction would be an invisible misalignment. Callers should record the
shuffle in a `note` on the first segment.

Needs `bs4`.
"""

from bs4 import BeautifulSoup

from . import chunking

# Tags hetushu uses to hide its watermarks inside a paragraph (site URLs,
# 和_图_书, …); their text is stripped before the paragraph is read out.
WATERMARK_TAGS = ("s", "dfn", "acronym", "u", "tt", "samp", "bdo")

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


def page_title(html: str) -> str:
    """Return the page's `<title>` text, for the bitext title."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.select_one("title")
    if title is None:
        raise SystemExit("the page has no <title>: parsing failed")
    return title.get_text(strip=True)

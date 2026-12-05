## `chunking`

Cut extracted document text into paragraph chunks, CJK-aware.

- `SENTENCE_END` — constant
- `TRAILING` — constant
- `DEFAULT_LIMIT` — constant
- `indented_lines(text: str) -> list[tuple[int, str]]` — Return (indent, stripped text) per line, with blank lines as (-1, '').
- `join_lines(parts: list[str]) -> str` — Rejoin one paragraph's wrapped lines, joining CJK directly and spacing only Latin-to-Latin.
- `blocks_by_indent(text: str) -> list[str]` — Split a laid-out column into joined paragraphs on first-line indent (or a blank line).
- `blocks_by_blank_line(text: str) -> list[str]` — Split text into joined paragraphs on blank lines, for sources with no indent signal.
- `authored_blocks(text: str) -> list[str]` — Split text into blocks on blank lines WITHOUT joining their internal line breaks.
- `split_at_sentences(text: str, limit: int=DEFAULT_LIMIT) -> list[str]` — Split a paragraph longer than `limit` at sentence ends only, never mid-sentence.

## `cjk_blocks`

Name the Unicode block a CJK code point lives in, as a plain string.

- `block_of(codepoint: int | str) -> str | None` — Return the Unicode block name for a code point, or None if it is outside the CJK blocks.

## `fetching`

Fetch a page from a URL into a cache file beside the sources, once.

- `USER_AGENT` — constant
- `cached_page(url: str, dest: Path, refetch: bool=False, timeout: float=60.0, user_agent: str=USER_AGENT) -> bytes` — Return a page's bytes: from `dest` when it is cached there, else fetched and written to `dest`.

## `hetushu`

Pull a novel chapter out of a hetushu.com reading page as numbered segments.

- `WATERMARK_TAGS` — constant
- `WATERMARK_TEXT` — constant
- `WATERMARK_SPACERS` — constant
- `DEFAULT_LIMIT` — constant
- `chapter_body(html: str, origin: str, chunk_limit: int=DEFAULT_LIMIT, watermark_tags: tuple[str, ...]=WATERMARK_TAGS) -> list[dict]` — Return hetushu chapter segments (numbered, empty targets) in served order.
- `reorder_for_reading(segments: list[dict], order: list[int], chunk_limit: int=DEFAULT_LIMIT) -> list[dict]` — Return the chapter re-laid in reading order: whole paragraphs permuted, long ones split after, renumbered from 1.
- `watermark_leftovers(segments: list[dict], marks: tuple[str, ...]=WATERMARK_TEXT) -> list[int]` — Return the numbers of segments whose `source` still holds watermark text.
- `flatten_watermarks(text: str) -> str` — Return `text` folded to a form a watermark survives punctuation-spaced in.
- `spaced_watermark_leftovers(segments: list[dict]) -> list[int]` — Return the numbers of segments whose `source` holds a watermark the
- `page_title(html: str) -> str` — Return the page's `<title>` text, for the bitext title.

## `hetushu_order`

Recover a hetushu chapter's true paragraph order from the site's own reader protocol.

- `USER_AGENT` — constant
- `token_url(origin: str) -> str` — Return the reader-endpoint URL of the chapter served at `origin`.
- `fetch_token(origin: str, dest: Path, refetch: bool=False, timeout: float=60.0, fallback_origin: str | None=None) -> str` — Return the chapter's base64 order token: from `dest` when cached, else fetched.
- `decode_permutation(value: str, count: int) -> list[int]` — Return order[t] = served index of reading position t, or [] if it is not one.

## `hetushu_reader`

Extract a hetushu chapter at div level and re-lay it in reading order.

- `WATERMARK_TAGS` — constant
- `div_paragraphs(html: str, watermark_tags: tuple[str, ...]=WATERMARK_TAGS) -> list[str]` — Return one string per content div the order token counts, in served order.
- `heading_texts(html: str) -> list[str]` — Return the `<h2>` texts of one chapter page, in served order.
- `skeleton_segments(html: str, origin: str, order: list[int] | None=None, keep_breaks: bool=False, watermark_tags: tuple[str, ...]=WATERMARK_TAGS) -> list[dict]` — Return the chapter's segments 1..N: headings, then divs permuted by `order`.

## `latin_sentences`

Split Latin-script prose into sentences and paragraph chunks at those boundaries.

- `SENT_END` — constant
- `NEXT_BEGINS` — constant
- `ABBREVIATION` — constant
- `NEEDS_GUARD` — constant
- `DEFAULT_LIMIT` — constant
- `DEFAULT_MIN_TAIL` — constant
- `sentences(text: str) -> list[str]` — Split Latin prose into sentences, keeping every byte of it.
- `split_at_sentences_latin(text: str, limit: int=DEFAULT_LIMIT, min_tail: int=DEFAULT_MIN_TAIL) -> list[str]` — Cut a paragraph longer than `limit` at sentence ends, never mid-sentence.

## `mediawiki`

Pull the readable article out of a MediaWiki page as ordered blocks.

- `DROP_SELECTORS` — constant
- `class ExtractionFailed` — Raised when a page does not look like a MediaWiki article at all.
- `clean_text(element) -> str` — Return an element's visible text with non-breaking and zero-width spaces normalised.
- `heading_level(div, default: int=2) -> int` — Read the heading level off a `mw-heading<N>` wrapper, falling back to `default`.
- `article_blocks(html: str, drop: tuple[str, ...]=DROP_SELECTORS) -> list[dict]` — Return the article's title, headings, paragraphs, captions and references, in order.
- `GLOSS_SECTIONS` — constant
- `GLOSS_SKIP` — constant
- `gloss_items(html: str, sections: str=GLOSS_SECTIONS, skip: str=GLOSS_SKIP) -> list[str]` — Return the text of every definition item in a page's language sections, in page order.

## `order_corpus`

Recover a shuffled chapter's reading order by aligning it with an ordered copy of the same text.

- `DEFAULT_MIN_SIMILARITY` — constant
- `norm(s: str) -> str` — Return a paragraph stripped of whitespace and CJK/Latin punctuation.
- `chapter_paragraphs(corpus_text: str, chapter: str) -> list[str]` — Return one chapter's paragraphs from a plain-text corpus, in file order.
- `align(source_paras: list[str], true_paras: list[str], min_similarity: float=DEFAULT_MIN_SIMILARITY) -> list[int] | None` — Return order[t] = index into source_paras of reading position t, or None.
- `break_positions(corpus_text: str, chapter: str) -> list[int]` — Return, for each punctuation-only line of one chapter in the corpus (a site scene break like ……), the number of substantive paragraphs before it, counted exactly as chapter_paragraphs counts them; [] if the chapter is not found.
- `align_with_breaks(served: list[str], reference: list[str], breaks: list[int], min_similarity: float=DEFAULT_MIN_SIMILARITY) -> list[int] | None` — Return the full reading order over `served` — indices of served paragraphs in reading position — when some served paragraphs are punctuation-only scene breaks (no text to match): the substantive paragraphs align as in `align`, each break is placed where the copy says a break stands, and anything but one break per side is refused, because which served break answers to which position is not determinable. None on any refusal, so the caller can fall back to another method or report.

## `page_encoding`

Decode the bytes of a fetched page into text, in the charset the page declares.

- `DECLARED` — constant
- `FALLBACK` — constant
- `declared_charset(raw: bytes, head: int=2048) -> str | None` — Return the charset named in the first `head` bytes of a page, or None.
- `decode_page(raw: bytes) -> str` — Return a page's bytes as text, trusting its declaration before any sniffing.

## `zdic`

Cut a cached 汉典 (zdic.net) character page into its dictionary sections.

- `HEADINGS` — constant
- `DROP` — constant
- `page_text(html: str) -> str` — Return a zdic page's visible text, one item per line, blanks collapsed.
- `sections(html: str, headword: str='') -> dict[str, str]` — Return {section heading: body} for one zdic page, in document order.
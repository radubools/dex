## `bitext_build`

Build a bitext from a skeleton and a translation file, then render it as markdown.

- `DEFAULT_UNTRANSLATED` — constant
- `DEFAULT_NOTES_HEADING` — constant
- `DEFAULT_INTERLINEAR_UNTRANSLATED` — constant
- `merge_translation(skeleton: dict, translations: dict) -> list[dict]` — Return the skeleton's segments with each chunk's target, note and suggestion added.
- `DEFAULT_CHAPTER_LIMIT` — constant
- `skeleton_from_chapter_file(payload: dict, chunk_limit: int=DEFAULT_CHAPTER_LIMIT, heading_first: bool=True) -> list[dict]` — Return the numbered, empty-target segments of a book task's chapter file.
- `render_markdown(bitext: dict, untranslated: str=DEFAULT_UNTRANSLATED, notes_heading: str=DEFAULT_NOTES_HEADING) -> str` — Return the translation on its own: headings as headings, one block per segment.
- `render_interlinear(bitext: dict, untranslated: str=DEFAULT_INTERLINEAR_UNTRANSLATED) -> str` — Return markdown with each source chunk printed above its target, for study documents.
- `skeleton_from_blocks(blocks: list[str], source_ref: str, lines: list[str] | None=None) -> tuple[str, list[dict]]` — Return (title, numbered segments with empty targets) for a block-split document.

## `bitext_checks`

Answer the questions a finished bitext has to pass, as lists of problems.

- `numbering_problems(segments: list[dict]) -> list[str]` — Report whether `n` runs 1..N with no gaps, no repeats and in reading order.
- `source_drift_problems(segments: list[dict], sources: dict[int, str]) -> list[str]` — Report any `source` that no longer matches the extractor's, keyed by segment number.
- `proofread_problems(segments: list[dict]) -> list[str]` — Report any `suggestion` lacking a `note`, or identical to the draft it replaces.
- `untranslated(segments: list[dict]) -> list[int]` — Return the numbers of the segments with neither a `target` nor a `note` explaining why.
- `spelling_problems(segments: list[dict], terms: list[dict]) -> list[str]` — Report terms whose agreed spelling is missing from, or contradicted by, the targets.
- `ENGLISH_WORDS` — constant
- `DIACRITIC` — constant
- `not_translated_problems(segments: list[dict], words: set[str]=ENGLISH_WORDS, diacritic: re.Pattern=DIACRITIC, at_least: int=2) -> list[str]` — Report any target that reads as English rather than Romanian.
- `quote_style_problems(segments: list[dict], straight: str='"') -> list[str]` — Report any target still using a straight quote, where the text uses „…”.
- `CJK` — constant
- `cjk_residue_problems(segments: list[dict], pattern: re.Pattern=CJK) -> list[str]` — Report any target that still holds CJK characters (a half-translated chunk).
- `latin_runs(text: str) -> list[str]` — Return the runs of non-CJK letters in `text`, lowercased, longer than one letter.
- `carried_latin_problems(segments: list[dict]) -> list[str]` — Report any latin run in a target that also stands in that segment's source.
- `codepoint_problems(segments: list[dict], allowed: set[str]) -> list[str]` — Report any non-ASCII code point in a target outside `allowed`, naming each.
- `PINYIN_MARKS` — constant
- `CEDILLA_S_T` — constant
- `pinyin_residue_problems(segments: list[dict], forbidden: frozenset=PINYIN_MARKS | CEDILLA_S_T) -> list[str]` — Report any target holding a toned pinyin letter or a cedilla Ş/Ţ.

## `bitext_docx`

Write a bitext as a .docx — each source paragraph followed by its translation — and merge those files.

- `DEFAULT_DOCX_UNTRANSLATED` — constant
- `GENERATOR` — constant
- `bitext_paragraphs(bitext: dict, untranslated: str=DEFAULT_DOCX_UNTRANSLATED) -> list[tuple[str, str]]` — Return the (style, text) paragraphs a bitext becomes, in order.
- `write_docx(bitexts: list[dict], path: Path, untranslated: str=DEFAULT_DOCX_UNTRANSLATED) -> Path` — Write one or more bitexts, in the order given, to one .docx; a page break between documents.
- `merge_docx(paths: list[Path], out: Path) -> Path` — Join .docx files written by this module, in the order given, into `out`; a page break between.
- `docx_paragraphs(path: Path) -> list[tuple[str, str]]` — Return the (style, text) paragraphs of a .docx this module wrote; page breaks are skipped.
- `docx_problems(path: Path, bitexts: list[dict], untranslated: str=DEFAULT_DOCX_UNTRANSLATED) -> list[str]` — Report where a .docx does not hold exactly these bitexts' paragraphs, in this order.

## `bitext_parts`

Join a document's translation part files into the one translation mapping.

- `PART` — constant
- `part_files(work: Path, slug: str) -> list[Path]` — Return the document's translation part files in `work`, in numeric part order.
- `join_parts(work: Path, slug: str) -> dict` — Return the translation read from `work/<slug>.part*.json`; `{}` when there are none.

## `book_tasks`

Plan how a book's chapters are split into dependent tasks: one per chapter, in groups of 50.

- `FANOUT` — constant
- `child_slug(book: str, kind: str, number: int, width: int) -> str` — Return a child task's slug: `<book word>-<kind><number>`, e.g. `fanren-c0007`.
- `chapter_slug(book: str, number: int, total: int) -> str` — Return the slug of chapter `number` (1-based) of a book of `total` chapters, as a group starts it.
- `plan(book: str, chapters: list[str], size: int=FANOUT) -> dict` — Return the task tree for a book; `chapters` names each chapter (its URL, say), in reading order.

## `latin_residue`

Report Latin-script residue in a target: toned pinyin and non-target graphies.

- `TONED_VOWEL` — constant
- `SEDILA` — constant
- `toned_vowel_problems(segments: list[dict], pattern: re.Pattern=TONED_VOWEL) -> list[str]` — Report any target holding a toned vowel — usually pinyin left untranslated.
- `sedila_problems(segments: list[dict], pattern: re.Pattern=SEDILA) -> list[str]` — Report any target spelled with a sedilă where the comma-below is written.

## `rodiac`

Restore Romanian diacritics into hand-authored targets.

- `MARKERS` — constant
- `DIACRITICS` — constant
- `FOLD` — constant
- `BLACKLIST` — constant
- `COLLISIONS` — constant
- `homograph_risk(ascii_shape: str, diacritic_form: str) -> bool` — True if the lexicon must never map this ascii shape to this form.
- `expand_quotes(text: str) -> str` — Alternate ` between „ and ”.
- `load_lexicon(path: Path) -> dict[str, str]` — Return {ascii-shape: diacritic-form}. An entry learned from more than one
- `ambiguous_shapes(lexicon: dict[str, str]) -> set[str]` — 
- `restore(text: str, lexicon: dict[str, str]) -> str` — 
- `learn(lexicon: dict[str, str], text: str) -> int` — Remember every diacritic-bearing word form seen, keyed by its ASCII shape.
- `save_lexicon(lexicon: dict[str, str], path: Path) -> None` — 
- `lint(restored: str, lexicon: dict[str, str] | None=None) -> list[str]` — Problems in a restored string.
- `annotated_pairs(text: str) -> list[tuple[str, str]]` — Parse lines of 'word -> marked form' and verify the shapes agree.
- `main(argv)` — 
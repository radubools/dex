## `bitext_build`

Build a bitext from a skeleton and a translation file, then render it as markdown.

- `DEFAULT_UNTRANSLATED` — constant
- `DEFAULT_NOTES_HEADING` — constant
- `DEFAULT_INTERLINEAR_UNTRANSLATED` — constant
- `merge_translation(skeleton: dict, translations: dict) -> list[dict]` — Return the skeleton's segments with each chunk's target, note and suggestion added.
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
## `bitext_build`

Build a bitext from a skeleton and a translation file, then render it as markdown.

- `DEFAULT_UNTRANSLATED` — constant
- `DEFAULT_NOTES_HEADING` — constant
- `merge_translation(skeleton: dict, translations: dict) -> list[dict]` — Return the skeleton's segments with each chunk's target, note and suggestion added.
- `render_markdown(bitext: dict, untranslated: str=DEFAULT_UNTRANSLATED, notes_heading: str=DEFAULT_NOTES_HEADING) -> str` — Return the translation on its own: headings as headings, one block per segment.

## `bitext_checks`

Answer the questions a finished bitext has to pass, as lists of problems.

- `numbering_problems(segments: list[dict]) -> list[str]` — Report whether `n` runs 1..N with no gaps, no repeats and in reading order.
- `source_drift_problems(segments: list[dict], sources: dict[int, str]) -> list[str]` — Report any `source` that no longer matches the extractor's, keyed by segment number.
- `proofread_problems(segments: list[dict]) -> list[str]` — Report any `suggestion` lacking a `note`, or identical to the draft it replaces.
- `untranslated(segments: list[dict]) -> list[int]` — Return the numbers of the segments with neither a `target` nor a `note` explaining why.
- `spelling_problems(segments: list[dict], terms: list[dict]) -> list[str]` — Report terms whose agreed spelling is missing from, or contradicted by, the targets.
"""Build a bitext from a skeleton and a translation file, then render it as markdown.

Both halves of the normal translation loop, as mechanism: each takes data the
caller has already loaded and hands back data — merged segments, or text.
Neither reads a file, decides that a job has failed, nor touches a `source`:
that immutability is the reason the translation lives in a separate file.

Two of the functions serve the study document, where the source is the subject
rather than something to leave behind: `skeleton_from_blocks` cuts a text
written for the job into numbered segments, and `render_interlinear` prints each
chunk above the explanation of it.
"""

# The marker left in the markdown where a segment has no translation. It is a
# format string, not a verdict: the caller still has to count the segments that
# need one, or explain them away in a `note`.
DEFAULT_UNTRANSLATED = "> ⚠️ **netradus** (seg. {n}) — sursa: {source}"
# Heading of the closing list of translator's notes. `note` and `suggestion` are
# rendered from the bitext because a reader of the markdown alone should still be
# able to tell a deliberate non-translation from a missed one.
DEFAULT_NOTES_HEADING = "## Note ale traducătorului"
# The marker a study document shows where a chunk has no explanation yet. Study
# documents — a character, a radical, a term, with the source quoted beside the
# target — are read side by side, so the source chunk is on the page.
DEFAULT_INTERLINEAR_UNTRANSLATED = "> **[no explanation]**"


def merge_translation(skeleton: dict, translations: dict) -> list[dict]:
    """Return the skeleton's segments with each chunk's target, note and suggestion added.

    `translations` maps the segment number, as a string, to a target string or to
    a dict with `target` and optional `note`/`suggestion`. A number missing from
    it keeps the empty target it had in the skeleton; a `source` is copied out of
    the skeleton and can never be changed here.
    """
    merged: list[dict] = []
    for segment in skeleton["segments"]:
        out = dict(segment)
        entry = translations.get(str(segment["n"]))
        if entry is None:
            out["target"] = ""
        else:
            if isinstance(entry, str):
                entry = {"target": entry}
            out["target"] = entry.get("target", "").strip()
            for key in ("note", "suggestion"):
                if entry.get(key):
                    out[key] = entry[key]
        merged.append(out)
    return merged


DEFAULT_CHAPTER_LIMIT = 420


def skeleton_from_chapter_file(payload: dict, chunk_limit: int = DEFAULT_CHAPTER_LIMIT,
                               heading_first: bool = True) -> list[dict]:
    """Return the numbered, empty-target segments of a book task's chapter file.

    A book parent extracts each chapter once into a JSON file — `title`,
    `origin`, an editor's `note`, and `paragraphs` as `{"page", "ref", "text"}` —
    and every chapter child then builds the same skeleton from it, so the cut
    lives here rather than in one package: one segment per paragraph, `ref`
    carried over, `text` copied byte for byte as `source`, a paragraph longer
    than `chunk_limit` split only at sentence ends, the first segment marked
    `kind: "heading"` when `heading_first` (the parent puts 第N章… on top), and
    the file's `note`, if any, set on the first segment. Returns [] for a file
    with no usable paragraph, which the caller should treat as an extraction
    failure rather than an empty chapter.
    """
    from utils import chunking  # local: keeps this module importable standalone

    segments: list[dict] = []
    for index, paragraph in enumerate(payload.get("paragraphs", [])):
        text = paragraph.get("text", "")
        if not text.strip():
            continue
        for piece in chunking.split_at_sentences(text, limit=chunk_limit):
            segment = {"n": len(segments) + 1, "ref": paragraph.get("ref", ""),
                       "source": piece, "target": ""}
            if heading_first and index == 0:
                segment["kind"] = "heading"
            segments.append(segment)
    note = (payload.get("note") or "").strip()
    if note and segments:
        segments[0]["note"] = note
    return segments


def render_markdown(bitext: dict, untranslated: str = DEFAULT_UNTRANSLATED,
                    notes_heading: str = DEFAULT_NOTES_HEADING) -> str:
    """Return the translation on its own: headings as headings, one block per segment.

    A segment with no target gets `untranslated`, formatted with its `n` and
    `source`, so the gap is visible rather than silent; every `note` and
    `suggestion` is repeated under `notes_heading`, keyed by segment number.
    """
    blocks: list[str] = []
    notes: list[str] = []

    for segment in bitext["segments"]:
        target = segment.get("target", "")
        if not target:
            blocks.append(untranslated.format(n=segment["n"], source=segment["source"]))
        elif segment.get("kind") == "heading":
            blocks.append(f"# {target}")
        else:
            blocks.append(target)
        if segment.get("note"):
            notes.append(f"**seg. {segment['n']}** — {segment['note']}")
        if segment.get("suggestion"):
            notes.append(f"**seg. {segment['n']}** (variantă) — {segment['suggestion']}")

    if notes:
        blocks.append(notes_heading)
        blocks.extend(notes)
    return "\n\n".join(blocks).rstrip() + "\n"


def render_interlinear(bitext: dict,
                       untranslated: str = DEFAULT_INTERLINEAR_UNTRANSLATED) -> str:
    """Return markdown with each source chunk printed above its target, for study documents.

    A document that explains a character, a radical or a term has to show the
    thing being explained, so every body segment is the source in bold followed
    by the target; `kind: heading` segments become headings at their own `level`
    (default 2, under the document title) and take the target where there is one.
    A segment with no target gets `untranslated`, with its `note` appended when
    it has one, so a deliberate gap still reads differently from a missed one.
    """
    lines = [f"# {bitext['title']}", ""]
    for segment in bitext["segments"]:
        if segment.get("kind") == "heading":
            hashes = "#" * segment.get("level", 2)
            lines.append(f"{hashes} {segment['target'] or segment['source']}")
        elif segment["target"]:
            lines.append(f"**{segment['source']}**")
            lines.append("")
            lines.append(segment["target"])
        else:
            note = segment.get("note", "")
            lines.append(f"{untranslated} — {note}" if note else untranslated)
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def skeleton_from_blocks(blocks: list[str], source_ref: str,
                         lines: list[str] | None = None) -> tuple[str, list[dict]]:
    """Return (title, numbered segments with empty targets) for a block-split document.

    For a text written for the job rather than crawled: a leading `# ` is taken as
    the title, a `## `/`### ` block as a heading at that level, anything else as one
    prose segment. Blocks arrive already split — `utils.chunking.blocks_by_blank_line`
    does it for text with no indent signal — and `source_ref` names the file the
    blocks came from; pass the original `lines` to have each `ref` carry the line
    number where its block starts.
    """
    lines = lines or []
    title = ""
    segments: list[dict] = []
    cursor = 0
    for block in blocks:
        hashes = block[:len(block) - len(block.lstrip("#"))] if block.startswith("#") else ""
        if block.startswith("# ") and title:
            continue  # a second H1 is not the document's title
        if hashes and block[len(hashes):len(hashes) + 1] == " ":
            if not title and len(hashes) == 1:
                title = block[2:].strip()
                continue
            text, level, kind = block[len(hashes) + 1:].strip(), len(hashes), "heading"
        else:
            text, level, kind = block, 0, None

        ref_line = 0
        want = text.splitlines()[0] if text else ""
        for i in range(cursor, len(lines)):
            candidate = lines[i].lstrip("#").strip()
            if want and candidate and want.startswith(candidate):
                ref_line = i + 1
                cursor = i
                break

        segment = {"n": len(segments) + 1, "ref": f"{source_ref}:L{ref_line}",
                   "source": text, "target": ""}
        if kind:
            segment["kind"] = kind
            segment["level"] = level
        segments.append(segment)
    if not segments:
        raise ValueError("the document produced zero blocks")
    return title, segments

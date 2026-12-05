"""Build a bitext from a skeleton and a translation file, then render it as markdown.

Both halves of the normal translation loop, as mechanism: each takes data the
caller has already loaded and hands back data — merged segments, or text.
Neither reads a file, decides that a job has failed, nor touches a `source`:
that immutability is the reason the translation lives in a separate file.
"""

# The marker left in the markdown where a segment has no translation. It is a
# format string, not a verdict: the caller still has to count the segments that
# need one, or explain them away in a `note`.
DEFAULT_UNTRANSLATED = "> ⚠️ **netradus** (seg. {n}) — sursa: {source}"
# Heading of the closing list of translator's notes. `note` and `suggestion` are
# rendered from the bitext because a reader of the markdown alone should still be
# able to tell a deliberate non-translation from a missed one.
DEFAULT_NOTES_HEADING = "## Note ale traducătorului"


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

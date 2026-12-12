---
name: traduceri-bitext
description: The bitext format — the checks a finished translation has to pass, the .docx it is delivered as (source paragraph then target), how a book is split into chapter tasks, and the viewer.
---

# Bitext

A `.bitext.json` is a translation kept as numbered chunks: each source chunk,
the paragraph that replaced it, and any proofreading note.

| Piece | For |
|---|---|
| `utils/bitext_checks.py` | The questions a finished bitext has to pass, as lists of problems |
| `utils/bitext_docx.py` | Write bitexts to a .docx — each source paragraph, then its translation — merge such files, and check one |
| `utils/book_tasks.py` | Plan a book's chapter tasks: one per chapter, in groups of 50 past 50 chapters |
| `widgets/bitext/` | Reads one as numbered chunks, source above target |

Every check takes data the caller has already loaded and returns a list of
problems — it reads nothing and decides nothing. That is deliberate: a check
that opened files could not be run over a chunk you are still assembling.

The widget fetches no siblings. Everything the reader needs is inside the
`.bitext.json`, because the sidecar *is* the alignment; a viewer re-deriving it
from the original PDF would be asserting an alignment nobody wrote down.

## The .docx

`write_docx([bitext, …], path)` writes the title, then for every segment its
`source` (style `Source`, or `SourceHeading`) followed by its `target` (`Target`,
or `Heading<level>`), then any `suggestion` and `note`; a missing target gets a
visible marker. Several bitexts go into one file with a page break between.
`docx_problems(path, bitexts)` re-reads a file and reports any paragraph that is
not what those bitexts produce, in that order — that is the check.

`merge_docx(paths, out)` joins files **this module wrote**, in the order given.
It refuses anything else (Word, pandoc, a hand-edited file): a foreign file's
styles are not these, and the module is standard library only because there is
no python-docx, pandoc or LibreOffice here. A merged file merges again, so a
group's file joins the book's exactly as a chapter's does. `docx_problems` on a
merged file, against all its bitexts in reading order, checks the merge.

## Books: one task per chapter

dex lets a task start at most 50 tasks and refuses starts 3 levels down. So
`plan(book, chapters)` returns one child per chapter for up to 50 chapters, and
one group child per 50 chapters (`first`..`last`, 1-based) beyond that, each of
which starts its own chapters with `chapter_slug(book, n, total)`. Past 2500
chapters it raises: split the book into volumes. Child slugs start with the
book's own hyphen-free word (`fanrenxiuxianzhuan-c0007`, `…-g003`) because dex
routes every slug of one prefix to the thread most of them were made in — a
shared prefix like `cap-` would send a later book's chapters to an earlier
book's thread, and dex would refuse them. It plans; it does not call
`start_task`.

`test/test_docx.py` runs both modules over the widget's fixtures and three
real hetushu chapters, and checks the result with `minidom`; run it after any
change. macOS `textutil -convert txt` is an independent reader of the .docx.

## What it will not do

Getting text out of a document or a wiki page is `traduceri-sources`.

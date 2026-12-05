"""Plan how a book's chapters are split into dependent tasks: one per chapter, in groups of 50.

dex lets one task start at most 50 others (`MAX_DEPS`), and a task 3 levels down
a chain may start none (`MAX_DEPTH`). So a book of up to 50 chapters starts one
task per chapter; a longer one starts one group task per 50 chapters, and each
group starts its chapters. Every parent merges its children's .docx files in
reading order (`bitext_docx.merge_docx`).

Mechanism only: it returns a plan; the task calls `start_task` itself.
"""

import re

# dex refuses a task's 51st start_task (deps.MAX_DEPS).
FANOUT = 50


def child_slug(book: str, kind: str, number: int, width: int) -> str:
    """Return a child task's slug: `<book word>-<kind><number>`, e.g. `fanren-c0007`.

    dex sends every slug of one prefix (the text before the first `-`) to the
    thread most of them were made in, so a child's prefix is the book's own word,
    with no hyphen in it, and its chapters stay in the book's thread.
    """
    word = re.sub(r"[^a-z0-9]", "", book.lower())[:24] or "carte"
    return f"{word}-{kind}{number:0{width}d}"


def chapter_slug(book: str, number: int, total: int) -> str:
    """Return the slug of chapter `number` (1-based) of a book of `total` chapters, as a group starts it."""
    return child_slug(book, "c", number, max(4, len(str(total))))


def plan(book: str, chapters: list[str], size: int = FANOUT) -> dict:
    """Return the task tree for a book; `chapters` names each chapter (its URL, say), in reading order.

    `{"book", "children": [...]}`: up to `size` chapters, each child is
    `{"slug", "chapter"}`; more, each child is a group
    `{"slug", "first", "last", "chapters": [...]}` (1-based, inclusive) whose own
    children are its chapters, slugged by their number in the whole book
    (`chapter_slug`). More than `size * size` chapters raises ValueError: the
    operator splits the book into volumes, each its own book task.
    """
    if not chapters:
        raise ValueError("a book with no chapters has nothing to split")
    if len(chapters) <= size:
        return {"book": book, "children": [
            {"slug": chapter_slug(book, i + 1, len(chapters)), "chapter": ch} for i, ch in enumerate(chapters)]}
    if len(chapters) > size * size:
        raise ValueError(f"{len(chapters)} chapters is more than {size * size}: split the book into volumes")
    groups = []
    for g, start in enumerate(range(0, len(chapters), size)):
        part = chapters[start:start + size]
        groups.append({"slug": child_slug(book, "g", g + 1, 3), "first": start + 1,
                       "last": start + len(part), "chapters": part})
    return {"book": book, "children": groups}

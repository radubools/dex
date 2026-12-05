---
name: traduceri-sources
description: Getting readable text out of a source — CJK-aware paragraph chunking, and pulling the article out of a MediaWiki page.
---

# Sources

Turning something the operator supplied into text worth translating.

| Module | For |
|---|---|
| `utils/fetching.py` | Fetch a URL into a cache file beside the sources, once, as bytes |
| `utils/chunking.py` | Cut extracted text into paragraph chunks, CJK-aware |
| `utils/mediawiki.py` | Pull the readable article out of a MediaWiki page as ordered blocks |

All are mechanism: `chunking` and `mediawiki` take text and return a list, so
they can be run over a fragment you are holding; `fetching` moves bytes between
one URL and one cache path and hands them back, leaving the decoding and the
parsing to you.

`mediawiki` exists because **a rendered wiki page is mostly not the article** —
maintenance banners, navigation, infoboxes, references. Translating the page as
scraped translates all of that too.

CJK chunking is separate because a paragraph of Chinese has no spaces to split
on, and a splitter written for English produces one chunk per document.

Needs `bs4` (`chunking`, `mediawiki`) and `httpx` (`fetching`).

## What it will not do

It does not know what a bitext is. The format and its checks are
`traduceri-bitext`.

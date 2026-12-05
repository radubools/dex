"""Fetch a page from a URL into a cache file beside the sources, once.

Mechanism: it moves bytes between the network and one path, and hands those
bytes back. It decides nothing about what the page is, how it should be decoded
or what counts as its body — the caller decodes it (`page_encoding.decode_page`
covers a page that declares its own charset) and parses it.

Bytes rather than text on purpose: a GBK page re-fetched into a cache written as
UTF-8 would silently leave a transcoded copy of the source on disk, and no later
step could tell the difference.

Needs `httpx`.
"""

from pathlib import Path

import httpx

USER_AGENT = "dex-traduceri/1.0 (bitext alignment)"


def cached_page(url: str, dest: Path, refetch: bool = False,
                timeout: float = 60.0, user_agent: str = USER_AGENT) -> bytes:
    """Return a page's bytes: from `dest` when it is cached there, else fetched and written to `dest`."""
    if dest.exists() and not refetch:
        return dest.read_bytes()
    r = httpx.get(url, follow_redirects=True, timeout=timeout,
                  headers={"User-Agent": user_agent})
    r.raise_for_status()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(r.content)
    return r.content

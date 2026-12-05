"""Recover a hetushu chapter's true paragraph order from the site's own reader protocol.

A chapter page marked `data-randomtype="substep"` serves its paragraphs
shuffled; the browser reassembles them from a permutation the server hands
out as a `token` header on `GET <chapter-dir>/r<sid>.json` (that request
answers 204 with an empty body; the value is base64 of integers separated
by `[A-Z]+%`). `decode_permutation` mirrors, element for element, the rule
in the site's `/command/section.js` (`section.content.load`):

    for i, v in enumerate(nums):
        if v < 5: childNode[v] = served[i];  b += 1
        else:     childNode[v - b] = served[i]

so `order[t]` is the served index of the paragraph that belongs at reading
position `t`. The served HTML always holds the whole chapter — the client
refuses the token when its count differs from the paragraph count
(`LANG_RANDOM_ERROR`), and `decode_permutation` refuses it the same way —
the shuffle is what makes the raw HTML read as if it "started half way in".

Mechanism: these functions take a URL or a token value and return a
string or a list of indices; applying the order to segments is the
caller's job (pair them with `hetushu.chapter_body`). Decoded from
`/command/section.js`. Needs `httpx`.
"""

import base64
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

USER_AGENT = "dex-traduceri/1.0 (bitext alignment)"


def token_url(origin: str) -> str:
    """Return the reader-endpoint URL of the chapter served at `origin`."""
    parts = urlsplit(origin)
    sid = re.search(r"/(\d+)\.html?$", parts.path)
    if not sid:
        raise SystemExit(f"{origin}: not a hetushu numbered chapter page")
    directory = parts.path.rsplit("/", 1)[0]
    return urlunsplit((parts.scheme, parts.netloc,
                       f"{directory}/r{sid.group(1)}.json", "", ""))


def fetch_token(origin: str, dest: Path, refetch: bool = False,
                timeout: float = 60.0,
                fallback_origin: str | None = None) -> str:
    """Return the chapter's base64 order token: from `dest` when cached, else fetched.

    The endpoint answers 204 with the token in a `token` response header;
    a body is accepted too, in case the server ever inlines it. When
    `fallback_origin` is given and the first host answers 404, the same
    chapter path is tried there — hetushu has been seen publishing a
    chapter's token only on its mobile host.
    """
    if dest.exists() and not refetch:
        return dest.read_text(encoding="utf-8").strip()
    r = httpx.get(token_url(origin), follow_redirects=True, timeout=timeout,
                  headers={"User-Agent": USER_AGENT, "Referer": origin})
    if r.status_code == 404 and fallback_origin:
        r = httpx.get(token_url(fallback_origin), follow_redirects=True, timeout=timeout,
                      headers={"User-Agent": USER_AGENT, "Referer": fallback_origin})
    r.raise_for_status()
    value = r.headers.get("token") or r.text.strip()
    if not value:
        raise SystemExit(f"{origin}: the reader endpoint returned no token")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(value, encoding="utf-8")
    return value


def decode_permutation(value: str, count: int) -> list[int]:
    """Return order[t] = served index of reading position t, or [] if it is not one.

    `count` is the chapter's paragraph count: like the site's own guard, a
    token whose numbers do not cover every paragraph exactly once is refused.
    """
    decoded = base64.b64decode(value).decode("utf-8")
    nums = [int(x) for x in re.split(r"[A-Z]+%", decoded) if x != ""]
    if len(nums) != count:
        return []
    slots: dict[int, int] = {}
    b = 0
    for i, v in enumerate(nums):
        if v < 5:
            slot, b = v, b + 1
        else:
            slot = v - b
        if not 0 <= slot < count or slot in slots:
            return []
        slots[slot] = i
    if sorted(slots) != list(range(count)):
        return []
    return [slots[t] for t in range(count)]

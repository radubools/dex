"""Decode the bytes of a fetched page into text, in the charset the page declares.

Mechanism: takes bytes, returns a string. It fetches nothing and decides nothing
about what the page contains — a crawler that got its encoding wrong gets silent
mojibake, real characters in an order nobody wrote, and no error to notice.
"""

import re

# The charset a page declares, in a `<meta http-equiv>` or a `<meta charset>`.
DECLARED = re.compile(rb"""(?i)charset\s*=\s*["']?\s*([a-z0-9_\-]+)""")

# The fallback when the bytes are neither the declared charset nor UTF-8: GB18030
# covers GBK and GB2312, the encodings most Chinese archive sites still serve.
FALLBACK = "gb18030"


def declared_charset(raw: bytes, head: int = 2048) -> str | None:
    """Return the charset named in the first `head` bytes of a page, or None."""
    m = DECLARED.search(raw[:head])
    return m.group(1).decode("ascii") if m else None


def decode_page(raw: bytes) -> str:
    """Return a page's bytes as text, trusting its declaration before any sniffing.

    Order matters. GB18030 decodes nearly any byte string without raising, so
    trying it first turns a genuine UTF-8 page into mojibake that looks fine:
    the declared charset wins, a strict UTF-8 pass catches a page that declares
    the wrong one, and GB18030 takes over only when the bytes are not UTF-8.
    """
    name = declared_charset(raw)
    if name:
        if name.lower().replace("_", "-") in ("utf-8", "utf8"):
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                pass  # declared UTF-8 and not: fall through and sniff
        else:
            try:
                return raw.decode(name)
            except LookupError:
                raise SystemExit(f"the page declares a charset this Python does not know: {name}")
            except UnicodeDecodeError:
                pass  # declared but not honoured: fall through and sniff
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(FALLBACK, "replace")

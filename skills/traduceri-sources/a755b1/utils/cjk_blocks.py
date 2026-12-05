"""Name the Unicode block a CJK code point lives in, as a plain string.

Mechanism only: `block_of` answers "where is this code point" (Extension A-J,
the Compatibility Supplement, a plain Unified Ideographs block, or None) so a
caller counting, labelling or sorting roster characters by plane does not have
to re-derive the ranges from hex digits — a common source of off-by-one errors,
since the Extension letters do not run in code-point order.
"""

BLOCKS: list[tuple[int, int, str]] = [
    (0x3400, 0x4DBF, "CJK Extension A"),
    (0x4E00, 0x9FFF, "CJK Unified Ideographs"),
    (0xF900, 0xFAFF, "CJK Compatibility Ideographs"),
    (0x20000, 0x2A6DF, "CJK Extension B"),
    (0x2A700, 0x2B734, "CJK Extension C"),
    (0x2B740, 0x2B81D, "CJK Extension D"),
    (0x2B820, 0x2CEA1, "CJK Extension E"),
    (0x2CEB0, 0x2EBE0, "CJK Extension F"),
    (0x2EBF0, 0x2EE5D, "CJK Extension I"),
    (0x2F800, 0x2FA1F, "CJK Compatibility Ideographs Supplement"),
    (0x30000, 0x3134A, "CJK Extension G"),
    (0x31350, 0x323AF, "CJK Extension H"),
    (0x323B0, 0x32BBF, "CJK Extension J"),
]


def block_of(codepoint: int | str) -> str | None:
    """Return the Unicode block name for a code point, or None if it is outside the CJK blocks."""
    v = int(codepoint, 16) if isinstance(codepoint, str) else int(codepoint)
    for lo, hi, name in BLOCKS:
        if lo <= v <= hi:
            return name
    return None

"""Build-time constants in story text: replaces {NAME} placeholders before the story is written.

The engine resolves {expr} in schema-2 text against story variables and $ reads
only; a writer's own named constants (prices, cargo sizes, rates computed in
Python) must be substituted at build time, or the rendered card shows "–" and
the checker fails the beat.
"""
import re


def expand_consts(obj, consts):
    """A copy of `obj` (story dict/list/string) with every {NAME} replaced by consts[NAME].

    `consts` maps placeholder names to values; numbers render with `str`, so use
    plain ints for anything a card states. Only the exact names in `consts` are
    touched — {g0}, {$grain} and other runtime placeholders pass through.
    """
    names = "|".join(re.escape(k) for k in consts)
    pat = re.compile(r"\{(" + names + r")\}") if names else None

    def go(x):
        if isinstance(x, str):
            return pat.sub(lambda m: str(consts[m.group(1)]), x) if pat else x
        if isinstance(x, list):
            return [go(v) for v in x]
        if isinstance(x, dict):
            return {k: go(v) for k, v in x.items()}
        return x

    return go(obj)

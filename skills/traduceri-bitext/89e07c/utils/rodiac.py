"""Restore Romanian diacritics into hand-authored targets.

The authoring form is plain ASCII: this generator cannot be trusted to emit
ă â î ș ț (nor escapes for them) inside long prose without silently dropping
them, or collapsing the spot to digits. Two mechanisms put the diacritics back,
in this order:

1. symbol markers, typed by the author wherever needed::

       a* -> ă    a# -> â    i# -> î    s* -> ș    t* -> ț
       A* -> Ă    I# -> Î    S* -> Ș    T* -> Ț    c~ -> că   C~ -> Că
       ~c~ -> când

   and the backtick as an alternating open/close book quote: first ` in a pair
   becomes „, the next becomes ”. The five symbols never occur in ordinary
   prose, so no legitimate word can be misfired, unlike letter digraphs
   ("continua" contains "ua").

2. work/rolex.json, a lexicon of proven wordforms: {diacritic: ascii}, used on
   every word that still carries no diacritic, unless its shape is in BLACKLIST
   (shapes that are also correct without diacritics: casa, fața-as-fata...).
   The lexicon grows only via ``learn``, run on a batch after the translator has
   proofread it — so an unambiguous word needs to be typed right once per book.

``lint`` fails a batch on the known collapse signature (three or more zeros),
on unconsumed markers, and on leftover ASCII shapes the lexicon knows better.

CLI:  rodiac.py learn <json files...>   — grow work/rolex.json from reviewed text
      rodiac.py lint  <json files...>   — check authored part files
"""

import json
import re
import sys
from pathlib import Path

# Longer markers first.
MARKERS = [
    ("~c~", "c\u00e2nd"),
    ("c~", "c\u0103"), ("C~", "C\u0103"),
    ("a*", "\u0103"), ("A*", "\u0102"),
    ("a#", "\u00e2"), ("i#", "\u00ee"), ("I#", "\u00ce"),
    ("s*", "\u0219"), ("S*", "\u0218"),
    ("t*", "\u021b"), ("T*", "\u021a"),
]
OPEN_Q, CLOSE_Q = "\u201e", "\u201d"

DIACRITICS = set("\u0103\u0102\u00e2\u00c2\u00ee\u00ce\u0219\u0218\u021b\u021a")
FOLD = str.maketrans("\u0103\u0102\u00e2\u00c2\u00ee\u00ce\u0219\u0218\u021b\u021a",
                     "aAaAiIsStT")

# Shapes that are also correct words with no diacritic (casă/casa, fată/fata,
# seară/seara, chiar...), so the lexicon must never guess them.
# fantoma: definite "the ghost" (also a codename); masa/ascunsa/curata/aratata/
# mancata: the definite article absorbs the final -ă, so the bare shape is
# itself correct (masă/masa, ascunsă/ascunsa, ...) — only the author can know
# which was meant.
BLACKLIST = {"casa", "fata", "seara", "barba", "bata", "gata", "oara", "mata",
             "tata", "carna", "luna", "muri", "gram", "sticla", "valva", "tel",
             "cerb", "chiar", "copii", "vai", "saltea", "atunci", "dreapta",
             "lumina", "mana", "gura", "inima", "ca", "gradina",
             "batrana", "batrini", "masura", "viata", "cuvina", "cuvine", "s", "a", "i", "o", "l", "n", "m", "d", "c", "masina", "negura", "linia", "doua", "lupta", "va", "fata", "oaste", "sau", "sale", "crestere",
             "fantoma", "masa", "ascunsa", "curata", "aratata", "mancata"}
# "atunci" is correct as-is (never "atunci") — listed so a bad lexicon entry
# learned by mistake can never poison it.

# Bare shapes found (the hard way, across a whole published novel) to be
# correct Romanian words in their own right which some learned diacritic form
# silently eats: da=yes/dă, tine/ține, mari/mări, fete (of fată)/fețe (of
# față), scris, lase, socoti (imperfect)/socoți, urla (imperfect)/urlă...
# Only the author knows which one was meant; the lexicon must never guess.
# Added later, also the hard way — homographs whose diacritic differs in an
# INTERIOR letter, invisible to the final-letter twin rule: luam (imperfect) /
# luăm, stam / stăm, uram, speram (the -am/-ăm pair); sa (the possessive) / să;
# pai (straw) / păi; tari (plural of tare) / târî; intre (verb) / între;
# satul (the village) / sătul; rai (paradise) / răi. Also (round 5): ies (the
# correct present/subjunctive of a ieși) / archaic ieș; lat (broad) / laț;
# as (an ace) / aș; in (the guts, a-și strânge inul) / în; marii (mai-marii,
# the great ones) / mării. Also (round 6): a mistyped diacritic form learned
# from one batch becomes a rule that rewrites correct published words — arate,
# marea, taci, val, prada, calcare, ceti, strajerii (see the inline notes).
COLLISIONS = {"da", "tine", "limba", "peste", "tai", "sari", "oara", "mari",
              "mintea", "doamna", "mama", "vina", "fetei", "dresura",
              "cerceta", "paraste", "omori", "straini", "tin", "prostii",
              "seama", "taie", "dovada", "alta", "uita", "minciuna", "camera",
              "apa", "urma", "frica", "lua", "apuca", "ridica", "slujba",
              "poarta", "chema", "truda", "groaza", "cararea", "marturia",
              "pilda", "osteneala", "tocmeala", "socoteala", "slova",
              "pricina", "treaba", "motocicleta", "grija", "sta", "ba",
              "bataie", "batrane", "oaste", "vale", "negura", "linia",
              "lupta", "scris", "lase", "musca", "urla", "fura", "visa",
              "umbla", "asculta", "piatra", "fete",
              "socoti", "sa", "pai", "tari", "intre", "satul", "rai",
              "luam", "stam", "uram", "speram",
              "ies", "lat", "as", "in", "marii",
              # round 6 (a novel translated from Chinese, batch typos that the
              # lexicon turned into law — see the comment above): each bare
              # shape is a correct published word a guessed form would eat.
              "arate",     # să arate (subj. a arăta) — "arăte" is not a word
              "marea",     # marea ("the great", fem.) — mărea is a-se mări's imperfect
              "taci",      # taci! (a tăcea) — a stray "tăci" would rewrite it
              "val",       # val (wave) — văl (a veil) is a different real word
              "prada",     # prada (art. of pradă) — "prădă" is not a word
              "calcare",   # a bare shape standing for călcâie somewhere in a book
              "ceti",      # el ceti — archaic perfect of a ceti, vs. tu ceți
              "strajerii"} # a codename's plural kept bare by the author


def homograph_risk(ascii_shape: str, diacritic_form: str) -> bool:
    """True if the lexicon must never map this ascii shape to this form."""
    if ascii_shape.lower() in BLACKLIST or ascii_shape.lower() in COLLISIONS:
        return True
    shape, form = ascii_shape.lower(), diacritic_form.lower()
    # the systematic class: the form differs from the shape only by a final
    # ă/â/î — that ending is the indefinite vs. the (correct, bare) definite
    # article or the imperfect/present pair (haina/haină, piatra/piatră,
    # cobori/coborî...). Only the author knows which was meant.
    return (len(form) > 2 and form[-1] in "ăâî" and shape[-1] in "ai"
            and form[:-1] == shape[:-1])

_WORD = re.compile(r"[A-Za-z\u0102\u0103\u00c2\u00e2\u00ce\u00ee\u0218\u0219\u021a\u021b\-']+")


def expand_quotes(text: str) -> str:
    """Alternate ` between „ and ”."""
    out, opening = [], True
    for ch in text:
        if ch == "`":
            out.append(OPEN_Q if opening else CLOSE_Q)
            opening = not opening
        else:
            out.append(ch)
    return "".join(out)


def load_lexicon(path: Path) -> dict[str, str]:
    """Return {ascii-shape: diacritic-form}. An entry learned from more than one
    spelling of the same shape (grădina/grădină) carries a ! prefix and is
    reported by lint instead of being applied blindly."""
    if not path.exists():
        return {}
    lex = {}
    for diac, ascii_ in json.loads(path.read_text(encoding="utf-8")).items():
        lex[ascii_.lower()] = diac
    return lex


def ambiguous_shapes(lexicon: dict[str, str]) -> set[str]:
    return {k for k, v in lexicon.items() if v.startswith("!")}


def restore(text: str, lexicon: dict[str, str]) -> str:
    for marker, ch in MARKERS:
        text = text.replace(marker, ch)
    text = expand_quotes(text)

    def one(word: str) -> str:
        if any(c in DIACRITICS for c in word):
            return word
        if word.isupper():
            return word          # roman numerals, initialisms
        folded = word.translate(FOLD).lower()
        if folded in BLACKLIST:
            return word
        fixed = lexicon.get(folded)
        if fixed is None or fixed.startswith("!"):
            return word
        if word[0].isupper():
            fixed = fixed[0].upper() + fixed[1:]
        return fixed

    def apply(compound: str) -> str:
        # hyphen- and apostrophe-joined pieces each get their own look-up
        return re.sub(r"[A-Za-z\u0102\u0103\u00c2\u00e2\u00ce\u00ee\u0218\u0219\u021a\u021b']+",
                      lambda m: one(m.group(0)), compound)

    return _WORD.sub(lambda m: apply(m.group(0)), text)


def learn(lexicon: dict[str, str], text: str) -> int:
    """Remember every diacritic-bearing word form seen, keyed by its ASCII shape.

    When a shape is seen with two different correct spellings (grădina and
    grădină both fold to "gradina"), the entry is marked ambiguous and lint will
    refuse batches that use the bare shape: the author must mark it inline.
    """
    added = 0
    for word in _WORD.findall(text):
        if not any(c in DIACRITICS for c in word):
            continue
        ascii_ = word.translate(FOLD).lower()
        if ascii_ in BLACKLIST or len(ascii_) < 2:
            continue
        form = word.lower()
        seen = lexicon.get(ascii_)
        if seen is None:
            lexicon[ascii_] = form
            added += 1
        elif not seen.startswith("!") and seen != form:
            lexicon[ascii_] = "!" + seen + "|" + form
    return added


def save_lexicon(lexicon: dict[str, str], path: Path) -> None:
    path.write_text(json.dumps({v: k for k, v in sorted(lexicon.items())},
                               ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def lint(restored: str, lexicon: dict[str, str] | None = None) -> list[str]:
    """Problems in a restored string."""
    problems = []
    if re.search(r"0{3,}", restored):
        problems.append("digit collapse (0000) survived")
    if re.search(r"[{}]", restored):
        problems.append("stray brace (old token scheme)")
    if re.search(r"(?<=[a-zA-Z]);(?=[a-zA-Z])", restored):
        problems.append("stray ; (old token scheme)")
    if re.search(r"[*]", restored):
        problems.append("stray * (marker typo)")
    if re.search(r"[aAiIsStTcC][*#~]", restored):
        problems.append("unconsumed marker")
    if restored.count("`") % 2:
        problems.append("unbalanced ` quotes")
    if lexicon is not None:
        amb = ambiguous_shapes(lexicon)
        hit = {w.translate(FOLD).lower() for w in _WORD.findall(restored)
               if not any(c in DIACRITICS for c in w) and not w.isupper()}
        for shape in sorted(hit & amb):
            problems.append(f"ambiguous lexicon shape used bare: {shape} "
                            f"({lexicon[shape][1:]}) — mark it inline")
    return problems


def annotated_pairs(text: str) -> list[tuple[str, str]]:
    """Parse lines of 'word -> marked form' and verify the shapes agree."""
    pairs = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "->" not in line:
            continue
        key, _, value = line.partition("->")
        key, value = key.strip(), value.strip()
        folded = value.translate(FOLD).lower()
        if folded != key.lower():
            print(f"skipped (shape mismatch): {line!r}")
            continue
        if not any(c in DIACRITICS for c in value):
            print(f"skipped (no diacritic added): {line!r}")
            continue
        pairs.append((key.lower(), value.lower()))
    return pairs


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cmd", choices=["learn", "lint", "show", "words", "annotate"])
    ap.add_argument("files", nargs="+")
    args = ap.parse_args(argv)
    work = Path(__file__).resolve().parent.parent / "work"
    lex_path = work / "rolex.json"
    lex = load_lexicon(lex_path)
    if args.cmd == "annotate":
        added = changed = 0
        for f in args.files:
            for key, value in annotated_pairs(Path(f).read_text(encoding="utf-8")):
                if lex.get(key) == value:
                    continue
                if lex.setdefault(key, value) != value:
                    changed += 1
                else:
                    added += 1
        save_lexicon(lex, lex_path)
        print(f"annotate: +{added} new, {changed} conflicts kept, {len(lex)} total")
        return 0
    if args.cmd == "learn":
        added = 0
        for f in args.files:
            data = json.loads(Path(f).read_text(encoding="utf-8"))
            blob = []
            for v in data.values():
                blob.append(v["target"] if isinstance(v, dict) else str(v))
                if isinstance(v, dict) and v.get("note"):
                    blob.append(v["note"])
            added += learn(lex, "\n".join(blob))
        save_lexicon(lex, lex_path)
        print(f"lexicon: +{added} wordforms, {len(lex)} total")
        return 0
    uncovered: set[str] = set()
    bad = 0
    for f in args.files:
        data = json.loads(Path(f).read_text(encoding="utf-8"))
        for k, v in sorted(data.items(), key=lambda kv: int(kv[0])):
            pairs = ([(v, "target")] if isinstance(v, str) else
                     [(v.get("target", ""), "target"), (v.get("note", ""), "note")])
            for text, field in pairs:
                if not text:
                    continue
                out = restore(text, lex)
                if args.cmd == "show":
                    print(f'--- [{k}].{field} {out}')
                for p in lint(out, lex):
                    print(f"{f} [{k}].{field}: {p}")
                    bad += 1
                if args.cmd == "words":
                    for w in _WORD.findall(out):
                        if w.isupper() or any(c in DIACRITICS for c in w):
                            continue
                        folded = w.translate(FOLD).lower()
                        if folded in BLACKLIST or folded in lex:
                            continue
                        uncovered.add(folded)
    if args.cmd == "words":
        for w in sorted(uncovered):
            print(w)
        print(f"# {len(uncovered)} uncovered shapes", file=sys.stderr)
        return 0
    if args.cmd == "lint":
        print("lint: ok" if not bad else f"lint: {bad} problem(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

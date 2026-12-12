"""Report Latin-script residue in a target: toned pinyin and non-target graphies.

Some Chinese novel sites stand certain characters in with their pinyin instead
(láng for 浪, qíng for 情, xing for 性…), so a target written alongside such a
source can carry a toned vowel — a sign no other check sees, because the
letters are Latin already and `bitext_checks.cjk_residue_problems` passes them.
The graphy check catches the other Latin slip: a sedilă where the target
language writes the comma-below.

Every function takes loaded segments and returns a list of problems, empty when
nothing is; the caller counts them and decides what they mean.
"""

import re

# Vowels carrying a pinyin tone mark, plus the grave/acute accents another
# Latin-script language might leave behind. Romanian ă â î ș ț are deliberately
# absent — they carry no tone and are the target's own letters.
TONED_VOWEL = re.compile(r"[āēīōūǎěǐǒǔǖǘǚǜàáèéìíòóùúý]")

# Sedilă forms, which stand where a target language writes the comma-below.
SEDILA = re.compile(r"[ŞŢşţ]")


def toned_vowel_problems(segments: list[dict], pattern: re.Pattern = TONED_VOWEL) -> list[str]:
    """Report any target holding a toned vowel — usually pinyin left untranslated."""
    problems: list[str] = []
    for segment in segments:
        for match in pattern.finditer(segment.get("target", "")):
            problems.append(f"#{segment['n']}: toned vowel «{match.group()}» in the target")
    return problems


def sedila_problems(segments: list[dict], pattern: re.Pattern = SEDILA) -> list[str]:
    """Report any target spelled with a sedilă where the comma-below is written."""
    problems: list[str] = []
    for segment in segments:
        found = sorted({m.group() for m in pattern.finditer(segment.get("target", ""))})
        if found:
            problems.append(f"#{segment['n']}: sedilă «{''.join(found)}» — comma-below expected")
    return problems

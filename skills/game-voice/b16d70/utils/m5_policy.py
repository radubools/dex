"""The M5-TTS language policy for spoken captions, as data a package can check itself with."""
import re

_CJK = re.compile(r"[一-鿿]")
_LAT = re.compile(r"[A-Za-z]")
_TONE = re.compile(r"[āáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜü]")
_PINYIN = re.compile(
    r"\b(heng|pie|piě|shu|shǔ|dian|diǎn|ti|tí|na|nà|zhe|zhé|gou|gōu|wan|wān|zhe|"
    r"yi|yī|er|èr|san|sān|si|sì|wu|wǔ|liu|liù|qi|qī|ba|bā|jiu|jiǔ|shi|shí|"
    r"piězhé|shùtí|héngzhétí|shùzhé|shùgōu|héngzhégōu|shùwāngōu|piědiǎn|héngpiě)\b",
    re.IGNORECASE,
)


def m5_problems(words: str) -> list[dict]:
    """One spoken text's M5-TTS language-policy problems, as a list; [] when clean.

    M5 takes one language per sentence: a Chinese character inside an English
    sentence slips, a lone character between English phrases picks up a stray
    syllable, so words must be whole sentences of one language each. Also flags
    pinyin read aloud instead of the character it romanises (tone marks or the
    stroke-name syllables), and raw ``[[story links]]`` or ``{runtime slots}``
    left in the words. Returns ``{"kind", ...}`` dicts for the caller to read.
    """
    problems = []
    for sent in re.split(r"[。！？；.!?]\s*|\n", words or ""):
        if _CJK.search(sent) and _LAT.search(sent):
            problems.append({"kind": "mixed", "sentence": sent.strip()})
    m = _TONE.search(words or "")
    if m:
        problems.append({"kind": "tone-mark", "match": m.group(0)})
    for m in _PINYIN.finditer(words or ""):
        problems.append({"kind": "pinyin", "match": m.group(0)})
    if "[[" in (words or "") or re.search(r"\{[^}]*\}", words or ""):
        problems.append({"kind": "marker", "words": (words or "")[:80]})
    return problems

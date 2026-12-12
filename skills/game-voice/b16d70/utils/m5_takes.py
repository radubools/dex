"""What the M5-TTS engine will actually say for a caption's words, checked against its own splitting."""
import re

_CJK = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")
_LATIN = re.compile(r"[A-Za-z]+")
_SENT_END = "。！？!?；;\n"


def _is_cjk(ch: str) -> bool:
    c = ord(ch)
    return (0x3000 <= c <= 0x303F or 0x3040 <= c <= 0x30FF
            or 0x3400 <= c <= 0x4DBF or 0x4E00 <= c <= 0x9FFF
            or 0xAC00 <= c <= 0xD7AF or 0xF900 <= c <= 0xFAFF
            or 0xFF00 <= c <= 0xFFEF)


def _is_cjk_punct(ch: str) -> bool:
    c = ord(ch)
    return 0x3000 <= c <= 0x303F or 0xFF00 <= c <= 0xFFEF or c == 0x2026


def language_runs(text: str, min_words: int = 3):
    """The engine's languageRuns: the runs a text is said in, each in its own language.

    A Python mirror of engine/src/audio/m5/runtime.js: consecutive Chinese
    characters form one 'Chinese' run, everything else 'English' runs; CJK
    punctuation joins the run around it; a digits-only run joins the Chinese
    beside it; an English run shorter than ``min_words`` words joins a
    neighbour (the run before it when that is English, else the one after,
    taking a lone short Chinese run into English with it) because the model
    rambles over one-word takes.
    """
    runs = []
    cur, cur_cjk = "", None
    for ch in text:
        if cur and _is_cjk_punct(ch):
            cur += ch
            continue
        k = _is_cjk(ch)
        if cur_cjk is None or k == cur_cjk:
            cur += ch
            cur_cjk = k
        else:
            runs.append({"text": cur, "lang": "Chinese" if cur_cjk else "English"})
            cur, cur_cjk = ch, k
    if cur:
        runs.append({"text": cur, "lang": "Chinese" if cur_cjk else "English"})
    kept = [r for r in runs if re.search(r"[\w]", r["text"])]
    joined = []
    i = 0
    while i < len(kept):
        r = kept[i]
        if re.fullmatch(r"[\d\s,.:;·、．]+", r["text"]):
            prev = joined[-1] if joined else None
            nxt = kept[i + 1] if i + 1 < len(kept) else None
            if prev and prev["lang"] == "Chinese":
                prev["text"] += r["text"]
                i += 1
                continue
            if nxt and _is_cjk(nxt["text"][0]):
                joined.append({"text": r["text"] + nxt["text"], "lang": nxt["lang"]})
                i += 2
                continue
        joined.append(r)
        i += 1
    out = []
    for i, r in enumerate(joined):
        prev = out[-1] if out else None
        nxt = joined[i + 1] if i + 1 < len(joined) else None
        words = len(r["text"].split())
        if r["lang"] == "English" and words < min_words:
            if prev and prev["lang"] == "English":
                prev["text"] += r["text"]
                continue
            if nxt and nxt["lang"] == "Chinese" and len(nxt["text"]) <= 4:
                nxt["text"] = r["text"] + nxt["text"]
                nxt["lang"] = "English"
                continue
            if nxt and nxt["lang"] == "English":
                nxt["text"] = r["text"] + nxt["text"]
                continue
        out.append(r)
    return out


def split_text_pos(text: str, max_chars: int = 80):
    """The engine's splitText with positions: [(segment, start, end_exclusive)].

    A run is synthesised one segment at a time, cut at a sentence end
    (。！？!?；; or a newline) or every ``max_chars`` characters — the latter
    can fall inside a word, which is what ``take_problems`` flags.
    """
    cuts = []
    start = count = 0
    for i, ch in enumerate(text):
        count += 1
        if count >= max_chars or ch in _SENT_END:
            cuts.append((text[start:i + 1], start, i + 1))
            start, count = i + 1, 0
    if start < len(text):
        cuts.append((text[start:], start, len(text)))
    return cuts


def take_problems(words: str, min_words: int = 3, max_chars: int = 80) -> list[dict]:
    """The M5-TTS take problems of one caption's words, as a list; [] when clean.

    Mirrors what the engine's ``stream()`` will synthesise — ``languageRuns``
    then ``splitText`` — and flags the takes M5 reads badly: a take mixing
    Chinese and English (the embedded character is the part that slips), an
    English take under ``min_words`` words said alone (the model rambles over
    one-word takes), and a segment boundary that falls inside a word (the
    ``max_chars`` cut). Complements ``m5_policy.m5_problems``, which checks
    the sentence-level language policy and pinyin; this one checks the
    engine's own splitting of the words as they will be said.
    """
    problems = []
    for run in language_runs(words or "", min_words):
        cuts = split_text_pos(run["text"], max_chars)
        for j, (seg, s, e) in enumerate(cuts):
            has_cjk = any(_is_cjk(c) for c in seg)
            letters = _LATIN.findall(seg)
            if has_cjk and letters:
                problems.append({"kind": "mixed-take", "take": seg.strip()})
            elif not has_cjk and letters and len(seg.split()) < min_words:
                problems.append({"kind": "short-take", "take": seg.strip(),
                                 "words": len(seg.split())})
            if j + 1 < len(cuts):
                prev_ch = run["text"][e - 1] if e > 0 else ""
                next_ch = run["text"][e] if e < len(run["text"]) else ""
                if prev_ch.isalnum() and next_ch.isalnum():
                    around = (run["text"][max(0, e - 10):e] + "|"
                              + run["text"][e:e + 10])
                    problems.append({"kind": "mid-word-cut", "around": around})
    return problems

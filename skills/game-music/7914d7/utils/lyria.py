"""Background music from Google's Lyria (Gemini API), cut into seamless game loops.

Lyria writes a whole piece of music from a text prompt: real instruments, real
playing, far beyond what the procedural composer (`compose`) can do. What it
does not give a game is a loop: a piece has an intro and an ending, and one
mixed track rather than stems. This module asks Lyria for the music, then finds
a stretch inside it whose end sounds like its start, cuts it there, and
crossfades the seam, so the game can loop it forever:

    from utils import lyria
    rep = lyria.build_track("story-history-founding", "out/story-history-founding",
                            prompt=lyria.prompt(scene="the founding of Rome ...", mood="mythic, hopeful"),
                            mood="mythic", bpm=84)

`build_track` writes the package (WAV + Ogg Opus, `manifest.json`, a
spectrogram preview, the raw takes under `source/`) and returns
`catalog.validate_package`. The manifest's `stems` has one stem, `calm`: a
Lyria track plays at every intensity (the engine adds a stem once the
intensity reaches its level, and `calm` is level 0).

Needs a Gemini API key with billing (Lyria has no free tier; about $0.08 a
track for `lyria-3.5`, $0.04 for a 30-second `lyria-3-clip-preview`): the
`GEMINI_API_KEY` environment variable, else `api_key` in `~/.dex/gemini.json`.
Every track carries Google's inaudible SynthID watermark.
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

from . import audio as A
from . import catalog

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
API_REVISION = "2026-05-20"
#: Full pieces (up to about two minutes, WAV on request) and 30-second clips.
MODEL = "lyria-3.5"
CLIP_MODEL = "lyria-3-clip-preview"
#: List prices per request, USD (ai.google.dev pricing, Dec 2026), for the manifest.
PRICES = {"lyria-3.5": 0.08, "lyria-3-pro-preview": 0.08, "lyria-3-clip-preview": 0.04}
KEY_FILE = Path.home() / ".dex" / "gemini.json"
MUSIC_LUFS = -16.0


class LyriaError(RuntimeError):
    """Lyria could not make the track: no key, a refused prompt, or the API failed."""


# ------------------------------------------------------------------ the API ----

def api_key() -> str:
    """The Gemini API key: `GEMINI_API_KEY`, else `api_key` in ~/.dex/gemini.json."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key and KEY_FILE.exists():
        try:
            key = str(json.loads(KEY_FILE.read_text()).get("api_key", "")).strip()
        except (OSError, ValueError):
            key = ""
    if not key:
        raise LyriaError(f"no Gemini API key: set GEMINI_API_KEY or put {{\"api_key\": \"…\"}} in {KEY_FILE}")
    return key


def available() -> bool:
    """True when a key is configured (it does not spend a request to check it works)."""
    try:
        api_key()
        return True
    except LyriaError:
        return False


def _audio_blocks(node: Any) -> list[dict]:
    """Every `{"type": "audio", "data": …}` block anywhere in a response (the steps' content,
    or the SDK's `output_audio`), in order."""
    found: list[dict] = []
    if isinstance(node, dict):
        if node.get("data") and (node.get("type") == "audio" or str(node.get("mime_type", "")).startswith("audio/")):
            found.append(node)
        for k, v in node.items():
            if k != "data":
                found += _audio_blocks(v)
    elif isinstance(node, list):
        for v in node:
            found += _audio_blocks(v)
    return found


def _texts(node: Any) -> list[str]:
    out: list[str] = []
    if isinstance(node, dict):
        if node.get("type") == "text" and isinstance(node.get("text"), str):
            out.append(node["text"])
        for v in node.values():
            out += _texts(v)
    elif isinstance(node, list):
        for v in node:
            out += _texts(v)
    return out


def generate(prompt: str, model: str = MODEL, wav: bool = True, timeout: float = 300.0,
             retries: int = 3) -> tuple[bytes, str, str]:
    """One Lyria request: (audio bytes, its extension "wav" or "mp3", any text it returned).

    Costs one request (see PRICES). Retries rate limits and server errors with backoff; a
    refused prompt (safety filters: artists' names, lyrics) raises LyriaError with Google's
    message, so reword rather than retry."""
    body: dict[str, Any] = {"model": model, "input": prompt}
    if wav and model != CLIP_MODEL:
        body["response_format"] = {"type": "audio", "mime_type": "audio/wav"}
    req = urllib.request.Request(ENDPOINT, data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "Api-Revision": API_REVISION, "x-goog-api-key": api_key()})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:600]
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(5 * 2 ** attempt)
                continue
            raise LyriaError(f"Lyria {model} HTTP {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < retries:
                time.sleep(5 * 2 ** attempt)
                continue
            raise LyriaError(f"Lyria {model}: {e}") from None
    blocks = _audio_blocks(data)
    if not blocks:
        raise LyriaError(f"Lyria {model} returned no audio: {json.dumps(data)[:600]}")
    raw = base64.b64decode(blocks[0]["data"])
    ext = "wav" if raw[:4] == b"RIFF" else "mp3"
    return raw, ext, "\n".join(_texts(data))


# ------------------------------------------------------------ the prompt ----

ROMAN_INSTRUMENTS = ("lyre and cithara (plucked strings), aulos / tibia double reed pipes, "
                     "pan flute, frame drums and tambourine, low hand drums, distant cornu and tuba horns")


def prompt(scene: str, mood: str, *, instruments: str = ROMAN_INSTRUMENTS, bpm: int | None = None,
           key: str | None = None, seconds: int = 100, extra: str = "") -> str:
    """A prompt for background music under a game scene, written so the piece loops well:
    instrumental, steady energy start to end, no intro build-up, no ending or fade.

    `scene` says what the player sees and does (the story), `mood` how it should feel."""
    parts = [
        f"Instrumental background music for a calm, story-driven strategy game: {scene.strip().rstrip('.')}.",
        f"Mood: {mood}.",
        f"Instruments: {instruments}.",
        f"Tempo {bpm} BPM, steady pulse." if bpm else "A steady, unhurried pulse.",
        f"Key: {key}." if key else "",
        f"About {seconds} seconds long. Keep the same energy and texture from the first second to the last: "
        "no intro build-up, no climax, no ending, no fade-out, so it can loop seamlessly under gameplay.",
        "Sits behind spoken narration: gentle dynamics, mid-range melody, nothing sudden or piercing.",
        "Instrumental only, no vocals, no lyrics, no choir words.",
        extra,
    ]
    return " ".join(p for p in parts if p)


# ------------------------------------------------------------- the loop ----

_HOP = 1024
_WIN = 4096


def _features(x: np.ndarray) -> np.ndarray:
    """Per-frame spectral shape (log band energies, unit length): what "sounds alike" is
    measured on. Frames are `_HOP` samples apart."""
    m = A.mono(x).astype(np.float64)
    n = 1 + max(0, (len(m) - _WIN) // _HOP)
    win = np.hanning(_WIN)
    edges = np.geomspace(60, 12000, 33)
    freqs = np.fft.rfftfreq(_WIN, 1 / A.SR)
    bands = [(freqs >= lo) & (freqs < hi) for lo, hi in zip(edges[:-1], edges[1:])]
    out = np.zeros((n, len(bands)))
    for i in range(n):
        seg = m[i * _HOP: i * _HOP + _WIN]
        if len(seg) < _WIN:
            seg = np.pad(seg, (0, _WIN - len(seg)))
        p = np.abs(np.fft.rfft(seg * win)) ** 2
        out[i] = [np.log10(p[b].sum() + 1e-10) for b in bands]
    out -= out.mean(axis=1, keepdims=True)
    out /= np.linalg.norm(out, axis=1, keepdims=True) + 1e-9
    return out


def _body(x: np.ndarray) -> tuple[int, int]:
    """The samples between the intro's quiet start and the ending's fade: where the RMS (1 s
    windows) is within 9 dB of the piece's median."""
    m = A.mono(x)
    w = A.SR
    rms = np.array([np.sqrt(np.mean(m[i:i + w] ** 2) + 1e-12) for i in range(0, max(1, len(m) - w), w // 4)])
    db = 20 * np.log10(rms)
    loud = np.nonzero(db > np.median(db) - 9)[0]
    if not len(loud):
        return 0, len(x)
    return int(loud[0] * w // 4), int(min(len(x), loud[-1] * w // 4 + w))


def find_loop(x: np.ndarray, min_seconds: float = 40.0, match_seconds: float = 3.0,
              skip_seconds: float = 4.0) -> dict:
    """Where to cut `x` so it loops: {start, end, score} in samples, `score` the similarity
    (cosine, 1 = identical) of the `match_seconds` after `start` and after `end`.

    Searches starts in the first third of the body (past its first `skip_seconds`, which
    are often an intro) and ends at least `min_seconds` later, before the ending's fade;
    then slides the end within one frame to the sample where the waveforms line up best,
    so the crossfade joins in phase."""
    f = _features(x)
    b0, b1 = _body(x)
    k = max(1, int(match_seconds * A.SR / _HOP))
    s_lo = (b0 + int(skip_seconds * A.SR)) // _HOP
    s_hi = max(s_lo + 1, (b0 + (b1 - b0) // 3) // _HOP)
    e_hi = (b1 - int(match_seconds * A.SR) - A.SR) // _HOP
    min_len = int(min_seconds * A.SR / _HOP)
    s_hi = min(s_hi, len(f) - k)
    e_hi = min(e_hi, len(f) - k)
    e_lo = s_lo + min_len
    if s_hi <= s_lo or e_hi <= e_lo:
        raise ValueError(f"no loop of {min_seconds:g} s fits in a {len(x) / A.SR:.1f} s body; "
                         "ask Lyria for a longer piece or lower min_seconds")
    # score[s, e] = mean over i < k of sim[s + i, e + i]: running sums along the diagonals.
    rows = f[s_lo:s_hi + k].astype(np.float32)
    cols = f[e_lo:e_hi + k].astype(np.float32)
    sim = rows @ cols.T
    run = np.zeros((sim.shape[0] + 1, sim.shape[1] + 1), np.float32)
    for i in range(sim.shape[0]):
        run[i + 1, 1:] = run[i, :-1] + sim[i]
    ns, ne = s_hi - s_lo, e_hi - e_lo
    score_m = (run[k:k + ns, k:k + ne] - run[:ns, :ne]) / k
    # Only ends at least min_len after their start.
    si = np.arange(ns)[:, None] + s_lo
    ei = np.arange(ne)[None, :] + e_lo
    score_m = np.where(ei - si >= min_len, score_m, -2.0)
    i, j = np.unravel_index(int(np.argmax(score_m)), score_m.shape)
    score, s, e = float(score_m[i, j]), int(s_lo + i), int(e_lo + j)
    if score <= -2.0:
        raise ValueError(f"no loop of {min_seconds:g} s fits in a {len(x) / A.SR:.1f} s body; "
                         "ask Lyria for a longer piece or lower min_seconds")
    start, end = s * _HOP, e * _HOP
    # Phase: the end where the next 250 ms correlates best with the start's (long enough to
    # tell beats apart, not just waveform cycles).
    m = A.mono(x)
    ref = m[start:start + A.SR // 4]
    lags = range(-_HOP, _HOP + 1, 2)
    corr = [float(np.dot(ref, m[end + d:end + d + len(ref)])) if 0 <= end + d and end + d + len(ref) <= len(m) else -np.inf
            for d in lags]
    end += list(lags)[int(np.argmax(corr))]
    return {"start": int(start), "end": int(end), "score": round(score, 4)}


def make_loop(x: np.ndarray, start: int, end: int, crossfade: float = 1.5) -> np.ndarray:
    """`x[start:end]` as a seamless loop: the music after `end` crossfades into the start."""
    xf = min(A.n_samples(crossfade), len(x) - end)
    return A.make_loop(x[start:end + xf], end - start, crossfade=xf / A.SR)


def estimate_bpm(x: np.ndarray, lo: float = 60.0, hi: float = 160.0) -> float:
    """Tempo from the autocorrelation of the spectral flux (rough, and it may halve or double:
    informational, next to the BPM the prompt asked for)."""
    m = A.mono(x)
    hop, n_fft = 512, 2048
    win = np.hanning(n_fft)
    n = max(0, (len(m) - n_fft) // hop)
    if n < 4:
        return 0.0
    spec = np.array([np.abs(np.fft.rfft(m[i * hop:i * hop + n_fft] * win)) for i in range(n)])
    flux = np.maximum(0, np.diff(np.log1p(100 * spec), axis=0)).sum(axis=1)
    flux -= flux.mean()
    ac = np.correlate(flux, flux, "full")[len(flux) - 1:]
    fps = A.SR / hop
    lags = np.arange(int(fps * 60 / hi), min(len(ac) - 1, int(fps * 60 / lo)) + 1)
    lag = lags[int(np.argmax(ac[lags]))]
    return round(60 * fps / lag, 1)


# --------------------------------------------------------- the package ----

def build_track(name: str, out_dir: str | Path, prompt: str, mood: str, *, bpm: float | None = None,
                model: str = MODEL, takes: int = 1, min_seconds: float = 40.0, crossfade: float = 1.5,
                story: str | None = None, previews: bool = True, source: str | Path | None = None) -> dict:
    """Ask Lyria for `takes` pieces, loop the one that loops best, and package it as kind
    "music" in `out_dir`; returns `catalog.validate_package` (with the loop's facts added
    under `lyria`).

    Each take costs a request (PRICES). The raw takes stay in `source/` (not listed in the
    manifest's files, so the game never pulls them). `source` loops an audio file you
    already have instead of calling Lyria (a take from an earlier run: no cost).
    `bpm` is what the prompt asked for; the manifest records the measured tempo too."""
    out = Path(out_dir)
    (out / "source").mkdir(parents=True, exist_ok=True)
    candidates = []
    if source is not None:
        candidates.append((Path(source), ""))
    else:
        for t in range(1, takes + 1):
            raw, ext, text = generate(prompt, model=model)
            path = out / "source" / f"{name}-take{t}.{ext}"
            path.write_bytes(raw)
            candidates.append((path, text))
    best = None
    for path, text in candidates:
        x = A.decode(path)
        try:
            cut = find_loop(x, min_seconds=min_seconds)
        except ValueError as e:
            print(f"{path.name}: {e}")
            continue
        if best is None or cut["score"] > best[2]["score"]:
            best = (path, x, cut, text)
    if best is None:
        raise LyriaError(f"no take was long enough to loop {min_seconds:g} s; ask for a longer piece")
    path, x, cut, text = best
    loop = make_loop(x, cut["start"], cut["end"], crossfade)
    loop = A.master(loop, lufs=MUSIC_LUFS, ceiling_db=-1.0, loop=True)
    wav, ogg = A.write_pair(out / name, loop)
    m = A.measure(loop, loop=True)
    measured = estimate_bpm(loop)
    if previews:
        A.spectrogram_png(loop, out / "previews" / f"{name}.png")
    lyria_info = {
        "model": model, "prompt": prompt, "takes": len(candidates), "chosen": path.name,
        "loop_from_s": round(cut["start"] / A.SR, 3), "loop_to_s": round(cut["end"] / A.SR, 3),
        "loop_match": cut["score"], "crossfade_s": crossfade, "text": text[:2000],
        "cost_usd": 0 if source is not None else round(PRICES.get(model, 0.08) * len(candidates), 2),
        "synthid": True,
    }
    stem = {"wav": wav.name, "ogg": ogg.name, "lufs": m["lufs"], "peak_db": m["peak_db"],
            "seam_ratio": m["seam"]["ratio"]}
    catalog.write_manifest(
        out, name=name, kind="music", files=[wav.name, ogg.name], mood=mood, loop=True,
        bpm=bpm or measured, bpm_measured=measured, duration=round(len(loop) / A.SR, 4),
        sample_rate=A.SR, channels=2, loop_start=0, loop_end=len(loop),
        stems={"calm": stem}, stem_order=["calm"],
        layering="single stem: Lyria makes one mixed piece, so it plays at every intensity.",
        lufs=m["lufs"], peak_db=m["peak_db"], target_lufs=MUSIC_LUFS, centroid_hz=m["centroid_hz"],
        seam=m["seam"], source="lyria", lyria=lyria_info, **({"story": story} if story else {}))
    rep = catalog.validate_package(out)
    rep["lyria"] = {k: lyria_info[k] for k in ("chosen", "loop_from_s", "loop_to_s", "loop_match", "cost_usd")}
    return rep

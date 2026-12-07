"""Checks for the Lyria flow, offline: no request is ever sent (generate is replaced)."""

from __future__ import annotations

import base64
import io
import json
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from utils import audio as A  # noqa: E402
from utils import lyria  # noqa: E402

PERIOD = 6.0  # seconds: the synthetic piece repeats every 6 s


def piece(seconds: float = 80.0, intro: float = 6.0, outro: float = 8.0, seed: int = 1) -> np.ndarray:
    """A stand-in for a Lyria piece: a 6-second phrase (chords, a melody, a pulse) repeated,
    a quiet fade-in intro and a fade-out ending, plus a little noise so no two repeats are
    sample-identical."""
    r = np.random.default_rng(seed)
    t = np.arange(int(seconds * A.SR)) / A.SR
    ph = t % PERIOD
    notes = np.array([220.0, 261.6, 329.6, 293.7, 246.9, 196.0])
    f = notes[(ph // 1.0).astype(int)]
    x = 0.25 * np.sin(2 * np.pi * f * t) + 0.12 * np.sin(2 * np.pi * 2 * f * t + 1)
    x += 0.15 * np.exp(-((ph % 0.5) * 30)) * np.sin(2 * np.pi * 90 * t)  # 120 BPM pulse
    x += 0.003 * r.standard_normal(len(t))
    env = np.clip(t / intro, 0.05, 1) * np.clip((seconds - t) / outro, 0, 1)
    return A.stereo(x * env)


def wav_bytes(x: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(A.SR)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def test_find_loop_cuts_whole_phrases_inside_the_body() -> None:
    x = piece()
    cut = lyria.find_loop(x, min_seconds=30)
    length = (cut["end"] - cut["start"]) / A.SR
    assert cut["score"] > 0.95
    assert length >= 30
    # A whole number of phrases, to within a few milliseconds.
    assert abs(length / PERIOD - round(length / PERIOD)) * PERIOD < 0.01
    assert cut["start"] / A.SR >= 6 and cut["end"] / A.SR <= 80 - 8


def test_the_loop_is_seamless_and_mastered() -> None:
    x = piece()
    cut = lyria.find_loop(x, min_seconds=30)
    loop = A.master(lyria.make_loop(x, cut["start"], cut["end"]), lufs=-16, ceiling_db=-1, loop=True)
    m = A.measure(loop, loop=True)
    assert m["seam"]["ok"], m["seam"]
    assert m["peak_db"] <= -0.9 and abs(m["lufs"] + 16) < 1.0


def test_too_short_a_piece_says_so() -> None:
    with pytest.raises(ValueError, match="no loop"):
        lyria.find_loop(piece(seconds=20, intro=2, outro=2), min_seconds=40)


def test_estimate_bpm() -> None:
    bpm = lyria.estimate_bpm(piece())
    assert min(abs(bpm - 120), abs(bpm - 60)) < 3, bpm


def test_build_track_packages_one_calm_stem(tmp_path, monkeypatch) -> None:
    calls = []

    def fake(prompt, model=lyria.MODEL, **kw):
        calls.append((prompt, model))
        return wav_bytes(piece(seed=len(calls))), "wav", "[Verse] instrumental"
    monkeypatch.setattr(lyria, "generate", fake)
    rep = lyria.build_track("story-test", tmp_path / "story-test", prompt="calm lyre", mood="calm",
                            bpm=120, takes=2, min_seconds=30)
    assert rep["ok"], rep
    assert len(calls) == 2
    man = json.loads((tmp_path / "story-test" / "manifest.json").read_text())
    assert man["kind"] == "music" and man["loop"] is True and man["stem_order"] == ["calm"]
    assert man["stems"]["calm"]["ogg"] == "story-test.ogg" and man["files"] == ["story-test.wav", "story-test.ogg"]
    assert man["loop_end"] == len(A.read_wav(tmp_path / "story-test" / "story-test.wav"))
    assert man["seam"]["ok"] and man["source"] == "lyria" and man["lyria"]["cost_usd"] == 0.16
    assert sorted(p.name for p in (tmp_path / "story-test" / "source").iterdir()) == ["story-test-take1.wav", "story-test-take2.wav"]
    # A take already on disk loops again for nothing.
    calls.clear()
    rep2 = lyria.build_track("story-test", tmp_path / "again", prompt="calm lyre", mood="calm", min_seconds=30,
                             source=tmp_path / "story-test" / "source" / "story-test-take1.wav")
    assert rep2["ok"] and calls == [] and rep2["lyria"]["cost_usd"] == 0


def test_generate_sends_the_request_and_reads_the_audio(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    sent = {}
    body = {"steps": [{"type": "model_output", "content": [
        {"type": "text", "text": "A calm piece"}, {"type": "audio", "data": base64.b64encode(b"RIFF....WAVE").decode()}]}]}

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def urlopen(req, timeout=0):
        sent["url"], sent["headers"], sent["body"] = req.full_url, dict(req.headers), json.loads(req.data)
        return Resp(json.dumps(body).encode())
    monkeypatch.setattr(lyria.urllib.request, "urlopen", urlopen)
    raw, ext, text = lyria.generate("calm lyre")
    assert raw.startswith(b"RIFF") and ext == "wav" and text == "A calm piece"
    assert sent["url"] == lyria.ENDPOINT and sent["headers"]["X-goog-api-key"] == "test-key"
    assert sent["body"] == {"model": "lyria-3.5", "input": "calm lyre", "response_format": {"type": "audio", "mime_type": "audio/wav"}}


def test_the_key_comes_from_the_environment_or_the_file(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(lyria, "KEY_FILE", tmp_path / "gemini.json")
    assert not lyria.available()
    with pytest.raises(lyria.LyriaError, match="no Gemini API key"):
        lyria.api_key()
    (tmp_path / "gemini.json").write_text('{"api_key": "from-file"}')
    assert lyria.api_key() == "from-file"


def test_the_prompt_asks_for_a_loopable_instrumental() -> None:
    p = lyria.prompt("the founding of Rome", "mythic", bpm=84)
    assert "Instrumental only, no vocals" in p and "84 BPM" in p and "no fade-out" in p and "lyre" in p


def test_a_scene_ending_in_a_full_stop_gets_one() -> None:
    p = lyria.prompt("Dawn over the Palatine hill.", "calm")
    assert "Palatine hill. Mood" in p and ".." not in p

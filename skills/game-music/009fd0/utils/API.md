## `compose`

A small seeded procedural composer for game music: seamless loops in layered

- `SCALES` — constant
- `PITCH` — constant
- `ROMAN` — constant
- `STEMS` — constant
- `MUSIC_LUFS` — constant
- `STINGER_LUFS` — constant
- `CEILING_DB` — constant
- `STEM_BALANCE` — constant
- `class Note` — One event: start and length in beats, MIDI pitch (ignored for drums), velocity, instrument, pan.
- `class Song` — A composed loop: its parameters and the notes of each stem.
- `class Key` — A key: tonic pitch class and a 7-note scale, with degree <-> MIDI helpers.
- `melody(key: Key, chords: list[int], meter: int, r: np.random.Generator, inst: str, register: tuple[int, int], density: float=0.5) -> list[Note]` — Motif-based melody over one chord per bar: phrases of 4 bars as A, A', B, A'' + cadence.
- `voicing(key: Key, chords: list[int], lo: int=52, hi: int=69) -> list[list[int]]` — Close voice-led triad voicings for a progression, kept between `lo` and `hi`.
- `compose_song(mood: str='title', bpm: float | None=None, bars: int | None=None, seed: int=0, root: str | None=None, scale: str | None=None, meter: int | None=None, **overrides) -> Song` — Compose a loop for `mood` (see `MOODS`); any preset field can be overridden by keyword.
- `render_song(song: Song) -> tuple[np.ndarray, dict[str, np.ndarray]]` — Render a song's stems (exact loop length, wrap-around tails and reverb) and their mix, mastered together.
- `write_midi(path: str | Path, song: Song, ppq: int=480) -> Path` — Write the song as a type-1 Standard MIDI File, one track per stem+instrument (drums on channel 10).
- `build_track(name: str, out_dir: str | Path, mood: str='title', bpm: float | None=None, bars: int | None=None, seed: int=0, midi: bool=True, previews: bool=True, **overrides) -> dict` — Compose, render and package a looping track with stems; returns `catalog.validate_package`.
- `STINGERS` — constant
- `stinger(kind: str, seed: int=0, root: str='D') -> np.ndarray` — A short non-looping musical cue: "wave-incoming", "building-complete", "victory" or "defeat".
- `build_stinger(name: str, out_dir: str | Path, kind: str, seed: int=0, root: str='D') -> dict` — Package one stinger (`<name>.wav/.ogg`, kind "music", loop false); returns `catalog.validate_package`.
- `STARTER_TRACKS` — constant
- `build_all(out_root: str | Path, seed: int=0) -> dict` — Build the starter tracks and all stingers into `<out_root>/<name>/`; returns `{name: report}`.
- `song_dict(song: Song) -> dict` — A JSON-able view of a song (parameters and every note).

## `instruments`

Instrument timbres for procedural game music, built on `audio` (from game-sfx).

- `NYQ` — constant
- `pluck(freq: float, dur: float, vel: float=0.8) -> np.ndarray` — Plucked string (harp / guitar-ish): bright attack, upper partials die first.
- `marimba(freq: float, dur: float, vel: float=0.8) -> np.ndarray` — Wooden bar: strong fundamental, 4x and 10x partials, soft mallet click.
- `bell(freq: float, dur: float, vel: float=0.8) -> np.ndarray` — Glockenspiel / celesta bell: inharmonic sparkle, long shimmering decay.
- `music_box(freq: float, dur: float, vel: float=0.8) -> np.ndarray` — Music-box tine: pure, bright and short.
- `pad(freq: float, dur: float, vel: float=0.6) -> np.ndarray` — Warm synth pad: detuned saws through a soft lowpass, slow swell.
- `strings(freq: float, dur: float, vel: float=0.7) -> np.ndarray` — String section (legato): bowed saws, delayed vibrato, gentle bite.
- `spiccato(freq: float, dur: float, vel: float=0.7) -> np.ndarray` — Short bowed strings for ostinatos: quick bite, no sustain.
- `bass(freq: float, dur: float, vel: float=0.8) -> np.ndarray` — Round plucked bass (upright-ish): sine body with a short harmonic thumb.
- `synth_bass(freq: float, dur: float, vel: float=0.8) -> np.ndarray` — Driving saw bass for combat: filter snaps open on each note, slight drive.
- `brass(freq: float, dur: float, vel: float=0.8) -> np.ndarray` — Brass section: saws whose brightness swells with the attack.
- `flute(freq: float, dur: float, vel: float=0.7) -> np.ndarray` — Breathy flute / whistle lead.
- `choir(freq: float, dur: float, vel: float=0.6) -> np.ndarray` — Soft 'ooh' choir pad.
- `PITCHED` — constant
- `kick(vel: float=0.9, seed: int=0) -> np.ndarray` — Kick drum: pitch-dropping sine thump with a click.
- `snare(vel: float=0.8, seed: int=0) -> np.ndarray` — Snare: tone plus bright rattle.
- `brush(vel: float=0.5, seed: int=0) -> np.ndarray` — Brushed snare swish for gentle grooves.
- `hat(vel: float=0.6, seed: int=0) -> np.ndarray` — Closed hi-hat.
- `open_hat(vel: float=0.6, seed: int=0) -> np.ndarray` — Open hi-hat.
- `crash(vel: float=0.7, seed: int=0) -> np.ndarray` — Crash cymbal wash.
- `tom(vel: float=0.8, seed: int=0, freq: float=110.0) -> np.ndarray` — Tom: pitched membrane thump.
- `taiko(vel: float=0.9, seed: int=0) -> np.ndarray` — Big low drum for the boss: long boom, skin slap.
- `shaker(vel: float=0.4, seed: int=0) -> np.ndarray` — Shaker grain.
- `clap(vel: float=0.7, seed: int=0) -> np.ndarray` — Hand clap: three quick bursts and a tail.
- `woodblock(vel: float=0.6, seed: int=0) -> np.ndarray` — Wood block tick.
- `sleigh(vel: float=0.6, seed: int=0) -> np.ndarray` — Sleigh-bell shake: a cluster of tiny jingles.
- `DRUMS` — constant
- `GM_PROGRAM` — constant
- `GM_DRUM` — constant
- `note(name: str, midi: float, dur: float, vel: float=0.8) -> np.ndarray` — A pitched note (mono, read-only, cached on rounded duration/velocity).
- `hit(name: str, vel: float=0.8, seed: int=0) -> np.ndarray` — A drum hit (mono, read-only, cached); `seed` 0-3 gives slightly different takes.
- `names() -> dict` — The instrument names: `{"pitched": [...], "drums": [...]}`.

## `lyria`

Background music from Google's Lyria (Gemini API), cut into seamless game loops.

- `ENDPOINT` — constant
- `API_REVISION` — constant
- `MODEL` — constant
- `CLIP_MODEL` — constant
- `PRICES` — constant
- `KEY_FILE` — constant
- `MUSIC_LUFS` — constant
- `class LyriaError` — Lyria could not make the track: no key, a refused prompt, or the API failed.
- `api_key() -> str` — The Gemini API key: `GEMINI_API_KEY`, else `api_key` in ~/.dex/gemini.json.
- `available() -> bool` — True when a key is configured (it does not spend a request to check it works).
- `generate(prompt: str, model: str=MODEL, wav: bool=True, timeout: float=300.0, retries: int=3) -> tuple[bytes, str, str]` — One Lyria request: (audio bytes, its extension "wav" or "mp3", any text it returned).
- `ROMAN_INSTRUMENTS` — constant
- `prompt(scene: str, mood: str, *, instruments: str=ROMAN_INSTRUMENTS, bpm: int | None=None, key: str | None=None, seconds: int=100, extra: str='') -> str` — A prompt for background music under a game scene, written so the piece loops well:
- `find_loop(x: np.ndarray, min_seconds: float=40.0, match_seconds: float=3.0, skip_seconds: float=4.0) -> dict` — Where to cut `x` so it loops: {start, end, score} in samples, `score` the similarity
- `make_loop(x: np.ndarray, start: int, end: int, crossfade: float=1.5) -> np.ndarray` — `x[start:end]` as a seamless loop: the music after `end` crossfades into the start.
- `estimate_bpm(x: np.ndarray, lo: float=60.0, hi: float=160.0) -> float` — Tempo from the autocorrelation of the spectral flux (rough, and it may halve or double:
- `build_track(name: str, out_dir: str | Path, prompt: str, mood: str, *, bpm: float | None=None, model: str=MODEL, takes: int=1, min_seconds: float=40.0, crossfade: float=1.5, story: str | None=None, previews: bool=True, source: str | Path | None=None) -> dict` — Ask Lyria for `takes` pieces, loop the one that loops best, and package it as kind

## `music_checks`

Measure a written looping music package (mix, stems, cumulative layers) and list where it misses the gates.

- `BANDS` — constant
- `band_levels(x: np.ndarray, bands=BANDS) -> list[float]` — Mean Welch PSD in dB for each (lo, hi) band of a signal's mono sum.
- `measure_track(package: str | Path) -> dict` — Read back a looping music package and measure mix, stems and cumulative stem layers.
- `track_problems(rep: dict, ceiling_db: float=-1.0, lufs: float=-16.0, lufs_tol: float=0.5, band_spread_db: float=10.0, max_centroid_hz: float=6000.0, max_sub60_db: float=3.0, loudness_order: tuple[str, ...]=('calm', 'combat', 'tension'), mix_tol: float=4 / 32768, ogg_tol: int=2048) -> list[str]` — The gates a `measure_track` report misses, one string each; empty when it passes them all.
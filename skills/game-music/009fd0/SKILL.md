---
name: game-music
description: Game music — background tracks from Google's Lyria (Gemini API) cut into seamless loops, or composed by code (seeded composer, synthesized instruments, calm/tension/combat stems, stingers), packaged as kind "music". Requires game-sfx.
---

# Game music

Two ways to make a track, packaged the same way:

- **Lyria** (`utils.lyria`), the default for background music: Google's music
  model writes a real piece from a prompt, and the skill cuts a seamless loop
  out of it. One stem (`calm`), so it plays at every intensity.
- **Composed by code** (`utils.compose`): seeded, synthesised, no samples,
  with additive calm/tension/combat stems and stingers. Use it for stingers,
  for a track that must change with intensity, or when Lyria is unavailable
  (`lyria.available()` is False: no key).

**Requires the `game-sfx` skill enabled too** — it provides `utils.audio`,
the DSP both are built on — and game-mesh's `catalog`.

```python
from utils import lyria, compose, instruments, audio as A, catalog
```

Read `utils/API.md` for every signature.

## A story's background music, with Lyria

One track per story, named **`theme-<story name>`** (`theme-history-founding`
for `story/history-founding`), task slug `music-<story name>`, tag
`type:music`.

1. **Read the story** (its `story.json`, `previews/outline.md`, and its
   reading if it has one): where and when it happens, what the player does,
   how it should feel. Read the game's `AGENTS.md` for its setting.
2. **Write the prompt** with `lyria.prompt(scene, mood, bpm=…, key=…)`: it
   asks for an instrumental piece of steady energy with no intro and no
   ending, so it loops, quiet enough to sit under spoken captions. `scene` is
   one or two sentences of what the player sees; `mood` a few adjectives.
   Instruments default to ancient-Mediterranean ones (`ROMAN_INSTRUMENTS`);
   pass `instruments=` for another setting. Never name artists, composers,
   songs or lyrics: the safety filters refuse them.
3. **Make it:**

   ```python
   rep = lyria.build_track("theme-history-founding", ".", prompt=p, mood="mythic",
                           bpm=84, takes=2, story="history-founding")
   assert rep["ok"], rep
   ```

   `takes=2` asks twice and keeps the take that loops best (each take is
   one paid request, about $0.08; never more than 3 per track). The raw
   takes stay in `source/`; to re-cut a take without paying again pass
   `source="source/<file>"`.
4. **Check it** (below): the loop is at least 40 s (`min_seconds`), its
   `lyria.loop_match` is high (≥ 0.9 is a clean join; under 0.8 try another
   take or a prompt with a steadier texture), the seam is ok, the loudness
   is right, and the spectrogram shows no sudden change at the start or end.
   Say in your final message the prompt you used and the loop's facts.
5. **Errors:** `LyriaError` says why. No key: stop and say so in the final
   message (the operator adds one; see "Setting up Lyria"); do not fall back
   to composing silently. A refused prompt: reword it (drop names, lyrics).
   Rate limits are retried for you.

A music task makes the track only. It does not edit the story: the story
plays the track from a beat's `music` (`{"track": "theme-<story>", "intensity":
"calm"}`), which the story's own task or the game adds.

### Setting up Lyria (once, by the operator)

A Gemini API key with billing, in `GEMINI_API_KEY` or as
`{"api_key": "…"}` in `~/.dex/gemini.json` (what dex's tasks read: its server
passes no other environment through). Lyria has no free tier; the monthly
Google Cloud credits of a Google AI Pro/Ultra plan pay for it once claimed in
Google AI Studio. Every track carries Google's inaudible SynthID watermark.

## The conventions (the game relies on them)

| | |
|---|---|
| Format | 44.1 kHz stereo, 16-bit WAV + Ogg Opus (96 kbps, constrained VBR), plus a `.mid` of the notes. |
| Loop | Exactly `bars x beats_per_bar` beats: `loop_end = round(bars * meter * 60 / bpm * 44100)` samples. Loop the whole file, `loopStart = 0`, `loopEnd = loop_end / 44100`. |
| Seam | Note tails and reverb past the end are wrapped onto the start, so the last sample flows into the first. The very first play therefore starts with a little tail — fade in over ~0.5 s if that matters. |
| Stems | `<name>_calm`, `<name>_tension`, `<name>_combat`: same tempo, length and key, **additive**. Play calm; add tension; add combat. `<name>.wav` is all three summed. Start them on the same sample and crossfade gains only. A Lyria track has one stem, `calm`, which is its whole file: `stems: {"calm": …}`, `stem_order: ["calm"]`. |
| Lyria loop | Not bar-counted: the loop is the stretch of the piece whose end sounds like its start (`lyria.find_loop`), the music after the end crossfaded (1.5 s, equal power) into the start. `loop_end` is still the exact sample count. The manifest's `lyria` has the model, prompt, takes, where the loop was cut, `loop_match` and the cost. |
| Loudness | Full mix -16 LUFS (`compose.MUSIC_LUFS`); tension sits 3 LU and combat 1.5 LU under calm. One gain is shared by all stems, chosen so *every* cumulative combination peaks under -1 dBFS. Stingers -16 LUFS, peak <= -1. |
| Stingers | One-shot cues (`loop: false`): wave-incoming, building-complete, victory, defeat. Fade out, no seam. |

## Composing a track by code

```python
rep = compose.build_track("night-shift", "out/night-shift", mood="winter", bpm=96, bars=16, seed=2)
```

- `mood` picks a preset in `compose.MOODS` (title, summer, autumn, winter,
  combat, boss). Override any field by keyword: `root="Bb"`,
  `scale="mixolydian"`, `meter=3`, `prog_a=[0, 5, 3, 4]` (scale degrees,
  one chord per bar), `lead="flute"`, `light="sleigh"`, `groove="drive"`,
  `reverb=(2.0, 0.3)`, `density=0.7`, `swing=0.1`.
- New mood: add a dict to `MOODS`. Instruments: `instruments.names()`
  (pluck, marimba, bell, music_box, pad, strings, spiccato, bass,
  synth_bass, brass, flute, choir; drums kick, snare, brush, hat, open_hat,
  crash, tom_hi/lo, taiko, shaker, clap, woodblock, sleigh).
- Bars: 8 or 16 (multiples of 4 — melodies are 4-bar phrases; the second
  half is section B with its own progression). Different `seed` = new tune.
- To edit notes: `song = compose.compose_song(...)`, change `song.stems`,
  then `mix, stems = compose.render_song(song)`.
- Stinger: `compose.build_stinger("stinger-victory", out, "victory", root="D")`.
- `compose.build_all(root)` makes the starter set (title-theme,
  summer-building, autumn-building, winter-christmas, combat-layer,
  boss-theme, four stingers) in ~15 s.

`build_track` / `build_stinger` return `catalog.validate_package` — must be `ok`.

## Checking it — you cannot listen, so measure

For a Lyria track the same checks apply to its one stem, except the loop is
not bar-aligned (skip the bar formula and the in-key pitch check); check
`lyria.loop_match` and look at the spectrogram around the start and the end
for a sudden change in texture.

Manifest and `A.measure(x, loop=True)` give you:

- **duration / loop_end** exactly bar-aligned (formula above), and the
  written WAV has exactly `loop_end` samples.
- **seam.ok** on the mix *and* every stem (`ratio` <= 1.5: the step from the
  last sample to the first is no bigger than an ordinary step).
- **peak_db** <= -1 for the mix, every stem, calm+tension; **clipped** = 0.
- **lufs** ~ -16 for the mix (lower only when the peak ceiling bound);
  stem LUFS ordered calm > combat > tension as above.
- **centroid_hz** and band balance: a mix should fall off gently above
  1 kHz (Welch PSD bands within ~10 dB of each other from 60 Hz to 1 kHz).
  Huge energy under 60 Hz = muddy; a 6 kHz+ centroid = hats/bells too loud.
- **Pitch**: every non-drum note is in the key (`compose.Key`); instruments
  are tuned (A4 = 440 Hz).
- **Look at it.** `previews/<name>.png` (spectrogram + waveform): bar-regular
  structure, bass line visible under 200 Hz, melody above 500 Hz, no red
  (full-scale) in the waveform strip.

## Reaching the game

A task's deliverable is the validated package in its task directory. Games
pull packages from dex themselves (see game-mesh, "How a package reaches a
game", and each game's `AGENTS.md`); a task does not export unless its brief
asks, and then always with an explicit `game_root`.

In the game the package lands in `public/assets/music/<name>/`. The manifest carries `bpm`, `bars`, `beats_per_bar`,
`key`, `progression`, `sections`, `loop`, `loop_start`/`loop_end` (samples),
`duration`, `mood`, `stems` (files + LUFS + peak per layer), `stem_order`.

Sound effects are the `game-sfx` skill.

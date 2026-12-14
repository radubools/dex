"""What counts as a generated artifact, and what is scratch lying beside it.

Split out of `watcher.py` so the runner can ask the same question without
importing it: the watcher reaches the queue, and the queue reaches the runner,
so a runner that imported the watcher would close that loop.
"""

from __future__ import annotations

from pathlib import Path

#: Manim and pytest churn through scratch files; those are not artifacts.
IGNORED_PARTS = {
    "media", "__pycache__", ".pytest_cache", "partial_movie_files", ".git",
    # Per-cue narration audio, joined into one track before it is delivered.
    ".cues",
}
IGNORED_SUFFIXES = {".pyc", ".tmp", ".part", ".swp"}

KINDS = {
    ".py": "code", ".md": "markdown", ".json": "manifest",
    ".gif": "animation", ".png": "image", ".mp4": "video", ".svg": "image",
    # Narration and its captions, produced alongside an animation.
    ".m4a": "audio", ".vtt": "captions",
    # Music projects: a score, what it sounds like, and the page that plays it.
    ".mid": "midi", ".midi": "midi",
    ".wav": "audio", ".mp3": "audio", ".ogg": "audio", ".flac": "audio",
    ".html": "page", ".htm": "page", ".css": "code", ".js": "code", ".ts": "code",
    ".mjs": "code", ".cjs": "code", ".tsx": "code", ".jsx": "code",
    ".sh": "code", ".sql": "code",
    ".csv": "data", ".tsv": "data",
    ".srt": "captions",
    ".txt": "text", ".xml": "text", ".rst": "markdown", ".markdown": "markdown",
    ".toml": "manifest", ".yaml": "manifest", ".yml": "manifest",
    ".cfg": "manifest", ".ini": "manifest",
    # Music projects: ABC notation and LilyPond are both text scores.
    ".abc": "text", ".ly": "text",
    # 3D models (the games project). Without these a task that rewrote a model
    # sent no asset event, so open viewers never refreshed, and a follow-up
    # that only replaced a .glb was judged to have written nothing.
    ".glb": "model", ".gltf": "model",
    # Keep in step with `api.TEXT_SUFFIXES`, the suffixes the asset viewer
    # renders as text: everything the viewer can show a person should count as
    # a deliverable here, or a task whose only output is one of them (a
    # schema.sql, a config.yaml) writes a file dex never sees. tests/test_artifacts.py
    # enforces the two agree.
}


def is_artifact(path: Path) -> bool:
    if any(part in IGNORED_PARTS for part in path.parts):
        return False
    if path.suffix in IGNORED_SUFFIXES or path.name.startswith("."):
        return False
    return path.suffix in KINDS

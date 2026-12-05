"""Landmark previews and manifests for models whose colours are baked textures.

``gltf.Scene.to_glb`` trims ``meshes``/``materials``/``accessors``/``bufferViews``
out of the in-memory document it hands back (they are already written to disk).
``Gltf.image`` then misses its bufferView lookup and decodes from offset 0 of
the binary chunk — raw vertex floats painted as colours, near-white noise —
whenever the material's texture is not the first bufferView written (a
multi-material mesh puts its per-vertex buffers before the images; a single
full-coverage texture usually lands first and still decodes). Rendering from
the live document is therefore never guaranteed to match the file: re-read the
written ``.glb``, which this module always does. The GLB itself is well-formed
either way — real engines decode the PNG through its own bufferView.

    from utils import landmark_preview as lp

    glb = s.write(pkg / "vesuvius.glb")
    lp.render_views(glb, pkg / "previews", yaw_pitch=(("town", 0.0, 18.0), ...))
    lp.write_manifest(pkg, name="vesuvius", kind="landmark", files=["vesuvius.glb"],
                      title="Vesuvius", ...)

Passing a path you just wrote straight to ``preview.render`` is fine too; only
the in-process ``Gltf`` object is affected.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from . import catalog, gltf, preview


def render_views(glb: str | Path, out_dir: str | Path, *,
                 yaw_pitch: Sequence[tuple[str, float, float]],
                 frame: tuple | None = None, size: int = 560, floor: bool = True,
                 turntable_yaws: Sequence[float] = (0, 90, 180, 270),
                 turntable_pitch: float = 20.0, turntable_size: int = 300) -> list[Path]:
    """Named angle views plus the standard turntable sheet; returns the files written.

    The GLB is re-read from disk before any draw (see the module docstring).
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for tag, yaw, pitch in yaw_pitch:
        f = out / f"{tag}.png"
        preview.render(_fresh(glb), f, size=size, yaw=yaw, pitch=pitch, frame=frame, floor=floor)
        written.append(f)
    if turntable_yaws:
        preview.turntable(_fresh(glb), out / "turntable.png", yaws=turntable_yaws,
                          pitch=turntable_pitch, size=turntable_size, frame=frame, floor=floor)
        written.append(out / "turntable.png")
    return written


def write_manifest(package: str | Path, *, name: str, kind: str, files: Sequence[str],
                   title: str = "", **fields: Any) -> Path:
    """``catalog.write_manifest`` with ``triangles`` and ``height`` measured from
    the written GLB bytes (the fresh ``Gltf`` a build script holds has no meshes)."""
    pkg = Path(package)
    first = next((f for f in files if str(f).endswith(".glb")), None)
    if first and "triangles" not in fields:
        rep = gltf.validate(pkg / first, max_triangles=catalog.TRIANGLE_BUDGET.get(kind))
        fields["triangles"] = rep["triangles"]
        b = rep.get("bounds")
        if b and "height" not in fields:
            fields["height"] = round(b["max"][1] - min(b["min"][1], 0.0), 3)
    return catalog.write_manifest(pkg, name=name, kind=kind, files=files, title=title, **fields)


def _fresh(glb: str | Path) -> Path:
    """Pass renders the on-disk path; it is the only fully-readable form."""
    return Path(glb)

"""Screenshot measurements for e2e runs: a pixel MAD per beat against the main
route's twin, per-cell and per-region diffs, and where one colour lands.

A story with choices plays most of its beats on every route; comparing each
alt-route shot against its main-route twin (mean absolute difference, averaged
down) flags the beats that changed — the choice's feedback, the remedial beats
that only that route plays — and shows that the rest are the same frames the
main route already got. `diff_grid` says where two frames differ rather than
only whether, and `colour_clusters` locates a colour (a beat's highlight ring)
in a shot. Returns data; the caller decides what to look at.
"""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
from PIL import Image

_NAME = re.compile(r"^(desktop|phone)-r(\d+)-(\d{3})-([a-z0-9\-]+?)(-more)?\.png$")


def shots(out_dir, viewport: str, route: int) -> dict:
    """The e2e shots of one viewport and route: {(index, beat id, face): Path}.

    `out_dir` is a run's e2e directory (with `<viewport>/shots/`); `route` is
    the numeric route tag from the shot names (0 is the main route).
    """
    out = {}
    for f in sorted((Path(out_dir) / viewport / "shots").glob(f"{viewport}-r{route}-*.png")):
        m = _NAME.match(f.name)
        if m and m.group(1) == viewport:
            out[(int(m.group(3)), m.group(4), "more" if m.group(5) else "main")] = f
    return out


def mad(a, b, scale: int = 4) -> float:
    """Mean absolute pixel difference of two shots, each averaged down `scale`×.

    ~0 for identical frames; single digits are render jitter (pulse phase,
    load timing); tens are a real content difference.
    """
    ia, ib = Image.open(a).convert("RGB"), Image.open(b).convert("RGB")
    if ia.size != ib.size:
        return 999.0
    small = (max(ia.width // scale, 1), max(ia.height // scale, 1))
    xa = np.asarray(ia.resize(small), dtype=np.int16)
    xb = np.asarray(ib.resize(small), dtype=np.int16)
    return float(np.abs(xa - xb).mean())


def region_diff(a, b, box, threshold: int = 30) -> float:
    """Fraction of pixels inside `box` (x0, y0, x1, y1) differing by over `threshold` between two shots.

    Whole-frame MAD cannot tell a card that changed (new text, shuffled
    options) from a card that did not while the scene behind it animates;
    running this on the card's rectangle separates the two. The caller owns
    the geometry — pass whatever box it knows for its game; ~0 is the same
    card, a few percent is text reflow or a shuffle, and the caller decides
    which beats to open.
    """
    ia, ib = Image.open(a).convert("RGB"), Image.open(b).convert("RGB")
    if ia.size != ib.size:
        return 1.0
    xa = np.asarray(ia, dtype=np.int16)
    xb = np.asarray(ib, dtype=np.int16)
    x0, y0, x1, y1 = box
    d = np.abs(xa[y0:y1, x0:x1] - xb[y0:y1, x0:x1]).max(axis=2)
    return float((d > threshold).mean())


def diff_grid(a, b, cols: int = 10, rows: int = 7) -> dict:
    """Mean absolute pixel difference of two same-size shots, per cell of a `cols`×`rows` grid.

    Whole-frame MAD says two frames differ; this says *where*, which is how a
    caller proves something in the scene is animating (a crane's hoist clip
    running between two beats that share a camera: the cells over the dig change
    by single-digit tens while the street and tree cells are exactly 0.0) rather
    than the card or a re-light having changed. Two beats share a camera yet
    rarely share a card, so expect the cells the card covers to differ on any
    pair: read the scene's cells, or pass a `cols`/`rows` fine enough that the
    card sits in its own. Returns {"width", "height", "cell": [w, h],
    "grid": [[mad, …] × cols] × rows} top-to-bottom, or {"grid": None} when the
    two shots are different sizes; the caller decides which cells matter.
    """
    ia, ib = Image.open(a).convert("RGB"), Image.open(b).convert("RGB")
    if ia.size != ib.size:
        return {"grid": None, "width": ia.width, "height": ia.height}
    xa = np.asarray(ia, dtype=np.int16)
    xb = np.asarray(ib, dtype=np.int16)
    d = np.abs(xa - xb).mean(axis=2)
    w, h = ia.size
    xs = [round(i * w / cols) for i in range(cols + 1)]
    ys = [round(j * h / rows) for j in range(rows + 1)]
    grid = [[float(d[ys[j]:ys[j + 1], xs[i]:xs[i + 1]].mean()) for i in range(cols)]
            for j in range(rows)]
    return {"width": w, "height": h, "cell": [xs[1] - xs[0], ys[1] - ys[0]], "grid": grid}


def colour_clusters(path, rgb, tol: int = 48, min_px: int = 24, cell: int = 8) -> list[dict]:
    """Where one colour lands in an image: [{x0, y0, x1, y1, px}], biggest first.

    `rgb` is an (r, g, b) triple and a pixel counts when every channel is within
    `tol` of it; neighbouring `cell`-sized blocks that match are merged into one
    box, and boxes under `min_px` are dropped. The use is a highlight the player
    cannot see: the engine's yellow ring (`story.PALETTE["highlight"]`,
    #F0E442) leaves a box wherever a beat rings something, so the caller can
    read where it landed — against the frame edge, under a panel, or nowhere at
    all — and judge the framing instead of guessing from a thumbnail. Returns
    [] when the colour is not present.
    """
    im = Image.open(path).convert("RGB")
    a = np.asarray(im, dtype=np.int16)
    r, g, b = rgb
    hit = ((np.abs(a[:, :, 0] - r) <= tol) & (np.abs(a[:, :, 1] - g) <= tol)
           & (np.abs(a[:, :, 2] - b) <= tol))
    h, w = hit.shape
    cw = ch = max(int(cell), 1)
    cols, rows = (w + cw - 1) // cw, (h + ch - 1) // ch
    on = np.zeros((rows, cols), dtype=bool)
    n = np.zeros((rows, cols), dtype=int)
    for j in range(rows):
        for i in range(cols):
            k = int(hit[j * ch:(j + 1) * ch, i * cw:(i + 1) * cw].sum())
            if k:
                on[j, i], n[j, i] = True, k
    # union-find over matching blocks so a ring's broken arc becomes one box
    parent = {(j, i): (j, i) for j in range(rows) for i in range(cols) if on[j, i]}

    def find(p):
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    for j, i in list(parent):
        for dj, di in ((0, 1), (1, 0)):
            q = (j + dj, i + di)
            if q in parent:
                a_, b_ = find((j, i)), find(q)
                if a_ != b_:
                    parent[b_] = a_
    groups: dict = {}
    for p in parent:
        groups.setdefault(find(p), []).append(p)
    out = []
    for cells in groups.values():
        px = int(sum(int(n[c]) for c in cells))
        if px < min_px:
            continue
        xs = [c[1] for c in cells]
        ys = [c[0] for c in cells]
        out.append({"x0": min(xs) * cw, "y0": min(ys) * ch,
                    "x1": min((max(xs) + 1) * cw, w), "y1": min((max(ys) + 1) * ch, h),
                    "px": px})
    return sorted(out, key=lambda c: -c["px"])


def route_diffs(out_dir, base: int = 0, threshold: float = 1.5, scale: int = 4) -> list[dict]:
    """Every alt-route shot that differs from its `base`-route twin.

    Returns [{viewport, route, index, beat, face, mad}] sorted by viewport,
    route, index; `mad` is None for beats the base route never plays (route-
    specific beats — remedial gotos). Only shots with no twin or with
    `mad` > `threshold` are listed: those are the ones a reviewer opens in
    full, having reviewed the base route's shots once for the rest.
    """
    out_dir = Path(out_dir)
    viewports = sorted(p.name for p in out_dir.iterdir() if (p / "shots").is_dir())
    found = []
    for vp in viewports:
        base_shots = shots(out_dir, vp, base)
        routes = sorted({int(m.group(2)) for m in map(_NAME.match,
                     (f.name for f in (out_dir / vp / "shots").glob(f"{vp}-r*-*.png"))) if m})
        for rt in routes:
            if rt == base:
                continue
            for (index, beat, face), f in shots(out_dir, vp, rt).items():
                twin = base_shots.get((index, beat, face))
                d = None if twin is None else mad(f, twin, scale)
                if d is None or d > threshold:
                    found.append({"viewport": vp, "route": rt, "index": index,
                                  "beat": beat, "face": face, "mad": d})
    return found

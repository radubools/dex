"""Crowd acts for a living-world story: spawn people onto stage points and leave them standing there.

A town's own people wander (their machine strolls), so a beat that rings a crowd
or talks about one has to place it itself: spawn each person into a story group
and send them a move order, which posts them and stops the wandering. These two
functions build those acts. They take the spots and the world point to spawn at
as arguments, so nothing here knows a particular lesson; they do assume the
game's people can be commanded (`unit.select` / `unit.go`) and that a spawned
thing appears on the stage as `sim:<id>`.
"""

from __future__ import annotations

from typing import Any, Sequence


def row_spots(at: Sequence[float], n: int, step: Sequence[float] = (0.5, 0.0)) -> list[list[float]]:
    """`n` stage points in a row from `at` ([x, z]), stepping `step` from one to the next."""
    return [[round(at[0] + i * step[0], 2), round(at[1] + i * step[1], 2)] for i in range(n)]


def plant_crowd(kind: str, group: str, spots: Sequence[Sequence[float]], *,
                spawn_at: Sequence[float], prefix: str | None = None,
                name: str = "") -> list[dict[str, Any]]:
    """Acts that spawn one `kind` at `spawn_at` (the game's world point) per stage point in `spots`, into `group`, and post it on that point.

    Each person is named `<prefix>-1`, `-2`, … (`prefix` defaults to `group`), so
    a later beat can ring `group:<name>` or address it as `sim:<id>`; `name` is
    the nameplate the game draws over them (empty keeps it off). The move order
    is what holds them still, and nobody is left selected.
    """
    acts: list[dict[str, Any]] = []
    for i, at in enumerate(spots, 1):
        eid = f"{prefix or group}-{i}"
        acts.append({"action": "sim.spawn", "args": {
            "kind": kind, "at": list(spawn_at), "group": group, "set": {"id": eid, "name": name}}})
        acts.append({"action": "unit.select", "args": {"ids": [eid]}})
        acts.append({"action": "unit.go", "args": {"to": list(at)}})
        acts.append({"action": "unit.deselect"})
    return acts

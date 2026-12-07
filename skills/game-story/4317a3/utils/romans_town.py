"""Staging people in the Romans town: map coordinates and acts that post named, grouped figures.

A story that stands its own people on the stage of a living world should do it by id.
``unit.select`` with a ``kind`` picks out the town's own folk first, so a beat that
orders ``{kind: "legionary", count: 12}`` walks four townsfolk past the ring its card
is pointing at and leaves the eight it spawned to drift: the e2e run reports it as a
highlight ringing empty ground. ``stand_acts`` spawns each figure with an id and posts
that figure on that spot, so every later ``highlight`` of ``group:<name>`` and every
``unit.select`` by id lands on the people the card means.
"""


def stage_to_map(at, half=16.0):
    """A stage point [x, z] as a point in the world's map (the sim map is centred: map = stage + half)."""
    return [round(at[0] + half, 3), round(at[1] + half, 3)]


def standing_spots(centre, n, dx=0.8, dz=0.7):
    """`n` places in rows about `centre`, far enough apart that nothing is spawned on top of anything."""
    cols = max(1, round((n - 1) ** 0.5))
    return [[round(centre[0] + (i % cols - (cols - 1) / 2) * dx, 2),
             round(centre[1] + (i // cols - (n // cols) / 2) * dz, 2)] for i in range(n)]


def figure_ids(group, n=None, first=1):
    """The ids `stand_acts` gives a group: `<group>-<n>`, from `first` up (all of them when `n` is None)."""
    if n is None:
        n = first
    return [f"{group}-{i}" for i in range(first, first + n)]


def stand_acts(kind, group, spots, label=None, half=16.0):
    """Acts that spawn one figure of `kind` per spot in `group`, each posted on its own spot by id.

    `spots` is a list of [x, z] points, or one [x, z] point for a single figure.
    Each figure's id is `<group>-<n>` (see `figure_ids`); `label` is the name the town floats
    over it, `None` to show the id and `""` to show nothing.
    """
    one = isinstance(spots[0], (int, float))
    out = []
    for i, spot in enumerate(spots if not one else [spots]):
        who = f"{group}-{i + 1}"
        at = list(spot)
        out += [
            {"action": "sim.spawn", "args": {"kind": kind, "at": stage_to_map(at, half),
                                             "group": group,
                                             "set": {"id": who, "name": who if label is None else label}}},
            {"action": "unit.select", "args": {"ids": [who]}},
            {"action": "unit.go", "args": {"to": at}},
            {"action": "unit.deselect"},
        ]
    return out


def spawn_acts(kind, group, spots, label=None, half=16.0):
    """Acts that spawn one figure of `kind` per spot in `group`, each with its own id — for the kinds `unit.select` cannot command.

    Gladiators (murmillo, retiarius), raiders and merchants carry no `orderable` tag, so
    `command.select` keeps none of them and `stand_acts`' select-and-post pair refuses with
    "select someone first" (the offline replay catches it as a refused act). These acts only
    spawn: each figure's id is `<group>-<n>` (see `figure_ids`), it stands on its spot, and it
    wanders that spot on its own machine's radius. `label` is the name the town floats over
    it, `None` to show the id and `""` to show nothing.
    """
    one = isinstance(spots[0], (int, float))
    out = []
    for i, spot in enumerate(spots if not one else [spots]):
        who = f"{group}-{i + 1}"
        out.append({"action": "sim.spawn",
                    "args": {"kind": kind, "at": stage_to_map(spot, half), "group": group,
                             "set": {"id": who, "name": who if label is None else label}}})
    return out


def walk_acts(ids, to, deselect=True):
    """Acts that select these world ids, walk them to a stage point `to`, and (unless `deselect` is false) leave nobody selected.

    Leaving the selection on is what puts a town panel's job buttons on screen, so a beat
    whose `glow` rings one of them must arrive that way.
    """
    out = [{"action": "unit.select", "args": {"ids": list(ids)}},
           {"action": "unit.go", "args": {"to": list(to)}}]
    if deselect:
        out.append({"action": "unit.deselect"})
    return out


def send_acts(group, to, n=None, first=1, deselect=True):
    """`walk_acts` for the first `n` figures of a `group` (see `figure_ids`)."""
    return walk_acts(figure_ids(group, n, first), to, deselect)


def send_each(group, spots, first=1, deselect=True):
    """Acts that walk each already-spawned figure of a `group` to its OWN spot (a rank, column or ring).

    Where `send_acts` sends a whole group to one point (they cluster in a loose square about it),
    this posts `<group>-<first>` to `spots[0]`, `<group>-<first+1>` to `spots[1]`, and so on — one
    `unit.go` per figure, so `n` spots become `n` posted sentries. It walks the first `len(spots)`
    figures of the group; use it after `stand_acts`/`spawn` has put them in the world.
    """
    out = []
    for i, spot in enumerate(spots):
        out += walk_acts([f"{group}-{i + first}"], spot, deselect)
    return out


def select_acts(group, n=None, first=1, deselect=True):
    """Acts that select the first `n` figures of a `group` by id and leave them standing there."""
    out = [{"action": "unit.select", "args": {"ids": figure_ids(group, n, first)}}]
    if deselect:
        out.append({"action": "unit.deselect"})
    return out


def work_acts(group, site, n=None, first=1):
    """Acts that put the first `n` figures of a `group` to work at a building (`site`), by id."""
    return [{"action": "unit.select", "args": {"ids": figure_ids(group, n, first)}},
            {"action": "unit.work", "args": {"site": site}},
            {"action": "unit.deselect"}]


def named_acts(kind, name, at, group=None, label=None, half=16.0):
    """Acts that spawn ONE figure whose world id is `name` and post it on the stage point `at`.

    `stand_acts` numbers its figures (`<group>-1`, `<group>-2`, …), which is right for a crowd
    and wrong for a story's principals: a character the cards, the camera and `entity.color`
    call by name (`you`, `the candidate`, `his rival`) needs that id, not `candidate-1`. These
    acts spawn the figure with `set.id = name`, select it **by that id**, walk it to `at` and
    leave nobody selected; `group` additionally puts it in a world group, which is what a later
    `highlight` of `group:<name>` rings (a ring holds a group, never an individual figure).
    `label` is the name the town floats over it: `None` shows the id, `""` shows nothing.
    """
    at = list(at)
    args = {"kind": kind, "at": stage_to_map(at, half)}
    if group:
        args["group"] = group
    args["set"] = {"id": name, "name": name if label is None else label}
    return [{"action": "sim.spawn", "args": args},
            {"action": "unit.select", "args": {"ids": [name]}},
            {"action": "unit.go", "args": {"to": at}},
            {"action": "unit.deselect"}]


def named_spawn(kind, name, at, group=None, label=None, half=16.0):
    """One act that spawns a single figure whose world id is `name`, standing on the stage point `at` — for the kinds `unit.select` cannot command.

    The counterpart of `named_acts` for figures `command.select` keeps none of (gladiators,
    raiders, merchants: no `orderable` tag), where `named_acts`' select-and-post pair refuses
    with "select someone first". The figure stands on its spot and wanders it on its own
    machine's radius; `group` puts it in a world group for a later `highlight` of
    `group:<name>`, and `label` is the name the town floats over it (`None` shows the id,
    `""` shows nothing).
    """
    args = {"kind": kind, "at": stage_to_map(at, half), "set": {"id": name, "name": name if label is None else label}}
    if group:
        args["group"] = group
    return [{"action": "sim.spawn", "args": args}]


def tint_acts(world_ids, color):
    """Acts that re-tint world figures already on the stage (`entity.color` on `sim:<id>`).

    The sim stage adds a spawned entity to the stage one frame after its `sim.spawn` act,
    so a figure can only be tinted on a beat *after* the one that spawned it: tinted in its
    own spawn beat it refuses with "nothing called sim:<id> on the stage", and every later
    beat then plays over a scene that is not quite the one the cards describe. Give each
    tinted set its own `group` as well, so `highlight` can ring it: a ring holds a group,
    never an individual world figure.
    """
    ids = world_ids if isinstance(world_ids, (list, tuple)) else [world_ids]
    return [{"action": "entity.color", "args": {"id": f"sim:{who}", "color": color}} for who in ids]

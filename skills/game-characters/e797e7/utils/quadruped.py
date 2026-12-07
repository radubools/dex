"""Blocky quadruped character rigs and their eight standard clips, on the jointed-part rig pattern.

The game-characters skill builds non-humanoids as a `rigs.Rig` of jointed parts
(`rigs.turret` is the example): every moving part is its own node with its
origin at the joint, meshes authored in that part's frame hanging along -Y.
This module adds what the skill leaves to the package — a four-legged rig with
per-leg two-bone IK (so walk/run are planted-foot no-slide like the humanoids')
and the eight `catalog.CHARACTER_CLIPS` baked for it.

Conventions are the skill's: Y up, +Z forward, origin at the centre of the
footprint at ground level, feet planted unless a clip moves them, loops close
exactly (`motion.bake` copies the first key to the last).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from . import catalog, gltf, mesh, motion, preview, rigs, units
from .rigs import block

#: The paw nodes a quadruped's clips are checked on (motion.check's `feet`).
PAWS = ("paw_fl", "paw_fr", "paw_rl", "paw_rr")


@dataclass
class Quad:
    """Proportions of a blocky quadruped, in tiles. `body_y` 0 derives the back's height."""

    ankle: float = 0.045       # paw joint height at rest (the paw mesh hangs this far below)
    body_y: float = 0.0        # body joint above the ground; 0 = derived below
    hip_drop: float = 0.03     # leg joints sit this far below the body joint
    barrel_w: float = 0.24     # barrel width (X)
    barrel_h: float = 0.22     # barrel depth (Y)
    barrel_l: float = 0.46     # barrel length (Z)
    neck_l: float = 0.25       # head joint this far forward of the body joint
    neck_up: float = 0.12      # head joint this far above the body joint
    head_w: float = 0.13
    head_h: float = 0.12
    head_l: float = 0.14       # head depth (Z)
    muzzle_w: float = 0.075
    muzzle_h: float = 0.055
    muzzle_l: float = 0.075
    front_x: float = 0.095     # half the distance between the front legs
    front_z: float = 0.16      # front leg joints, forward of the body joint
    back_x: float = 0.095
    back_z: float = -0.16
    upper_f: float = 0.19      # front upper leg
    lower_f: float = 0.17
    upper_r: float = 0.19      # hind upper leg
    lower_r: float = 0.17
    leg_w: float = 0.055
    paw_w: float = 0.065
    paw_l: float = 0.095
    tail_l: float = 0.20
    tail_w: float = 0.035
    ear_w: float = 0.035
    ear_h: float = 0.045

    @property
    def back_y(self) -> float:
        """The body joint's height: `body_y`, or derived so the legs stand straight (paws on the floor)."""
        return self.body_y or self.ankle + self.hip_drop + self.upper_f + self.lower_f

    @property
    def leg_reach(self) -> float:
        return self.upper_f + self.lower_f


def ik2(a: float, b: float, fwd: float, down: float, bend: float) -> tuple[float, float, float]:
    """(upper, lower, paw) X rotations in degrees putting a two-segment leg's paw at (fwd, -down)
    from its hip, the joint bending `bend` (+1 forward, -1 backward); the paw stays level.

    The same sagittal-plane solve as `motion.leg_ik`, generalised to a joint that bends
    either way: the angles are the part rotations `motion.bake` wants, in degrees.
    """
    d = math.hypot(fwd, down)
    d = min(max(d, abs(a - b) + 1e-4), (a + b) * 0.99999)
    alpha = math.atan2(fwd, down)                       # hip->paw direction from straight down
    ca = min(1.0, max(-1.0, (a * a + d * d - b * b) / (2 * a * d)))
    psi_u = alpha - bend * math.acos(ca)                # upper segment: joint forward or back of the line
    knee = (a * math.sin(psi_u), a * math.cos(psi_u))
    psi_l = math.atan2(fwd - knee[0], down - knee[1])   # lower segment onto the paw
    return math.degrees(-psi_u), math.degrees(-(psi_l - psi_u)), math.degrees(psi_l)


def quad_rig(name: str, q: Quad, *, colors: dict[str, str], glow=(), decorate=None) -> rigs.Rig:
    """A four-legged rig: body → head (→ jaw), tail_1 → tail_2, and four leg → shin → paw chains.

    `decorate(rig, q)` adds the species' parts (mane, horns, hump, spots…) in the frames above.
    """
    rig = rigs.Rig(name, colors=colors, glow=glow, kind="quadruped")
    rig.spec = q
    by = q.back_y
    rig.part("body", name, (0, by, 0))
    rig.part("head", "body", (0, q.neck_up, q.neck_l))
    rig.part("jaw", "head", (0, -q.head_h * 0.32, q.head_l * 0.18))
    # the tail rests angled a little down; the clips sway it about this rest. The joint sits
    # inside the rump so no gap opens between body and tail.
    rig.part("tail_1", "body", (0, q.barrel_h * 0.28, -q.barrel_l / 2 + 0.03),
             rotation=mesh.quat_euler(-15.0, 0.0, 0.0))
    rig.part("tail_2", "tail_1", (0, 0, -q.tail_l * 0.55))
    for tag, sx, x, z, up, lo, bend in (
            ("fl", 1, q.front_x, q.front_z, q.upper_f, q.lower_f, -1.0),
            ("fr", -1, q.front_x, q.front_z, q.upper_f, q.lower_f, -1.0),
            ("rl", 1, q.back_x, q.back_z, q.upper_r, q.lower_r, 1.0),
            ("rr", -1, q.back_x, q.back_z, q.upper_r, q.lower_r, 1.0)):
        rig.part(f"leg_{tag}", "body", (sx * x, -q.hip_drop, z))
        rig.part(f"shin_{tag}", f"leg_{tag}", (0, -up, 0))
        rig.part(f"paw_{tag}", f"shin_{tag}", (0, -lo, 0))
    if decorate:
        decorate(rig, q)
    return rig


def quad_meshes(rig: rigs.Rig, q: Quad, *, fur: str, fur_dark: str, skin: str, nose: str,
                eye: str = "eye", paw: str | None = None, tail: str | None = None,
                tail_tip: str | None = None) -> None:
    """The base body: barrel, head with muzzle, ears, eyes, jaw, tail and the four legs.

    Every species decorates on top of this; `tail`/`paw` default to the fur colours.
    """
    tail, paw = tail or fur, paw or fur_dark
    bw, bh, bl = q.barrel_w, q.barrel_h, q.barrel_l
    rig.add("body",
            block(bw, bh, bl * 0.62, fur, y=-bh * 0.04),                       # belly
            block(bw * 1.04, bh * 1.06, bl * 0.34, fur, y=0.0, z=bl * 0.30),   # chest
            block(bw * 0.96, bh * 0.98, bl * 0.30, fur, y=0.01, z=-bl * 0.32))  # rump
    hw, hh, hl = q.head_w, q.head_h, q.head_l
    mw, mh, ml = q.muzzle_w, q.muzzle_h, q.muzzle_l
    rig.add("head",
            block(hw, hh, hl, fur),
            block(mw, mh, ml, fur_dark, y=-hh * 0.18, z=hl / 2 + ml / 2 - 0.005),   # muzzle
            block(mw * 0.55, mh * 0.5, 0.014, nose, y=-hh * 0.18 + mh * 0.28, z=hl / 2 + ml - 0.002),
            block(0.02, 0.02, 0.008, eye, x=hw * 0.30, y=hh * 0.22, z=hl / 2 + 0.002),
            block(0.02, 0.02, 0.008, eye, x=-hw * 0.30, y=hh * 0.22, z=hl / 2 + 0.002),
            block(q.ear_w, q.ear_h, 0.02, fur, x=hw * 0.34, y=hh / 2 + q.ear_h / 2 - 0.008, z=-hl * 0.1),
            block(q.ear_w, q.ear_h, 0.02, fur, x=-hw * 0.34, y=hh / 2 + q.ear_h / 2 - 0.008, z=-hl * 0.1),
            block(hw * 0.8, hh * 0.3, 0.02, fur_dark, y=hh * 0.3, z=-hl / 2 - 0.004))  # brow/crest
    rig.add("jaw", block(mw * 0.9, mh * 0.7, ml * 0.9, skin, y=-mh * 0.3, z=ml * 0.12))
    tl, tw = q.tail_l, q.tail_w
    rig.add("tail_1", block(tw * 1.3, tw * 1.3, tl * 0.55, tail, y=-tw * 0.2, z=-tl * 0.275))
    rig.add("tail_2", block(tw, tw, tl * 0.5, tail_tip or tail, z=-tl * 0.25))
    lw = q.leg_w
    for tag, up, lo in (("fl", q.upper_f, q.lower_f), ("fr", q.upper_f, q.lower_f),
                        ("rl", q.upper_r, q.lower_r), ("rr", q.upper_r, q.lower_r)):
        rig.add(f"leg_{tag}", mesh.box(lw, up + 0.03, lw, fur).translate(0, -up, 0))
        rig.add(f"shin_{tag}", mesh.box(lw * 0.85, lo + lw * 0.3, lw * 0.85, fur)
                .translate(0, -lo, 0))
        rig.add(f"paw_{tag}", block(q.paw_w, q.ankle + lw * 0.35, q.paw_l, paw,
                                    y=-q.ankle / 2 + lw * 0.175, z=q.paw_l * 0.16))


# ------------------------------------------------------------------ clips


def _plant(out: dict, q: Quad, tag: str, up: float, lo: float, bend: float, *, by: float,
           dy: float = 0.0, dz: float = 0.0, pitch: float = 0.0, paw_z: float | None = None,
           paw_lift: float = 0.0) -> None:
    """Solve one leg's IK onto a root-frame paw target and write it into `out`.

    The paw plants on the sand (lifted `paw_lift`) at `paw_z` — the leg's rest position
    unless given — whatever the body's current height `by` (+`dy`), shift `dz` and pitch
    (radians) are: a crouch or a lunge never drags a paw through the floor. The solved
    angles are the part rotations `motion.bake` wants, in the body's rotated frame.
    """
    c, s = math.cos(pitch), math.sin(pitch)
    front = tag[0] == "f"
    zl = q.front_z if front else q.back_z
    hy = by + dy + c * (-q.hip_drop) - s * zl
    hz = dz + s * (-q.hip_drop) + c * zl
    pz = zl if paw_z is None else paw_z
    th, kn, ft = ik2(up, lo, pz - hz, hy - q.ankle - paw_lift, bend)
    # Only the thigh takes the body's pitch off: it turns the whole chain with it, so the
    # shin and paw keep the solved angles and the paw stays level on the sand.
    out[f"leg_{tag}"] = (th - math.degrees(pitch), 0.0, 0.0)
    out[f"shin_{tag}"] = (kn, 0.0, 0.0)
    out[f"paw_{tag}"] = (ft, 0.0, 0.0)


def _plant_all(p: dict, q: Quad, *, skip=(), pitch: float | None = None) -> dict:
    """Solve every leg in `p` (except the tags in `skip`) onto its planted target for the body
    pose `p` carries — translation, and pitch from the `body` key unless given."""
    pos = p.get("body.pos", (0.0, 0.0, 0.0))
    if pitch is None:
        pitch = math.radians(p.get("body", (0.0, 0.0, 0.0))[0])
    by = q.back_y
    for tag, up, lo, bend in (("fl", q.upper_f, q.lower_f, -1.0), ("fr", q.upper_f, q.lower_f, -1.0),
                              ("rl", q.upper_r, q.lower_r, 1.0), ("rr", q.upper_r, q.lower_r, 1.0)):
        if tag not in skip:
            _plant(p, q, tag, up, lo, bend, by=by, dy=pos[1], dz=pos[2], pitch=pitch)
    return p


def _blend_planted(q: Quad, keys: list[tuple[float, dict]], *, skip=()) -> motion.PoseFn:
    """A keyframed pose function whose planted legs stay planted between keys.

    `motion.keyframes` blends the joint angles of two poses, which lifts a paw off the sand or
    pushes it through between two different solves. Here the body pose (and any hand-keyed
    part) blends as usual; the legs — except the tags in `skip`, which the keys hand-key — are
    re-solved for the blended body on every sample, so a clip whose paws rest on the floor keeps
    them there while the body moves.
    """
    kf = motion.keyframes(keys)

    def fn(t: float) -> dict:
        out = kf(t)
        return _plant_all(out, q, skip=skip)

    return fn


def _gait(q: Quad, *, speed: float, period: float, duty: float, lift: float, bob: float,
          drop: float, head_down: float = 0.0) -> motion.PoseFn:
    """A planted-foot no-slide walk/run pose function: diagonal-pair footfalls, IK legs.

    The stride is `speed * duty * period`, so a planted paw travels backwards at exactly
    `speed` while the body stands still — the no-slide condition `motion.check` measures.
    The body rides `drop` lower than rest, which is what lets the legs reach the stride at
    its ends without straightening past their reach.
    """
    stride = speed * duty * period
    by = q.back_y
    legs = (("fl", q.front_z, q.upper_f, q.lower_f, -1.0, 0.0),
            ("rr", q.back_z, q.upper_r, q.lower_r, 1.0, 0.0),
            ("fr", q.front_z, q.upper_f, q.lower_f, -1.0, 0.5),
            ("rl", q.back_z, q.upper_r, q.lower_r, 1.0, 0.5))

    def fn(t: float) -> dict:
        out: dict = {}
        p = t / period
        rise = bob * (1 - math.cos(4 * math.pi * p)) / 2      # the body lifts between footfalls
        sway = 0.35 * bob * math.sin(2 * math.pi * p)
        for tag, z, up, lo, bend, off in legs:
            ph = (p + off) % 1.0
            if ph < duty:
                zt = stride / 2 - stride * ph / duty
                lt = 0.0
            else:
                u = (ph - duty) / (1 - duty)
                zt = -stride / 2 + stride * (1 - math.cos(math.pi * u)) / 2
                lt = lift * math.sin(math.pi * u)
            th, kn, ft = ik2(up, lo, zt, by - q.hip_drop - drop + rise - q.ankle - lt, bend)
            out[f"leg_{tag}"] = (th, 0.0, 0.0)
            out[f"shin_{tag}"] = (kn, 0.0, 0.0)
            out[f"paw_{tag}"] = (ft, 0.0, 0.0)
        out["body.pos"] = (sway, rise - drop, 0.0)
        out["head"] = (-head_down, 3.0 * math.sin(2 * math.pi * p), 0.0)
        out["tail_1"] = (6.0 * math.sin(2 * math.pi * p + 1.0), 10.0 * math.sin(2 * math.pi * p), 0.0)
        out["tail_2"] = (4.0 * math.sin(2 * math.pi * p + 2.0), 14.0 * math.sin(2 * math.pi * p + 0.6), 0.0)
        return out

    return fn


def _breath(q: Quad, period: float, *, head_sway: float = 7.0, tail: float = 9.0) -> motion.PoseFn:
    """Standing idle: a slow breath through the barrel, a look-around, a lazy tail.

    The legs are solved for the breathing body, so the paws stay planted while it rises.
    """

    def fn(t: float) -> dict:
        w = 2 * math.pi * t / period
        br = math.sin(w)
        out = {"body.pos": (0.0, -0.008 * (1 - br) / 2, 0.0),
               "head": (2.0 * br, head_sway * math.sin(w) * math.cos(w), 0.0),
               "jaw": (1.5 + 1.0 * br, 0.0, 0.0),
               "tail_1": (5.0 * math.sin(w + 0.7), tail * math.sin(w * 0.5), 0.0),
               "tail_2": (4.0 * math.sin(w + 1.4), tail * 1.4 * math.sin(w * 0.5 + 0.5), 0.0)}
        return _plant_all(out, q)

    return fn


def quad_clips(rig: rigs.Rig, q: Quad, *, walk_speed: float, run_speed: float,
               lunge: float = 0.10) -> dict[str, dict]:
    """All eight `catalog.CHARACTER_CLIPS` on a quadruped rig; returns `rig.clip_info`.

    `work` paws the ground (alternate fore-strikes, `event` at each), `attack` is a crouched
    lunge with the jaw snapping shut at the `event`, `hit` flinches back, `die` topples onto
    the side and folds, `cheer` rears up on the hind legs. Walk/run record the speed they
    are authored for so the game can time-scale them without foot slide.
    """
    by = q.back_y
    # -- idle
    motion.bake(rig, "idle", 3.2, _breath(q, 3.2), loop=True)
    # -- walk and run: planned gaits, no slide at the authored speed. The stride is capped at
    # what the legs reach at the body's working height, and the body drops so the legs reach
    # the stride at its ends — the same reasoning as `motion.plan_gait`, for four legs.
    L = q.leg_reach

    def plan(speed: float, *, run: bool) -> tuple[float, float, float, float, float]:
        """(stride, period, duty, drop, lift): a no-slide gait at `speed`."""
        duty_pref, crouch, nat = (0.42, 0.85, 0.8) if run else (0.58, 0.92, 1.15)
        t_nat = nat * math.sqrt(L)
        reach = 0.98 * L
        s_max = 2 * math.sqrt(max(reach ** 2 - (crouch * L) ** 2, 0.0))
        period, duty = t_nat, duty_pref
        stride = speed * duty * period
        if stride > s_max:
            stride = s_max
            period = stride / (speed * duty)
            if period < 0.6 * t_nat:
                period = 0.6 * t_nat
                duty = stride / (speed * period)
        floor = 0.3 if run else 0.4
        if period < floor:
            period = floor
            duty = stride / (speed * period)
        if duty < 0.2:
            duty = 0.2
            stride = speed * duty * period
        drop = max(0.0, L - math.sqrt(max(reach ** 2 - (stride / 2) ** 2, 0.0))) + (0.03 if run else 0.012)
        lift = (0.34 if run else 0.2) * L
        return stride, period, duty, drop, lift

    for clip, speed, run in (("walk", walk_speed, False), ("run", run_speed, True)):
        stride, period, duty, drop, lift = plan(speed, run=run)
        motion.bake(rig, clip, period, _gait(q, speed=speed, period=period, duty=duty, lift=lift,
                                             bob=0.03 * L if run else 0.012 * L, drop=drop,
                                             head_down=6.0 if run else 0.0),
                    loop=True, min_keys=32, speed=round(speed, 4), stride=round(stride, 4), duty=round(duty, 3))
    # -- work: paw the ground, one fore-strike per half cycle; the body crouches a little
    def work_fn(t: float) -> dict:
        p = t / 1.1
        out: dict = {"body.pos": (0.0, -0.015, 0.0),
                     "head": (10.0, 4.0 * math.sin(2 * math.pi * p), 0.0),
                     "tail_1": (8.0, 12.0 * math.sin(4 * math.pi * p), 0.0),
                     "tail_2": (5.0, 16.0 * math.sin(4 * math.pi * p + 0.8), 0.0)}
        for tag, off in (("fl", 0.0), ("fr", 0.5)):
            ph = (p + off) % 1.0
            if ph < 0.22:                       # raise: the paw tucks up under the chest
                lift = motion.smooth(ph / 0.22) * 0.5 * q.leg_reach
                _plant(out, q, tag, q.upper_f, q.lower_f, -1.0, by=by, dy=-0.015, paw_lift=lift)
            elif ph < 0.34:                     # strike down onto the sand
                s = motion.smooth((ph - 0.22) / 0.12)
                _plant(out, q, tag, q.upper_f, q.lower_f, -1.0, by=by, dy=-0.015,
                       paw_lift=(1 - s) * 0.5 * q.leg_reach)
            else:                               # recover to the sand
                _plant(out, q, tag, q.upper_f, q.lower_f, -1.0, by=by, dy=-0.015)
        _plant_all(out, q, skip=("fl", "fr"))
        return out

    motion.bake(rig, "work", 1.1, work_fn, loop=True, event=[0.28, 0.78])
    # -- attack: crouch, coil, lunge with the jaw snapping at the event, recover; paws stay planted
    crouch = {"body.pos": (0.0, -0.045, -0.02), "head": (8.0, 0.0, 0.0), "jaw": (4.0, 0.0, 0.0),
              "tail_1": (-8.0, 0.0, 0.0), "tail_2": (-6.0, 0.0, 0.0)}
    coil = {**crouch, "body.pos": (0.0, -0.055, -0.045), "head": (12.0, 0.0, 0.0), "jaw": (14.0, 0.0, 0.0)}
    strike = {"body.pos": (0.0, -0.02, lunge), "head": (-6.0, 0.0, 0.0), "jaw": (30.0, 0.0, 0.0),
              "tail_1": (10.0, 0.0, 0.0), "tail_2": (8.0, 0.0, 0.0)}
    bite = {**strike, "jaw": (4.0, 0.0, 0.0), "head": (-2.0, 0.0, 0.0)}
    k = motion.keyframes([(0.0, {}), (0.30, coil), (0.44, strike), (0.50, bite), (0.62, bite),
                          (1.0, {})])

    def attack_fn(t: float) -> dict:
        out = k(t)
        _plant_all(out, q)
        return out

    motion.bake(rig, "attack", 1.15, attack_fn, loop=True, event=0.50)
    # -- hit: flinch back, head tuck, recover (one-shot); the body retreats from under planted paws
    flinch = {"body.pos": (0.0, 0.0, -0.05), "head": (-16.0, 0.0, 0.0), "jaw": (6.0, 0.0, 0.0),
              "tail_1": (-14.0, 0.0, 0.0), "tail_2": (-10.0, 0.0, 0.0)}
    kh = motion.keyframes([(0.0, {}), (0.08, flinch), (0.18, {**flinch, "body.pos": (0.0, 0.0, -0.03)}),
                           (0.45, {})])

    def hit_fn(t: float) -> dict:
        out = kh(t)
        _plant_all(out, q)
        return out

    motion.bake(rig, "hit", 0.45, hit_fn, loop=False)
    # -- die: stagger, topple onto the side, legs fold, hold (one-shot; may rest on the floor)
    stagger = {"body.pos": (0.0, -0.03, 0.0), "head": (10.0, 8.0, 0.0)}
    fall = {"body": (0.0, 0.0, -62.0), "body.pos": (-0.10, -by + 0.10, 0.0),
            "head": (6.0, -10.0, 14.0), "tail_1": (0.0, 0.0, -20.0)}
    flat = {"body": (0.0, 0.0, -88.0), "body.pos": (-0.14, -by + 0.085, 0.02),
            "head": (0.0, 16.0, 26.0), "jaw": (8.0, 0.0, 0.0), "tail_1": (0.0, 0.0, -34.0),
            "tail_2": (0.0, 0.0, -16.0)}
    folded = {**flat, "leg_fl": (30.0, 0.0, 0.0), "shin_fl": (-95.0, 0.0, 0.0),
              "leg_fr": (24.0, 0.0, 0.0), "shin_fr": (-88.0, 0.0, 0.0),
              "leg_rl": (34.0, 0.0, 0.0), "shin_rl": (-100.0, 0.0, 0.0),
              "leg_rr": (28.0, 0.0, 0.0), "shin_rr": (-92.0, 0.0, 0.0)}
    motion.bake(rig, "die", 1.35,
                motion.keyframes([(0.0, {}), (0.16, stagger), (0.55, fall), (0.85, flat), (1.05, folded),
                                  (1.35, folded)]),
                loop=False)
    # -- cheer: rear up on the hind legs, forelegs and head up (loop). The hind legs are
    # re-solved for the blended body on every sample, so the paws stay planted while the body
    # rises; the forelegs fold up against the chest — they are in the air, hand-keyed.
    rear_pose: dict = {"body": (-34.0, 0.0, 0.0), "body.pos": (0.0, 0.02, 0.0),
                       "head": (26.0, 0.0, 0.0), "jaw": (10.0, 0.0, 0.0),
                       "tail_1": (-30.0, 0.0, 0.0), "tail_2": (-24.0, 0.0, 0.0),
                       "leg_fl": (-95.0, 0.0, 0.0), "shin_fl": (-75.0, 0.0, 0.0), "paw_fl": (75.0, 0.0, 0.0),
                       "leg_fr": (-95.0, 0.0, 0.0), "shin_fr": (-75.0, 0.0, 0.0), "paw_fr": (75.0, 0.0, 0.0)}
    low: dict = {"body": (0.0, 0.0, 0.0), "head": (4.0, 0.0, 0.0), "tail_1": (-6.0, 0.0, 0.0)}
    motion.bake(rig, "cheer", 1.2,
                _blend_planted(q, [(0.0, low), (0.35, rear_pose), (0.62, rear_pose), (1.0, low)],
                               skip=("fl", "fr")),
                loop=True)
    return rig.clip_info


def write_quadruped(rig: rigs.Rig, q: Quad, out, *, name: str, title: str, description: str,
                    tags, faction: str, radius: float, walk_speed: float, notes: str,
                    previews: bool = True) -> dict:
    """Bake, write and check one quadruped package: GLB, previews, manifest, validation."""
    rig.build(unit=name)
    quad_clips(rig, q, walk_speed=walk_speed, run_speed=walk_speed * 2.2)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    glb = rig.scene.write(out / f"{name}.glb")
    rep = gltf.validate(glb, max_triangles=catalog.TRIANGLE_BUDGET["character"])
    checks = motion.check(glb, rig.clip_info, feet=PAWS)
    if previews:
        pv = out / "previews"
        pv.mkdir(exist_ok=True)
        for old in pv.glob("*.png"):
            old.unlink()
        preview.turntable(glb, pv / "turntable.png")
        units.closeup_turntable(glb, pv / "closeup.png")
        for clip in rig.clip_info:
            units.closeup_strip(glb, pv / f"clip_{clip}.png", clip)
    height = round(rep["bounds"]["max"][1], 3)
    catalog.write_manifest(
        out, name=name, kind="character", files=[f"{name}.glb"], title=title, description=description,
        tags=tags, height=height, clips=rig.clip_info, triangles=rep["triangles"],
        materials={"palette": "flat colours from one small atlas; never tinted",
                   rigs.GLOW: "emissive parts; scale emissive for effect"},
        props=rig.props, faction=faction, radius=radius,
        locomotion={"speed": walk_speed, "clip": "walk"}, notes=notes)
    pkg = catalog.validate_package(out)
    return {"name": name, "triangles": rep["triangles"], "height": height,
            "materials": rep["materials"], "validation": pkg, "checks": checks}

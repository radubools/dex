"""Checks for game-voice's `voice_speak`: filling a runtime text's slots, applying a package's reading rules, and keeping the candidate that still speaks live."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest  # noqa: E402

from utils import voice as v  # noqa: E402
from utils import voice_speak as vs  # noqa: E402


def test_read_filled_replaces_every_slot_in_order():
    text = "The store holds {$grain} modii against a need of {need}: that is {weeks} weeks of bread."
    assert vs.read_filled(text, ["200", "80", "18"]) == (
        "The store holds 200 modii against a need of 80: that is 18 weeks of bread."
    )
    # the reading is what live_words matches, so the template comes back out of it
    assert v.live_words(text, vs.read_filled(text, ["200", "80", "18"])) == text


def test_read_filled_demands_a_value_per_slot():
    with pytest.raises(ValueError):
        vs.read_filled("Two hands at {placed}: {$farmers} on the grain.", ["the horreum"])


def test_read_filled_keeps_the_reading_of_the_rest():
    text = "Right: {drawn} modii a month. Rome's 200,000 drew a million."
    assert vs.read_filled(text, ["80"]) == "Right: 80 modii a month. Rome's 200,000 drew a million."


def test_apply_readings_keeps_a_capital_it_replaces():
    rules = [(r"\bhorreum\b", "HOR-ee-um"), (r"\bjosephus\b", "jo-SEE-fus")]
    assert vs.apply_readings("grain at the horreum", rules) == "grain at the HOR-ee-um"
    assert vs.apply_readings("Josephus wrote it", rules) == "Jo-SEE-fus wrote it"


def test_apply_readings_opens_a_sentence_with_a_capital():
    rules = [(r"\b200,000\b", "two hundred thousand")]
    assert vs.apply_readings("200,000 rations", rules, "200,000 rations").startswith("Two hundred")
    # a reading that still opens with a figure keeps it, and no stray capital
    assert vs.apply_readings("18 weeks is not a season", [], "18 weeks is not a season") == (
        "18 weeks is not a season"
    )


def test_pick_words_prefers_the_candidate_that_stays_live():
    text = "The horreum stands at {$grain} modii."
    filled = vs.read_filled(text, ["292"])
    respelled = vs.apply_readings(filled, [(r"\bhorreum\b", "HOR-ee-um")])
    assert v.live_words(text, respelled) is None  # a respelling costs the live template
    assert vs.pick_words(text, [respelled, filled]) == filled
    # a text with nothing to lose keeps the first reading
    assert vs.pick_words(text, [filled]) == filled

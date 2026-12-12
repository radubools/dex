"""Checks for game-voice's `m5_takes`: the engine's languageRuns + splitText mirrored, flagging the takes M5 reads badly."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from utils import m5_takes as mt  # noqa: E402


def test_clean_words_have_no_problems():
    words = "补字。To fix, to mend, to patch. It has 7 strokes."
    assert mt.take_problems(words) == []


def test_a_lone_character_between_short_english_takes_slips():
    # "Yes." is under three words, so the engine merges it with the lone
    # character into one English take — the case M5 slips on
    problems = mt.take_problems("Yes. 补。To fix, to mend, to patch.")
    assert [p["kind"] for p in problems] == ["mixed-take"]
    assert "补" in problems[0]["take"]


def test_a_short_english_take_said_alone_is_flagged():
    # the neighbours are Chinese runs too long to absorb it, so "To repair."
    # is said alone — the take the model rambles over
    problems = mt.take_problems("补字。To repair. 这是答案。")
    assert [p["kind"] for p in problems] == ["short-take"]
    assert problems[0]["take"] == "To repair."


def test_a_short_english_take_joins_its_neighbour_instead():
    # the next run is English, so the short take joins it and nothing is said
    # alone; the lone Chinese run before it stays its own take
    assert mt.take_problems("补字。To repair. Here is the meaning.") == []


def test_a_long_english_run_is_cut_inside_a_word():
    words = ("The committee has reviewed the proposal again and again and it "
             "remains unresolved for now.")
    problems = mt.take_problems(words)
    assert [p["kind"] for p in problems] == ["mid-word-cut"]
    assert "|" in problems[0]["around"]


def test_a_newline_breaks_the_run_at_a_sentence_end():
    words = ("The committee has reviewed the proposal and it remains unresolved "
             "for now.\nIt will be reviewed once more later.")
    assert mt.take_problems(words) == []


def test_chinese_runs_are_never_merged_into_english():
    runs = mt.language_runs("That is fine. 补字。Here we go now.")
    assert [(r["lang"], r["text"]) for r in runs] == [
        ("English", "That is fine. "),
        ("Chinese", "补字。"),
        ("English", "Here we go now."),
    ]


def test_a_digits_only_run_joins_the_chinese_around_it():
    runs = mt.language_runs("2024年。")
    assert [(r["lang"], r["text"]) for r in runs] == [("Chinese", "2024年。")]

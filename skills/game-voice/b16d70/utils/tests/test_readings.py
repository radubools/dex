"""`utils.readings`: respellings applied whole and longest-first, live templates kept, slot fills, dead rules."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest  # noqa: E402

from utils import readings as r  # noqa: E402


def test_a_single_word_is_read_whole_and_keeps_its_capital():
    rules = {"aedile": "ah-EE-deel", "Titus": "TEE-tus"}
    assert r.respell("an aedile, and Aedilo stayed", rules) == "an ah-EE-deel, and Aedilo stayed"
    assert r.respell("Titus gave, said titulus", rules) == "TEE-tus gave, said titulus"
    # the card's own capital survives at the start of a sentence, and an
    # apostrophe rule ("aediles'") still matches where `\b` would not
    assert r.respell("Suetonius calls it", {"Suetonius": "soo-eh-OH-nee-us"}) == "Soo-eh-OH-nee-us calls it"
    assert r.respell("the aediles' games", {"aediles'": "ah-EE-dee-lz'"}) == "the ah-EE-dee-lz' games"


def test_the_longer_rule_wins_when_both_match():
    rules = {"cavea": "KAH-vay-ah", "ima cavea": "EE-mah KAH-vay-ah"}
    assert r.respell("the ima cavea and the cavea above", rules) == "the EE-mah KAH-vay-ah and the KAH-vay-ah above"


def test_a_phrase_rule_reads_the_digits_it_is_given():
    rules = {"the 100 days of Titus": "the hundred days of TEE-tus", "AD 80": "A.D. eighty"}
    assert r.respell("the 100 days of Titus, in AD 80", rules) == "the hundred days of TEE-tus, in A.D. eighty"


def test_a_respelling_keeps_a_live_template_only_when_it_does_not_cost_it():
    text = "The chest holds {$denarii} denarii after {days} days."
    plain = "The chest holds 100 denarii after 100 days."
    assert r.live_words(text, plain) == text  # the digits keep the card live
    pretty = r.respell(plain, {"denarii": "DEN-ah-ree-eye"})
    assert r.live_words(text, pretty) is None  # the respelling cost it the template
    assert r.keep_live(text, plain, pretty) == plain
    # a respelling outside the slots is what costs the template, so it is dropped
    assert r.keep_live(text + " Juvenal says it.", plain + " Juvenal says it.",
                       plain + " JOO-vih-nal says it.") == plain + " Juvenal says it."
    # a plain text has no live to lose, so its respelling is simply used
    assert r.keep_live("Salve!", "Salve!", "SAL-vay!") == "SAL-vay!"


def test_a_slot_another_card_proves_numeric_keeps_its_respelling():
    # a card whose only value is a bare read (`{$population}`) cannot vouch for
    # itself once its words are respelled, but the package's other cards can
    text = "Salve: the town has grown to {$population} mouths."
    plain = "Salve: the town has grown to 16 mouths."
    pretty = r.respell(plain, {"Salve": "SAL-vay"})
    assert r.live_words(text, pretty) is None
    assert r.keep_live(text, plain, pretty) == plain
    known = {"{$population}": True}
    assert r.keep_live(text, plain, pretty, known=known) == pretty
    assert r.live_words(text, pretty, known=known) == text  # and the card stays live


def test_slots_are_filled_in_order_and_counted():
    read = "a ring of {length} by {breadth}, {doors} doors"
    assert r.fill_slots(read, ["189", "156", "80"]) == "a ring of 189 by 156, 80 doors"
    with pytest.raises(ValueError):
        r.fill_slots(read, ["189", "156"])


def test_a_rule_matching_no_card_is_reported_not_silently_ignored():
    rules = {"velarium": "veh-LAH-ree-um", "naumachia": "now-MAH-kee-ah"}
    forms = ["the velarium was drawn out", "nothing foreign here"]
    assert r.unused_rules(rules, forms) == ["naumachia"]
    # a rule is used by the card as written, not by the reading it produced
    assert r.unused_rules(rules, ["the veh-LAH-ree-um, and one empty"]) == ["velarium", "naumachia"]

import pytest

from app.rules import Fact, Profile, assess, raise_one

P = Profile(day_since_delivery=5)


def M(code, number=None, present=True):
    return Fact("mother", code, present, number)


def B(code, number=None, present=True):
    return Fact("baby", code, present, number)


@pytest.mark.parametrize(
    "facts, rule, level",
    [
        ([M("pad_soaked_within_hour")], "M-BLEED-01", "red"),
        ([M("bleeding_heavy"), M("dizziness_fainting")], "M-BLEED-01", "red"),
        ([M("pads_soaked_count", 4)], "M-BLEED-02", "amber"),
        ([M("headache_severe"), M("vision_blurred")], "M-HTN-01", "red"),
        ([M("bp_systolic", 165), M("bp_diastolic", 100)], "M-HTN-02", "red"),
        ([M("bp_systolic", 145), M("bp_diastolic", 85), M("headache_severe")], "M-HTN-03", "red"),
        ([M("bp_systolic", 142), M("bp_diastolic", 88)], "M-HTN-04", "amber"),
        ([M("headache_severe")], "M-HTN-05", "amber"),
        ([M("fits")], "M-FITS-01", "red"),
        ([M("fever"), M("discharge_foul")], "M-SEPSIS-01", "red"),
        ([M("fever")], "M-FEVER-01", "amber"),
        ([M("wound_red_or_oozing")], "M-WOUND-01", "amber"),
        ([M("breathless")], "M-CLOT-01", "red"),
        ([M("calf_pain_swelling")], "M-CLOT-02", "amber"),
        ([B("not_feeding")], "B-FEED-01", "red"),
        ([B("feeding_poor")], "B-FEED-02", "amber"),
        ([B("breaths_per_minute", 64)], "B-BREATH-01", "red"),
        ([B("feels_cold")], "B-TEMP-01", "red"),
        ([B("jaundice_palms_soles")], "B-JAUN-01", "red"),
        ([B("jaundice_face_body")], "B-JAUN-03", "amber"),
        ([B("cord_red_or_pus")], "B-CORD-01", "amber"),
    ],
)
def test_rule_fires(facts, rule, level):
    a = assess(facts, P)
    assert rule in a.rule_ids
    assert a.level == level


@pytest.mark.parametrize(
    "facts",
    [
        [M("pads_soaked_count", 3)],
        [M("bp_systolic", 138), M("bp_diastolic", 88)],
        [M("fever", present=False)],
        [B("breaths_per_minute", 48)],
        [B("wet_nappies_count", 7)],
    ],
)
def test_near_misses_stay_green(facts):
    assert assess(facts, P).level == "green"


def test_jaundice_on_first_day_is_red():
    a = assess([B("jaundice_face_body")], Profile(day_since_delivery=0))
    assert "B-JAUN-02" in a.rule_ids and a.baby == "red"


def test_dyad_infection_raises_both():
    a = assess([M("fever"), B("feeding_poor")], P)
    assert "D-INF-01" in a.rule_ids
    assert a.mother == "red" and a.baby == "red"


def test_dyad_jaundice_with_poor_feeding_is_red():
    a = assess([B("feeding_poor"), B("jaundice_face_body")], P)
    assert a.baby == "red" and "D-JAUN-01" in a.rule_ids


def test_repeat_amber_escalates():
    a = assess([M("fever")], P, previous_rule_ids=["M-FEVER-01"])
    assert a.mother == "red" and "H-REPEAT-01" in a.rule_ids


def test_safety_word_forces_red():
    a = assess([], P, safety_hit="behosh")
    assert a.mother == "red" and "K-SAFETY-01" in a.rule_ids


def test_dismissal_never_lowers():
    a = assess([M("pad_soaked_within_hour")], P, dismissal=True)
    assert a.level == "red" and a.dismissal


def test_stopped_bp_medicine_only_matters_with_high_bp():
    assert assess([M("stopped_bp_medicine")], P).level == "green"
    assert assess([M("stopped_bp_medicine")], Profile(5, high_bp=True)).level == "amber"


def test_raise_one_caps_at_red():
    assert raise_one("red") == "red"

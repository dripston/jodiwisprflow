"""Clinical rules engine. AI extracts facts; these fixed rules decide the level.

Pure functions only: no database, no network. Every rule has an id, a level and a plain reason.
Rules are a DRAFT for demonstration and need sign-off from a qualified clinician before real use.
"""

from __future__ import annotations

from dataclasses import dataclass, field

RULES_VERSION = "2026.11-wispr.1"
LEVELS = ("green", "amber", "red")


def rank(level: str) -> int:
    return LEVELS.index(level)


def raise_one(level: str) -> str:
    return LEVELS[min(rank(level) + 1, 2)]


def worst(*levels: str) -> str:
    return max(levels, key=rank) if levels else "green"


@dataclass(frozen=True)
class Fact:
    subject: str  # mother | baby
    code: str
    present: bool = True
    number: float | None = None
    quote: str = ""


@dataclass
class Fired:
    rule_id: str
    subject: str
    level: str
    reason: str


@dataclass
class Assessment:
    mother: str = "green"
    baby: str = "green"
    fired: list[Fired] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    dismissal: bool = False

    @property
    def level(self) -> str:
        return worst(self.mother, self.baby)

    @property
    def rule_ids(self) -> list[str]:
        return [f.rule_id for f in self.fired]

    @property
    def reason_text(self) -> str:
        return "; ".join(dict.fromkeys(f.reason for f in self.fired if f.level != "green"))


@dataclass(frozen=True)
class Profile:
    day_since_delivery: int = 1
    high_bp: bool = False


class _Facts:
    """Lookup helper over one subject's facts (latest value wins)."""

    def __init__(self, facts: list[Fact], subject: str) -> None:
        self._by: dict[str, Fact] = {f.code: f for f in facts if f.subject == subject}

    def has(self, *codes: str) -> bool:
        return any(c in self._by and self._by[c].present for c in codes)

    def num(self, code: str) -> float | None:
        f = self._by.get(code)
        return f.number if f and f.present else None


def _mother_rules(m: _Facts, p: Profile) -> list[Fired]:
    out: list[Fired] = []

    def fire(rid: str, level: str, reason: str) -> None:
        out.append(Fired(rid, "mother", level, reason))

    pads = m.num("pads_soaked_count")
    sys_bp, dia_bp = m.num("bp_systolic") or 0, m.num("bp_diastolic") or 0
    high = sys_bp >= 140 or dia_bp >= 90

    if m.has("pad_soaked_within_hour", "clots_large") or (m.has("bleeding_heavy") and m.has("dizziness_fainting")):
        fire("M-BLEED-01", "red", "Heavy bleeding after delivery")
    elif m.has("bleeding_heavy") or (pads is not None and pads >= 4):
        fire("M-BLEED-02", "amber", "More bleeding than expected")
    if m.has("headache_severe") and m.has("vision_blurred", "swelling_face_hands"):
        fire("M-HTN-01", "red", "Severe headache with blurred vision or swelling")
    if sys_bp >= 160 or dia_bp >= 110:
        fire("M-HTN-02", "red", f"Very high BP ({sys_bp:.0f}/{dia_bp:.0f})")
    elif high and m.has("headache_severe", "vision_blurred"):
        fire("M-HTN-03", "red", "High BP with headache or vision change")
    elif high:
        fire("M-HTN-04", "amber", f"High BP ({sys_bp:.0f}/{dia_bp:.0f})")
    if not high and m.has("headache_severe", "vision_blurred") and not any(f.rule_id == "M-HTN-01" for f in out):
        fire("M-HTN-05", "amber", "Severe headache or blurred vision")
    if m.has("fits", "unconscious"):
        fire("M-FITS-01", "red", "Fits or unconsciousness")
    if m.has("fever") and m.has("discharge_foul", "abdominal_pain_severe"):
        fire("M-SEPSIS-01", "red", "Fever with foul discharge or severe belly pain")
    elif m.has("fever"):
        fire("M-FEVER-01", "amber", "Fever")
    if m.has("wound_red_or_oozing"):
        if m.has("fever"):
            fire("M-WOUND-02", "red", "Infected stitches with fever")
        else:
            fire("M-WOUND-01", "amber", "Stitches red or oozing")
    if m.has("breast_red_painful"):
        fire("M-BREAST-01", "amber", "Red, painful breast")
    if m.has("breathless", "chest_pain"):
        fire("M-CLOT-01", "red", "Breathlessness or chest pain")
    if m.has("calf_pain_swelling"):
        fire("M-CLOT-02", "amber", "Calf pain or swelling")
    if m.has("stopped_bp_medicine") and p.high_bp:
        fire("M-MED-01", "amber", "Stopped BP medicine")
    if m.has("stopped_iron"):
        fire("M-MED-02", "green", "Stopped iron tablets (reminder)")
    return out


def _baby_rules(b: _Facts, p: Profile) -> list[Fired]:
    out: list[Fired] = []

    def fire(rid: str, level: str, reason: str) -> None:
        out.append(Fired(rid, "baby", level, reason))

    bpm = b.num("breaths_per_minute")
    nappies = b.num("wet_nappies_count")
    if b.has("not_feeding"):
        fire("B-FEED-01", "red", "Baby not feeding")
    elif b.has("feeding_poor"):
        fire("B-FEED-02", "amber", "Baby feeding poorly")
    if b.has("fits"):
        fire("B-FITS-01", "red", "Baby having fits")
    if b.has("breathing_fast") or (bpm is not None and bpm >= 60):
        fire("B-BREATH-01", "red", "Baby breathing fast")
    if b.has("chest_indrawing"):
        fire("B-BREATH-02", "red", "Baby's chest pulling in")
    if b.has("feels_hot", "feels_cold"):
        fire("B-TEMP-01", "red", "Baby too hot or too cold")
    if b.has("lethargic"):
        fire("B-ACT-01", "red", "Baby very sleepy, hardly moving")
    if b.has("jaundice_palms_soles"):
        fire("B-JAUN-01", "red", "Yellow palms or soles")
    elif b.has("jaundice_face_body"):
        if p.day_since_delivery < 1:
            fire("B-JAUN-02", "red", "Yellow skin in the first day")
        else:
            fire("B-JAUN-03", "amber", "Yellow face or body")
    if b.has("cord_red_or_pus"):
        fire("B-CORD-01", "amber", "Cord red or with pus")
    if b.has("vomiting_everything"):
        fire("B-VOMIT-01", "red", "Baby vomiting everything")
    if nappies is not None and nappies < 6 and p.day_since_delivery > 5:
        fire("B-WET-01", "amber", "Fewer than 6 wet nappies")
    return out


def assess(
    facts: list[Fact],
    profile: Profile,
    previous_rule_ids: list[str] | None = None,
    safety_hit: str | None = None,
    safety_subject: str = "mother",
    dismissal: bool = False,
) -> Assessment:
    m, b = _Facts(facts, "mother"), _Facts(facts, "baby")
    a = Assessment(dismissal=dismissal)
    a.fired = _mother_rules(m, profile) + _baby_rules(b, profile)

    for f in a.fired:
        if f.level == "green":
            a.notes.append(f.reason)
            continue
        if f.subject == "mother":
            a.mother = worst(a.mother, f.level)
        else:
            a.baby = worst(a.baby, f.level)

    # Dyad rules: mother and baby are judged as one pair.
    if m.has("fever") and b.has("feeding_poor", "feels_hot", "lethargic"):
        a.mother, a.baby = raise_one(a.mother), raise_one(a.baby)
        a.fired.append(Fired("D-INF-01", "both", worst(a.mother, a.baby), "Mother's fever with baby unwell: possible shared infection"))
    if m.has("breast_red_painful") and b.has("feeding_poor"):
        a.baby = worst(a.baby, "amber")
        a.fired.append(Fired("D-FEED-01", "baby", "amber", "Breast problem is affecting baby's feeding"))
    if b.has("feeding_poor") and b.has("jaundice_face_body", "jaundice_palms_soles"):
        a.baby = "red"
        a.fired.append(Fired("D-JAUN-01", "baby", "red", "Yellow baby who is not feeding well"))

    # History: the same amber sign twice in a row is escalated.
    previous = set(previous_rule_ids or [])
    repeats = [f for f in a.fired if f.level == "amber" and f.rule_id in previous]
    for f in repeats:
        if f.subject in ("mother", "both"):
            a.mother = raise_one(a.mother)
        if f.subject in ("baby", "both"):
            a.baby = raise_one(a.baby)
    if repeats:
        a.fired.append(Fired("H-REPEAT-01", repeats[0].subject, "red", "Same warning sign again since the last call"))

    # Keyword safety net: runs on the raw words, independent of extraction.
    if safety_hit:
        if safety_subject == "baby":
            a.baby = "red"
        else:
            a.mother = "red"
        a.fired.append(Fired("K-SAFETY-01", safety_subject, "red", f"Emergency word heard: '{safety_hit}'"))

    # X-DISMISS-01: "she's fine" is recorded but never lowers a level.
    return a

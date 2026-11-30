"""One check-in, end to end: words -> facts -> record -> rules -> ticket -> what Jodi says."""

from __future__ import annotations

from typing import Any

from app import scripts, tickets
from app.extract import LABELS, extract
from app.rules import RULES_VERSION, Fact, Profile, assess, worst
from app.seed import nearest_facility
from app.store import Store, day_since, iso, new_id, now

NUMERIC = {"pads_soaked_count", "bp_systolic", "bp_diastolic", "breaths_per_minute", "wet_nappies_count", "weight_grams"}
HIGH_BP = {"high_bp_in_pregnancy", "pre_eclampsia", "high_bp"}


def profile_for(mother: dict[str, Any]) -> Profile:
    return Profile(day_since_delivery=day_since(mother.get("delivery_date")),
                   high_bp=bool(HIGH_BP & set(mother.get("complications") or [])))  # fmt: skip


def describe(code: str, present: bool, number: float | None) -> str:
    label = LABELS.get(code, code.replace("_", " "))
    if not present:
        return f"No {label.lower()}"
    if number is not None:
        unit = " g" if code == "weight_grams" else ("/min" if code == "breaths_per_minute" else "")
        return f"{label}: {number:g}{unit}"
    return label


def save_facts(store: Store, mother: dict[str, Any], facts: list[Fact], source: str, source_phone: str,
               interaction_id: str) -> list[dict[str, Any]]:  # fmt: skip
    """Append facts to her record. The same fact twice in one call is stored once."""
    have = {(e["subject"], e["code"], e["numeric_value"]) for e in store.entries(mother["id"]) if interaction_id and e["interaction_id"] == interaction_id}
    saved = []
    for f in facts:
        if (f.subject, f.code, f.number) in have:
            continue
        saved.append(store.add_entry(
            mother["id"], subject=f.subject, kind="vital" if f.code in NUMERIC else "symptom", code=f.code,
            value=describe(f.code, f.present, f.number), numeric_value=f.number if f.present else None,
            quote=f.quote, source=source, source_phone=source_phone, interaction_id=interaction_id,
        ))  # fmt: skip
        have.add((f.subject, f.code, f.number))
    return saved


def call_facts(store: Store, mother_id: str, interaction_id: str, fallback: list[Fact]) -> list[Fact]:
    """Everything recorded in this call so far (mid-call checks and the end-of-call pass merge)."""
    if not interaction_id:
        return fallback
    rows = [e for e in store.entries(mother_id) if e["interaction_id"] == interaction_id and e["code"]]
    return [Fact(e["subject"], e["code"], not e["value"].startswith("No "), e["numeric_value"]) for e in rows] or fallback


def run_checkin(store: Store, mother: dict[str, Any], transcript: str, *, source: str = "mother_reported",
                source_phone: str = "", interaction_id: str = "", language: str | None = None,
                llm_budget: float | None = None) -> dict[str, Any]:  # fmt: skip
    interaction_id = interaction_id or new_id("sim")
    language = language or mother.get("language") or "en"
    ex = extract(transcript) if llm_budget is None else extract(transcript, llm_budget)
    saved = save_facts(store, mother, ex.facts, source, source_phone, interaction_id)

    prev = store.one(
        "SELECT * FROM assessments WHERE mother_id = ? AND interaction_id != ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        mother["id"], interaction_id,
    )
    a = assess(call_facts(store, mother["id"], interaction_id, ex.facts), profile_for(mother),
               previous_rule_ids=(prev or {}).get("rule_ids"), safety_hit=ex.safety_hit,
               safety_subject=ex.safety_subject, dismissal=ex.dismissal)  # fmt: skip
    fired = [{"rule_id": f.rule_id, "subject": f.subject, "level": f.level, "reason": f.reason} for f in a.fired]
    store.insert("assessments", {
        "id": new_id("as"), "mother_id": mother["id"], "interaction_id": interaction_id, "mother_level": a.mother,
        "baby_level": a.baby, "rule_ids": a.rule_ids, "reasons": fired, "engine": ex.engine,
        "rules_version": RULES_VERSION, "created_at": iso(),
    })  # fmt: skip

    ticket = None
    if a.level != "green":
        subjects = [s for s, lvl in (("mother", a.mother), ("baby", a.baby)) if lvl != "green"]
        ticket = tickets.raise_ticket(store, mother, a.level, subjects, a.rule_ids, a.reason_text, a.dismissal)
    else:
        ticket = store.open_ticket(mother["id"])
        if ticket and ex.dismissal:
            # "she's fine" while an alert is open: recorded, the alert stays exactly where it is
            ticket = tickets.raise_ticket(store, mother, ticket["level"], ticket["subjects"], [], ticket["reason_text"], True)
        elif ticket and ticket["state"] == "reached":
            ok, _ = tickets.can_close(store, ticket)
            if ok:
                ticket = tickets.close(store, ticket["id"], "system")
    refresh_status(store, mother["id"])

    facility = nearest_facility(mother.get("lat"), mother.get("lng"),
                                "emergency_baby" if a.baby == "red" and a.mother != "red" else "emergency")  # fmt: skip
    script_id = scripts.choose(a.level, a.rule_ids, a.baby, a.mother)
    say_verbatim = scripts.say(script_id, language, name=mother["name"], facility=facility["name"]) if script_id else None
    dm = tickets.decision_maker(mother)
    return {
        "interaction_id": interaction_id,
        "engine": ex.engine,
        "facts": [{"subject": f.subject, "code": f.code, "present": f.present, "number": f.number,
                   "text": describe(f.code, f.present, f.number), "quote": f.quote} for f in ex.facts],  # fmt: skip
        "saved_entry_ids": [e["id"] for e in saved],
        "level": a.level,
        "mother_level": a.mother,
        "baby_level": a.baby,
        "rules": fired,
        "notes": a.notes,
        "dismissal": a.dismissal,
        "script_id": script_id,
        "say_verbatim": say_verbatim,
        "dismissal_reply": scripts.say("DISMISSAL", language) if a.dismissal and (a.level != "green" or ticket) else None,
        "reply": say_verbatim or (scripts.say("DISMISSAL", language) if a.dismissal and ticket else scripts.green(language, mother["name"])),
        "transfer_to": dm["phone"] if (a.level == "red" and dm) else None,
        "facility": {"name": facility["name"], "distance_km": facility["distance_km"]} if a.level == "red" else None,
        "ticket": ticket,
    }


def refresh_status(store: Store, mother_id: str) -> None:
    last = store.last_assessment(mother_id)
    m_level = last["mother_level"] if last else "green"
    b_level = last["baby_level"] if last else "green"
    t = store.open_ticket(mother_id)
    if t:  # an open ticket keeps the colour until a human closes it
        if "mother" in t["subjects"]:
            m_level = worst(m_level, t["level"])
        if "baby" in t["subjects"] or "both" in t["subjects"]:
            b_level = worst(b_level, t["level"])
    store.update("mothers", mother_id, status=m_level, baby_status=b_level)


def summary_text(store: Store, mother: dict[str, Any]) -> str:
    """Short spoken history: what a doctor hears when she hands over her phone."""
    day = day_since(mother.get("delivery_date"))
    parts = [f"{mother['name']}, day {day} after a {str(mother.get('delivery_type') or 'normal').replace('_', '-')} delivery."]
    if mother.get("complications"):
        parts.append("History: " + ", ".join(c.replace("_", " ") for c in mother["complications"]) + ".")
    if mother.get("birth_weight_grams"):
        parts.append(f"Baby {mother['birth_weight_grams'] / 1000:.1f} kg at birth.")
    recent = [e for e in store.entries(mother["id"]) if e["kind"] in ("symptom", "vital") and not e["value"].startswith("No ")][-5:]
    if recent:
        parts.append("Recent: " + "; ".join(f"{e['subject']} {e['value'].lower()}" for e in recent) + ".")
    t = store.open_ticket(mother["id"])
    parts.append(f"Open {t['level']} alert: {t['reason_text']}." if t else "No open alerts.")
    return " ".join(parts)


def stamp() -> str:
    return iso(now())

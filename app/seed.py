"""Synthetic demo data. No real people, phones or records."""

from __future__ import annotations

import os

from datetime import timedelta
from math import asin, cos, radians, sin, sqrt

from app.store import Store, iso, now

# Real public hospitals; services and beds are demo values, not live data.
FACILITIES = [
    {"id": "f_vani", "name": "Vani Vilas Women & Children Hospital", "type": "government", "lat": 12.9601, "lng": 77.5738,
     "services": ["labour_room", "c_section", "blood_bank", "newborn_care", "phototherapy"], "open_24x7": True},
    {"id": "f_bowring", "name": "Bowring & Lady Curzon Hospital", "type": "government", "lat": 12.9822, "lng": 77.6043,
     "services": ["labour_room", "c_section", "blood_bank", "newborn_care"], "open_24x7": True},
    {"id": "f_ghosha", "name": "Ghosha Hospital, Shivajinagar", "type": "government", "lat": 12.9857, "lng": 77.6040,
     "services": ["labour_room", "newborn_care"], "open_24x7": True},
    {"id": "f_phc", "name": "Urban PHC, Jayanagar", "type": "government", "lat": 12.9250, "lng": 77.5838,
     "services": ["routine_checkup", "vaccination"], "open_24x7": False},
]  # fmt: skip

NEEDS = {
    "emergency": "labour_room",
    "emergency_mother": "blood_bank",
    "emergency_baby": "newborn_care",
    "phototherapy": "phototherapy",
    "routine_checkup": None,
}


def km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    dlat, dlng = radians(lat2 - lat1), radians(lng2 - lng1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlng / 2) ** 2
    return round(6371 * 2 * asin(sqrt(a)), 1)


def nearest_facility(lat: float | None, lng: float | None, need: str = "emergency") -> dict:
    """Emergencies never consider price: nearest capable government facility, open 24x7."""
    lat, lng = lat or 12.9716, lng or 77.5946
    service = NEEDS.get(need, "labour_room")
    options = [f for f in FACILITIES if (service is None or service in f["services"])]
    if need.startswith("emergency") or need == "phototherapy":
        options = [f for f in options if f["open_24x7"]]
    best = min(options, key=lambda f: km(lat, lng, f["lat"], f["lng"]))
    return {**best, "distance_km": km(lat, lng, best["lat"], best["lng"])}


def demo_phone(name: str, fallback: str) -> str:
    """Real handsets for a live demo call can be set with DEMO_MOTHER_PHONE etc.; otherwise fake numbers."""
    return os.environ.get(name, "").strip() or fallback


def seed(store: Store) -> None:
    t = now()
    store.insert("ashas", {"id": "a_001", "name": os.environ.get("DEMO_ASHA_NAME", "").strip() or "Sunita",
                           "phone": demo_phone("DEMO_ASHA_PHONE", "+919800000009"), "village": "Jayanagar ward"})
    store.insert("ashas", {"id": "a_002", "name": "Roopa", "phone": "+919800000019", "village": "Shivajinagar ward"})

    mothers = [
        {"id": "m_001", "name": "Lakshmi", "phone": demo_phone("DEMO_MOTHER_PHONE", "+919800000001"), "language": "kn", "days": 4, "type": "c_section",
         "complications": ["high_bp_in_pregnancy"], "family": [{"name": "Ravi", "relation": "husband", "phone": demo_phone("DEMO_HUSBAND_PHONE", "+919800000002"), "decision_maker": True}],
         "asha": "a_001", "weight": 2600, "gest": 38, "lat": 12.93, "lng": 77.58},
        {"id": "m_002", "name": "Kavya", "phone": "+919800000003", "language": "hi", "days": 9, "type": "normal",
         "complications": [], "family": [{"name": "Mahesh", "relation": "husband", "phone": "+919800000004", "decision_maker": True}],
         "asha": "a_001", "weight": 3000, "gest": 39, "lat": 12.95, "lng": 77.60},
        {"id": "m_003", "name": "Fathima", "phone": "+919800000005", "language": "en", "days": 2, "type": "normal",
         "complications": ["preterm"], "family": [{"name": "Salma", "relation": "mother-in-law", "phone": "+919800000006", "decision_maker": True}],
         "asha": "a_002", "weight": 2300, "gest": 36, "lat": 12.98, "lng": 77.61},
    ]  # fmt: skip
    for i, m in enumerate(mothers):
        delivered = t - timedelta(days=m["days"])
        store.insert("mothers", {
            "id": m["id"], "name": m["name"], "phone": m["phone"], "language": m["language"],
            "delivery_date": delivered.date().isoformat(), "delivery_type": m["type"],
            "complications": m["complications"], "family": m["family"], "asha_id": m["asha"], "baby_name": None,
            "birth_weight_grams": m["weight"], "gestation_weeks": m["gest"], "lat": m["lat"], "lng": m["lng"],
            "status": "green", "baby_status": "green", "consent_at": iso(delivered + timedelta(hours=20)),
            "created_at": iso(t - timedelta(minutes=10 * (3 - i))),
        })  # fmt: skip
        store.add_entry(m["id"], subject="mother", kind="onboarding", source="document_extracted",
                        value=f"Delivered {m['type'].replace('_', '-')} on {delivered.date().isoformat()}; baby {m['weight']} g at {m['gest']} weeks",
                        at=delivered + timedelta(hours=20))  # fmt: skip
        for c in m["complications"]:
            store.add_entry(m["id"], subject="mother", kind="note", source="document_extracted",
                            value=c.replace("_", " ").capitalize(), at=delivered + timedelta(hours=20))  # fmt: skip

    # Kavya's day-8 visit: ASHA measured normal values (so the demo starts with history)
    store.add_entry("m_002", subject="mother", kind="vital", code="bp_systolic", numeric_value=124,
                    value="BP 124/80", source="asha_measured", source_phone=demo_phone("DEMO_ASHA_PHONE", "+919800000009"), at=t - timedelta(days=1))  # fmt: skip
    store.add_entry("m_002", subject="baby", kind="vital", code="weight_grams", numeric_value=3150,
                    value="Weight 3150 g", source="asha_measured", source_phone=demo_phone("DEMO_ASHA_PHONE", "+919800000009"), at=t - timedelta(days=1))  # fmt: skip

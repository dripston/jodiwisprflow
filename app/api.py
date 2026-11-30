"""REST API for the dashboard: ASHA priority list, her record, live check-ins, alerts."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import tickets
from app.calls import place_call
from app.pipeline import refresh_status, run_checkin, summary_text
from app.seed import seed
from app.store import Store, day_since, get_store, iso, new_id, normalise_phone, now

router = APIRouter(prefix="/api", tags=["dashboard"])

MILESTONES = [1, 3, 4, 5, 7, 14, 21, 28, 42]
HIGH_RISK = {"c_section", "high_bp_in_pregnancy", "low_birth_weight", "preterm"}
SPEAKER_SOURCE = {"mother": "mother_reported", "family": "family_reported", "asha": "asha_measured", "doctor": "doctor_verified"}


def is_high_risk(m: dict[str, Any]) -> bool:
    flags = set(m.get("complications") or []) | {m.get("delivery_type") or ""}
    weight, gest = m.get("birth_weight_grams") or 3000, m.get("gestation_weeks") or 40
    return bool(flags & HIGH_RISK) or weight < 2500 or gest < 37


def next_call(store: Store, m: dict[str, Any]) -> dict[str, Any]:
    day = day_since(m["delivery_date"])
    t = store.open_ticket(m["id"])
    if t and t["level"] == "amber":
        return {"day": day, "when": "in 6 hours", "why": "Amber recheck"}
    if t and t["level"] == "red":
        return {"day": day, "when": "2 hours after she is reached", "why": "Red follow-up"}
    days = list(range(1, 11)) + MILESTONES if is_high_risk(m) else MILESTONES
    upcoming = sorted(d for d in set(days) if d > day)
    if not upcoming:
        return {"day": day, "when": "care complete", "why": "Day 42 reached"}
    d = upcoming[0]
    when = (date.fromisoformat(m["delivery_date"]) + timedelta(days=d)).isoformat()
    why = "Daily call (high-risk, days 1-10)" if d <= 10 and d not in MILESTONES else f"Day {d} milestone"
    if d == 42:
        why = "Day 42: mother's check-up and baby's 6-week vaccines"
    return {"day": d, "when": when, "why": why}


def card(store: Store, m: dict[str, Any]) -> dict[str, Any]:
    t = store.open_ticket(m["id"])
    asha = store.asha(m.get("asha_id"))
    return {
        **{k: m[k] for k in ("id", "name", "phone", "language", "delivery_date", "delivery_type", "status", "baby_status")},
        "day": day_since(m["delivery_date"]),
        "level": max(m["status"], m["baby_status"], key=["green", "amber", "red"].index),
        "high_risk": is_high_risk(m),
        "asha": asha["name"] if asha else None,
        "open_ticket": {k: t[k] for k in ("id", "level", "state", "reason_text", "dismissed_by_family")} if t else None,
    }


@router.get("/mothers")
def list_mothers() -> list[dict[str, Any]]:
    store = get_store()
    rank = {"red": 0, "amber": 1, "green": 2}
    cards = [card(store, m) for m in store.mothers()]
    return sorted(cards, key=lambda c: (rank[c["level"]], c["open_ticket"] is None, -c["day"]))


@router.get("/mothers/{mother_id}")
def get_mother(mother_id: str) -> dict[str, Any]:
    store = get_store()
    m = store.mother(mother_id)
    if not m:
        raise HTTPException(404, "mother not found")
    return {
        **card(store, m),
        "complications": m["complications"],
        "family": m["family"],
        "birth_weight_grams": m["birth_weight_grams"],
        "gestation_weeks": m["gestation_weeks"],
        "consent_at": m["consent_at"],
        "entries": list(reversed(store.entries(mother_id))),
        "tickets": store.all("SELECT * FROM tickets WHERE mother_id = ? ORDER BY created_at DESC", mother_id),
        "last_assessment": store.last_assessment(mother_id),
        "chain": store.verify_chain(mother_id),
        "next_call": next_call(store, m),
        "summary": summary_text(store, m),
        "calls": store.all("SELECT id, purpose, status, note, created_at FROM calls WHERE mother_id = ? AND direction = 'outbound' ORDER BY created_at DESC LIMIT 5", mother_id),
    }


class FamilyIn(BaseModel):
    name: str
    relation: str = "husband"
    phone: str
    decision_maker: bool = True


class RegisterIn(BaseModel):
    name: str = Field(min_length=1)
    phone: str = Field(min_length=10)
    language: str = "kn"
    delivery_date: str | None = None
    delivery_type: str = "normal"
    complications: list[str] = []
    birth_weight_grams: int | None = None
    gestation_weeks: int | None = None
    asha_id: str | None = "a_001"
    family: list[FamilyIn] = []
    call_now: bool = False


def register_mother(store: Store, data: dict[str, Any]) -> dict[str, Any]:
    phone = normalise_phone(data["phone"])
    if store.mother_by_phone(phone):
        raise HTTPException(409, "a mother with this phone is already registered")
    mid = new_id("m")
    delivered = data.get("delivery_date") or now().date().isoformat()
    store.insert("mothers", {
        "id": mid, "name": data["name"].strip(), "phone": phone, "language": data.get("language") or "kn",
        "delivery_date": delivered, "delivery_type": data.get("delivery_type") or "normal",
        "complications": data.get("complications") or [],
        "family": [{**f, "phone": normalise_phone(f["phone"])} for f in data.get("family") or []],
        "asha_id": data.get("asha_id"), "baby_name": None, "birth_weight_grams": data.get("birth_weight_grams"),
        "gestation_weeks": data.get("gestation_weeks"), "lat": 12.9716, "lng": 77.5946, "status": "green",
        "baby_status": "green", "consent_at": iso() if data.get("consent") else None, "created_at": iso(),
    })  # fmt: skip
    w = data.get("birth_weight_grams")
    store.add_entry(mid, subject="mother", kind="onboarding", source="asha_measured" if not data.get("consent") else "mother_reported",
                    value=f"Registered: {str(data.get('delivery_type') or 'normal').replace('_', '-')} delivery on {delivered}" + (f"; baby {w} g" if w else ""))  # fmt: skip
    for c in data.get("complications") or []:
        store.add_entry(mid, subject="mother", kind="note", source="asha_measured", value=c.replace("_", " ").capitalize())
    return store.mother(mid)  # type: ignore[return-value]


@router.post("/mothers", status_code=201)
def create_mother(body: RegisterIn) -> dict[str, Any]:
    store = get_store()
    m = register_mother(store, body.model_dump())
    call = place_call(store, m["phone"], "onboarding", m) if body.call_now else None
    return {"mother": card(store, m), "call": call}


class CheckinIn(BaseModel):
    transcript: str = Field(min_length=1, max_length=5000)
    speaker: str = "mother"
    language: str | None = None


@router.post("/mothers/{mother_id}/checkin")
def checkin(mother_id: str, body: CheckinIn) -> dict[str, Any]:
    """A spoken update typed or dictated in the dashboard: same pipeline as a phone call."""
    store = get_store()
    m = store.mother(mother_id)
    if not m:
        raise HTTPException(404, "mother not found")
    return run_checkin(store, m, body.transcript, source=SPEAKER_SOURCE.get(body.speaker, "mother_reported"),
                       source_phone=f"dashboard:{body.speaker}", language=body.language)  # fmt: skip


class CallIn(BaseModel):
    purpose: str = "checkin"
    to: str = "mother"  # mother | family


@router.post("/mothers/{mother_id}/call")
def call(mother_id: str, body: CallIn) -> dict[str, Any]:
    store = get_store()
    m = store.mother(mother_id)
    if not m:
        raise HTTPException(404, "mother not found")
    dm = tickets.decision_maker(m)
    phone = dm["phone"] if body.to == "family" and dm else m["phone"]
    return place_call(store, phone, body.purpose, m)


class ByIn(BaseModel):
    by: str = "asha"
    note: str = ""


@router.post("/tickets/{ticket_id}/{action}")
def ticket_action(ticket_id: str, action: str, body: ByIn) -> dict[str, Any]:
    store = get_store()
    try:
        if action == "ack":
            t = tickets.acknowledge(store, ticket_id, body.by)
        elif action == "reached":
            t = tickets.reached(store, ticket_id, body.by, body.note)
        elif action == "close":
            t = tickets.close(store, ticket_id, body.by)
        else:
            raise HTTPException(404, "unknown action")
    except tickets.TicketError as exc:
        raise HTTPException(409, str(exc)) from exc
    refresh_status(store, t["mother_id"])
    return t


@router.get("/ashas")
def ashas() -> list[dict[str, Any]]:
    return get_store().all("SELECT * FROM ashas ORDER BY name")


@router.post("/demo/fast-forward")
def fast_forward(minutes: int = 61) -> dict[str, Any]:
    """Demo: pretend time passed so unacknowledged alerts escalate."""
    n = tickets.escalate_due(get_store(), now() + timedelta(minutes=minutes))
    return {"escalated": n}


@router.post("/demo/reset")
def reset() -> dict[str, bool]:
    store = get_store()
    store.wipe()
    seed(store)
    return {"ok": True}

"""REST API for the React dashboard (frontend/). Shapes follow frontend/src/api/schemas.ts exactly."""

from __future__ import annotations

import logging
import secrets
import statistics
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app import slip, tickets
from app.calls import place_call
from app.config import get_settings
from app.pipeline import refresh_status, run_checkin, summary_text
from app.seed import FACILITIES, NEEDS, km, seed
from app.store import Store, day_since, get_store, iso, new_id, normalise_phone, now, parse_iso

router = APIRouter(prefix="/api", tags=["dashboard"])
log = logging.getLogger("jodi.api")

MILESTONES = [1, 3, 4, 5, 7, 14, 21, 28, 42]
HIGH_RISK = {"c_section", "high_bp_in_pregnancy", "low_birth_weight", "preterm"}
KINDS = {"symptom", "vital", "medicine", "note", "visit", "call", "onboarding"}
PURPOSES = {"onboarding", "checkin", "inbound", "asha", "doctor", "family_alert"}
RANK = {"green": 0, "amber": 1, "red": 2}


# ----------------------------------------------------------------------------- shapes

def is_high_risk(m: dict[str, Any]) -> bool:
    flags = set(m.get("complications") or []) | {m.get("delivery_type") or ""}
    weight, gest = m.get("birth_weight_grams") or 3000, m.get("gestation_weeks") or 40
    return bool(flags & HIGH_RISK) or weight < 2500 or gest < 37


def plan_days(m: dict[str, Any]) -> list[int]:
    return sorted(set(range(1, 11)) | set(MILESTONES)) if is_high_risk(m) else MILESTONES


def baby_of(m: dict[str, Any]) -> dict[str, Any]:
    return {"id": f"b_{m['id']}", "mother_id": m["id"], "name": m.get("baby_name"),
            "birth_weight_grams": m.get("birth_weight_grams"), "gestation_weeks": m.get("gestation_weeks"),
            "status": m.get("baby_status") or "green"}  # fmt: skip


def next_call_at(m: dict[str, Any]) -> str | None:
    day = day_since(m["delivery_date"])
    upcoming = [d for d in plan_days(m) if d > day]
    if not upcoming:
        return None
    return (date.fromisoformat(m["delivery_date"]) + timedelta(days=upcoming[0])).isoformat() + "T10:00:00+05:30"


def mother_out(store: Store, m: dict[str, Any]) -> dict[str, Any]:
    last = store.one("SELECT created_at FROM assessments WHERE mother_id = ? ORDER BY created_at DESC LIMIT 1", m["id"])
    dtype = m.get("delivery_type") if m.get("delivery_type") in {"normal", "c_section", "assisted"} else "normal"
    return {
        "id": m["id"], "name": m["name"], "phone": m["phone"], "family_phones": m.get("family") or [],
        "language": m["language"], "delivery_date": m["delivery_date"], "delivery_type": dtype,
        "complications": m.get("complications") or [], "risk_profile": "high" if is_high_risk(m) else "standard",
        "asha_id": m.get("asha_id"), "consent_at": m.get("consent_at"), "status": m.get("status") or "green",
        "day_since_delivery": day_since(m["delivery_date"]), "baby": baby_of(m),
        "last_checkin_at": last["created_at"] if last else None, "next_call_at": next_call_at(m),
    }  # fmt: skip


def entry_out(e: dict[str, Any], levels: dict[str, tuple[list[str], str]]) -> dict[str, Any]:
    rule_ids, level = levels.get(e.get("interaction_id") or "", ([], None))
    return {
        "id": e["id"], "mother_id": e["mother_id"], "subject": e["subject"],
        "subject_id": f"b_{e['mother_id']}" if e["subject"] == "baby" else e["mother_id"],
        "kind": e["kind"] if e["kind"] in KINDS else "note", "code": e.get("code"), "value": e.get("value"),
        "numeric_value": e.get("numeric_value"), "unit": None, "quote": e.get("quote") or None,
        "source": e["source"], "source_phone": e.get("source_phone") or None,
        "interaction_id": e.get("interaction_id") or None, "created_at": e["created_at"],
        "prev_hash": e["prev_hash"], "hash": e["hash"],
        "rule_ids": rule_ids if e["kind"] in {"symptom", "vital"} else [], "level": level if e["kind"] in {"symptom", "vital"} else None,
    }  # fmt: skip


def ticket_out(t: dict[str, Any]) -> dict[str, Any]:
    assigned = t.get("assigned_to") or []
    return {
        "id": t["id"], "mother_id": t["mother_id"], "subjects": t.get("subjects") or ["mother"], "level": t["level"],
        "rule_ids": t.get("rule_ids") or [], "state": t["state"], "reason_text": t.get("reason_text") or "",
        "dismissed_by_family": bool(t.get("dismissed_by_family")),
        "history": [{"at": h["at"], "state": h["state"], "by": h["by"], "note": h.get("note") or ""} for h in t.get("history") or []],
        "next_escalation_at": t.get("next_escalation_at"), "assigned_to": assigned if isinstance(assigned, list) else [assigned],
    }  # fmt: skip


def call_out(c: dict[str, Any]) -> dict[str, Any]:
    status = c.get("status") or ""
    outcome = {"failed": "no_answer", "not_placed": "no_answer", "no_answer": "no_answer"}.get(status, "completed")
    if c.get("note") in {"red", "amber"}:
        outcome = f"{c['note']}_flag"
    return {
        "interaction_id": c.get("interaction_id") or c["id"], "mother_id": c.get("mother_id") or "",
        "purpose": c["purpose"] if c.get("purpose") in PURPOSES else "checkin",
        "direction": c.get("direction") if c.get("direction") in {"inbound", "outbound"} else "outbound",
        "started_at": c["created_at"], "duration_seconds": 0, "answered": status not in {"failed", "not_placed", "no_answer"},
        "outcome": outcome, "summary": c.get("note") if status in {"failed", "not_placed"} else None,
    }  # fmt: skip


def get_mother_or_404(store: Store, mother_id: str) -> dict[str, Any]:
    m = store.mother(mother_id)
    if not m:
        raise HTTPException(404, "mother not found")
    return m


def assessment_levels(store: Store, mother_id: str) -> dict[str, tuple[list[str], str]]:
    rows = store.all("SELECT interaction_id, rule_ids, mother_level, baby_level FROM assessments WHERE mother_id = ?", mother_id)
    return {r["interaction_id"]: (r["rule_ids"] or [], max(r["mother_level"], r["baby_level"], key=RANK.get)) for r in rows}


# ----------------------------------------------------------------------------- mothers

@router.get("/mothers")
def list_mothers(status: str | None = None, asha_id: str | None = None, high_risk: bool | None = None,
                 q: str | None = None, day_min: int | None = None, day_max: int | None = None) -> list[dict[str, Any]]:  # fmt: skip
    store = get_store()
    out = []
    for m in store.mothers():
        o = mother_out(store, m)
        worst = max(o["status"], o["baby"]["status"], key=RANK.get)
        if status and worst != status:
            continue
        if asha_id and m.get("asha_id") != asha_id:
            continue
        if high_risk is not None and (o["risk_profile"] == "high") != high_risk:
            continue
        if q and q.lower() not in (m["name"] + m["phone"]).lower():
            continue
        if (day_min is not None and o["day_since_delivery"] < day_min) or (day_max is not None and o["day_since_delivery"] > day_max):
            continue
        out.append(o)
    return sorted(out, key=lambda o: (-RANK[max(o["status"], o["baby"]["status"], key=RANK.get)], -o["day_since_delivery"]))


@router.get("/mothers/{mother_id}")
def get_mother(mother_id: str) -> dict[str, Any]:
    store = get_store()
    m = get_mother_or_404(store, mother_id)
    return {"mother": mother_out(store, m), "baby": baby_of(m)}


@router.get("/mothers/{mother_id}/timeline")
def timeline(mother_id: str) -> list[dict[str, Any]]:
    store = get_store()
    get_mother_or_404(store, mother_id)
    levels = assessment_levels(store, mother_id)
    return [entry_out(e, levels) for e in reversed(store.entries(mother_id))]


@router.get("/mothers/{mother_id}/audit")
def audit(mother_id: str) -> dict[str, Any]:
    store = get_store()
    chain = store.verify_chain(mother_id)
    broken = None
    if not chain["valid"]:
        row = store.one("SELECT seq FROM entries WHERE id = ?", chain["broken_at"])
        broken = row["seq"] if row else 0
    return {"valid": chain["valid"], "entries": chain["entries"], "broken_at": broken}


@router.get("/mothers/{mother_id}/vitals")
def vitals(mother_id: str) -> dict[str, Any]:
    store = get_store()
    rows = store.entries(mother_id)
    out: dict[str, list[dict[str, Any]]] = {"bp": [], "baby_weight": [], "breaths_per_minute": []}
    systolic = {}
    for e in rows:
        if e["numeric_value"] is None:
            continue
        if e["code"] == "bp_systolic":
            systolic[e.get("interaction_id") or e["created_at"]] = e
        elif e["code"] == "bp_diastolic":
            s = systolic.get(e.get("interaction_id") or e["created_at"])
            if s:
                out["bp"].append({"at": e["created_at"], "source": e["source"], "systolic": s["numeric_value"], "diastolic": e["numeric_value"]})
        elif e["code"] == "weight_grams":
            out["baby_weight"].append({"at": e["created_at"], "source": e["source"], "grams": e["numeric_value"]})
        elif e["code"] == "breaths_per_minute":
            out["breaths_per_minute"].append({"at": e["created_at"], "source": e["source"], "value": e["numeric_value"]})
    for e in rows:  # seeded readings stored as text, e.g. "BP 124/80", "Weight 3150 g"
        v = e.get("value") or ""
        if e["code"] is None and v.startswith("BP ") and "/" in v:
            hi, lo = v[3:].split("/")[:2]
            out["bp"].append({"at": e["created_at"], "source": e["source"], "systolic": float(hi), "diastolic": float(lo.split()[0])})
        elif e["code"] is None and v.startswith("Weight ") and v.endswith(" g"):
            out["baby_weight"].append({"at": e["created_at"], "source": e["source"], "grams": float(v.split()[1])})
    for k in out:
        out[k].sort(key=lambda p: p["at"])
    return out


@router.get("/mothers/{mother_id}/summary")
def summary(mother_id: str) -> dict[str, str]:
    store = get_store()
    return {"summary_text": summary_text(store, get_mother_or_404(store, mother_id))}


@router.get("/mothers/{mother_id}/calls")
def mother_calls(mother_id: str) -> list[dict[str, Any]]:
    rows = get_store().all("SELECT * FROM calls WHERE mother_id = ? AND purpose != 'end' ORDER BY created_at DESC LIMIT 30", mother_id)
    return [call_out(c) for c in rows]


@router.get("/mothers/{mother_id}/planned-calls")
def planned_calls(mother_id: str) -> list[dict[str, Any]]:
    store = get_store()
    m = get_mother_or_404(store, mother_id)
    today, delivered = day_since(m["delivery_date"]), date.fromisoformat(m["delivery_date"])
    out = []
    t = store.open_ticket(mother_id)
    if t and t["state"] != "closed":
        due = now() + (timedelta(hours=2) if t["level"] == "red" else timedelta(hours=6))
        out.append({"id": f"p_{mother_id}_recheck", "day": today, "due_at": iso(due), "purpose": "checkin",
                    "reason": f"{t['level'].capitalize()} recheck", "status": "scheduled"})  # fmt: skip
    for d in plan_days(m):
        reason = "Daily call (high-risk, days 1-10)" if d <= 10 and d not in MILESTONES else f"Day {d} milestone"
        if d == 42:
            reason = "Day 42: mother's check-up and baby's 6-week vaccines"
        out.append({"id": f"p_{mother_id}_{d}", "day": d, "due_at": f"{(delivered + timedelta(days=d)).isoformat()}T10:00:00+05:30",
                    "purpose": "checkin", "reason": reason, "status": "done" if d < today else "scheduled"})  # fmt: skip
    return out


@router.get("/mothers/{mother_id}/facilities")
def facilities(mother_id: str, need: str | None = None) -> dict[str, Any]:
    store = get_store()
    m = get_mother_or_404(store, mother_id)
    need = need or ("emergency" if max(m["status"], m["baby_status"], key=RANK.get) == "red" else "routine_checkup")
    service = NEEDS.get(need, "labour_room")
    options = []
    for f in FACILITIES:
        has = service is None or service in f["services"]
        if not has or (need.startswith("emergency") and not f["open_24x7"]):
            continue
        reasons = ["Government: free care under JSY/JSSK"]
        if f["open_24x7"]:
            reasons.append("Open 24x7")
        if service:
            reasons.append(f"Has {service.replace('_', ' ')}")
        options.append({"id": f["id"], "name": f["name"], "type": f["type"], "phone": "108",
                        "distance_km": round(km(m["lat"] or 12.97, m["lng"] or 77.59, f["lat"], f["lng"]), 1),
                        "cost_band": "free", "open_24x7": f["open_24x7"], "availability": "24x7" if f["open_24x7"] else "9am-4pm",
                        "services": f["services"], "reasons": reasons})  # fmt: skip
    return {"need": need, "options": sorted(options, key=lambda o: o["distance_km"])}


# ----------------------------------------------------------------------------- register + calls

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
    delivery_type: str | None = None
    complications: list[str] = []
    birth_weight_grams: int | None = None
    gestation_weeks: int | None = None
    asha_id: str | None = "a_001"
    family: list[FamilyIn] = []
    call_now: bool = True


def register_mother(store: Store, data: dict[str, Any]) -> dict[str, Any]:
    """Create her record, or update it if this phone is already known (re-onboarding, or a seeded demo phone).
    Fields read from her discharge slip fill whatever the ASHA did not type; what the ASHA typed wins."""
    phone = normalise_phone(data["phone"])
    read = slip.latest_fields(phone)
    typed = {k: v for k, v in data.items() if v not in (None, [], "")}
    merged = {**read, **typed}
    weight = merged.get("birth_weight_grams") or merged.get("baby_birth_weight_grams")
    delivered = merged.get("delivery_date") or now().date().isoformat()
    record = {
        "name": data["name"].strip(), "language": merged.get("language") or "kn", "delivery_date": delivered,
        "delivery_type": merged.get("delivery_type") or "normal", "complications": merged.get("complications") or [],
        "family": [{**f, "phone": normalise_phone(f["phone"])} for f in data.get("family") or []],
        "asha_id": merged.get("asha_id") or "a_001", "birth_weight_grams": weight,
        "gestation_weeks": merged.get("gestation_weeks"), "status": "green", "baby_status": "green",
        "consent_at": iso() if data.get("consent") else None,
    }  # fmt: skip
    existing = store.mother_by_phone(phone)
    if existing:
        mid = existing["id"]  # keep her alert status: re-registering never clears a danger sign
        store.update("mothers", mid, **{k: v for k, v in record.items() if k not in {"status", "baby_status"}})
    else:
        mid = new_id("m")
        store.insert("mothers", {"id": mid, "phone": phone, "baby_name": None, "lat": 12.9716, "lng": 77.5946,
                                 "created_at": iso(), **record})  # fmt: skip
    source = "document_extracted" if read else "asha_measured"
    store.add_entry(mid, subject="mother", kind="onboarding", source=source,
                    value=f"Registered: {record['delivery_type'].replace('_', '-')} delivery on {delivered}"
                          + (f"; baby {weight} g" if weight else "")
                          + (f" at {record['gestation_weeks']} weeks" if record["gestation_weeks"] else ""))  # fmt: skip
    for c in record["complications"]:
        store.add_entry(mid, subject="mother", kind="note", source=source, value=c.replace("_", " ").capitalize())
    for med in merged.get("medicines") or []:
        what = " ".join(x for x in (med.get("name"), med.get("dose"), med.get("frequency")) if x)
        store.add_entry(mid, subject="mother", kind="medicine", source="document_extracted", value=what)
    return store.mother(mid)  # type: ignore[return-value]


def call_or_fail(store: Store, phone: str, purpose: str, m: dict[str, Any]) -> dict[str, Any]:
    r = place_call(store, phone, purpose, m)
    if not r["placed"]:
        raise HTTPException(503, r["reason"])
    return r


@router.post("/onboarding/register")
def register(body: RegisterIn) -> dict[str, Any]:
    store = get_store()
    m = register_mother(store, body.model_dump())
    if body.call_now:
        r = place_call(store, m["phone"], "onboarding", m)
        if not r["placed"]:
            log.warning("onboarding call not placed: %s", r["reason"])
    return {"mother": mother_out(store, m), "baby": baby_of(m)}


class StartCallIn(BaseModel):
    mother_id: str
    purpose: str = "checkin"


@router.post("/calls")
def start_call(body: StartCallIn) -> dict[str, str]:
    store = get_store()
    m = get_mother_or_404(store, body.mother_id)
    r = call_or_fail(store, m["phone"], body.purpose, m)
    return {"interaction_id": r.get("attempt_id") or r["call_id"]}


@router.get("/calls/recent")
def recent_calls() -> list[dict[str, Any]]:
    rows = get_store().all("SELECT * FROM calls WHERE purpose != 'end' ORDER BY created_at DESC LIMIT 50")
    return [call_out(c) for c in rows]


@router.get("/calls/{interaction_id:path}")
def call_detail(interaction_id: str) -> dict[str, Any]:
    store = get_store()
    c = store.one("SELECT * FROM calls WHERE interaction_id = ? OR id = ? ORDER BY created_at DESC LIMIT 1", interaction_id, interaction_id)
    if not c:
        raise HTTPException(404, "call not found")
    ended = store.one("SELECT transcript FROM calls WHERE interaction_id = ? AND transcript != '' LIMIT 1", interaction_id)
    transcript = (ended or c).get("transcript") or ""
    entries = store.all("SELECT * FROM entries WHERE interaction_id = ? AND kind IN ('symptom', 'vital')", interaction_id)
    facts = [{"subject": e["subject"], "code": e["code"] or "", "present": not (e["value"] or "").startswith("No "),
              "value": e["value"], "numeric_value": e["numeric_value"], "unit": None, "quote": e["quote"] or "",
              "confidence": 0.9} for e in entries]  # fmt: skip
    a = store.one("SELECT rule_ids FROM assessments WHERE interaction_id = ? ORDER BY created_at DESC LIMIT 1", interaction_id)
    turns = []
    for line in transcript.splitlines():
        who, sep, text = line.partition(":")
        if sep and who.strip().lower() in {"agent", "user", "caller", "jodi"}:
            role = "agent" if who.strip().lower() in {"agent", "jodi"} else "caller"
            turns.append({"role": role, "speaker": "Jodi" if role == "agent" else "Caller", "text": text.strip(), "en": ""})
    return {"call": call_out(c), "transcript": transcript, "facts": facts, "rule_ids": (a or {}).get("rule_ids") or [], "turns": turns}


@router.post("/onboarding/photo")
async def onboarding_photo(request: Request) -> dict[str, Any]:
    """Discharge-slip photo -> Sarvam Document AI job. The page polls the job until the fields are ready."""
    form = await request.form()
    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        raise HTTPException(422, "attach the slip photo as 'file'")
    content = await upload.read()
    phone = normalise_phone(str(form.get("phone") or ""))
    return await run_in_threadpool(slip.submit, upload.filename or "slip.jpg", content, upload.content_type or "image/jpeg", phone)


@router.get("/onboarding/photo/{job_id}")
def onboarding_photo_job(job_id: str) -> dict[str, Any]:
    return slip.poll(job_id)


# ----------------------------------------------------------------------------- tickets + ashas

@router.get("/tickets")
def list_tickets(state: str | None = None) -> list[dict[str, Any]]:
    store = get_store()
    if state:
        rows = store.all("SELECT * FROM tickets WHERE state = ? ORDER BY created_at DESC", state)
    else:
        rows = store.all("SELECT * FROM tickets ORDER BY created_at DESC")
    return [ticket_out(t) for t in rows]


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
    return ticket_out(store.one("SELECT * FROM tickets WHERE id = ?", ticket_id) or t)


@router.get("/ashas")
def ashas() -> list[dict[str, Any]]:
    store = get_store()
    out = []
    for a in store.all("SELECT * FROM ashas ORDER BY id"):
        n = store.one("SELECT COUNT(*) AS n FROM tickets t JOIN mothers m ON m.id = t.mother_id WHERE t.state != 'closed' AND m.asha_id = ?", a["id"])
        out.append({**a, "village": a.get("village") or "", "open_tasks": n["n"] if n else 0})
    return out


@router.get("/asha/{asha_id}/list")
def asha_list(asha_id: str) -> list[dict[str, Any]]:
    store = get_store()
    items = []
    for m in store.all("SELECT * FROM mothers WHERE asha_id = ?", asha_id):
        m = store.mother(m["id"]) or m
        t = store.open_ticket(m["id"])
        worst = max(m["status"], m["baby_status"], key=RANK.get)
        day = day_since(m["delivery_date"])
        if t:
            reason = f"{t['level'].capitalize()} alert: {t['reason_text']}"
        elif day in plan_days(m):
            reason = f"Day {day} visit due"
        else:
            reason = "Routine"
        priority = RANK[worst] * 100 + (50 if t else 0) + (10 if is_high_risk(m) else 0) + max(0, 42 - day) // 10
        items.append({"mother": mother_out(store, m), "baby": baby_of(m), "priority": priority, "reason": reason})
    return sorted(items, key=lambda i: -i["priority"])


# ----------------------------------------------------------------------------- stats

@router.get("/stats")
def stats() -> dict[str, Any]:
    store = get_store()
    mothers = store.mothers()
    open_t = store.all("SELECT level FROM tickets WHERE state != 'closed'")
    minutes, visited, total = [], 0, 0
    for t in store.all("SELECT * FROM tickets"):
        created = parse_iso(t["created_at"])
        ack = next((h for h in t["history"] if h["state"] in {"acknowledged", "reached"}), None)
        if ack:
            minutes.append((parse_iso(ack["at"]) - created).total_seconds() / 60)
        total += 1
        reached = next((h for h in t["history"] if h["state"] == "reached"), None)
        if reached and parse_iso(reached["at"]) - created <= timedelta(hours=24):
            visited += 1
    today = now().date().isoformat()
    calls_today = store.all("SELECT status FROM calls WHERE substr(created_at, 1, 10) = ? AND direction = 'outbound'", today)
    due_today = sum(1 for m in mothers if day_since(m["delivery_date"]) in plan_days(m))
    return {
        "mothers_enrolled": len(mothers),
        "active_dyads": sum(1 for m in mothers if day_since(m["delivery_date"]) <= 42),
        "open_alerts": {"red": sum(t["level"] == "red" for t in open_t), "amber": sum(t["level"] == "amber" for t in open_t)},
        "median_minutes_to_contact": round(statistics.median(minutes), 1) if minutes else None,
        "asha_visit_within_24h_pct": round(100 * visited / total) if total else None,
        "calls_today": {"scheduled": max(due_today, len(calls_today)),
                        "completed": sum(c["status"] in {"placed", "done"} for c in calls_today),
                        "missed": sum(c["status"] in {"failed", "not_placed", "no_answer"} for c in calls_today)},
        "asha_tasks_open": len(open_t),
    }  # fmt: skip


@router.get("/stats/status-by-day")
def status_by_day() -> list[dict[str, Any]]:
    store = get_store()
    days: dict[int, dict[str, int]] = {}
    for m in store.mothers():
        d = min(day_since(m["delivery_date"]), 42)
        row = days.setdefault(d, {"green": 0, "amber": 0, "red": 0})
        row[max(m["status"], m["baby_status"], key=RANK.get)] += 1
    return [{"day": d, **v} for d, v in sorted(days.items())]


# ----------------------------------------------------------------------------- doctor share link

SHARES: dict[str, dict[str, Any]] = {}
SESSIONS: dict[str, dict[str, Any]] = {}


class ShareIn(BaseModel):
    by: str = "asha"


@router.post("/mothers/{mother_id}/share")
def share(mother_id: str, body: ShareIn, request: Request) -> dict[str, Any]:
    store = get_store()
    get_mother_or_404(store, mother_id)
    token, code = secrets.token_urlsafe(12), f"{secrets.randbelow(10**6):06d}"
    expires = now() + timedelta(hours=24)
    SHARES[token] = {"mother_id": mother_id, "code": code, "expires": expires}
    log.warning("share code for %s: %s (no SMS/Telegram channel in this build)", mother_id, code)
    base = get_settings().public_base_url or str(request.base_url).rstrip("/")
    return {"url": f"{base.rstrip('/')}/share/{token}", "expires_at": iso(expires), "code_sent": False}


class CodeIn(BaseModel):
    code: str = ""


@router.post("/share/{token}/verify")
def share_verify(token: str, body: CodeIn) -> dict[str, str]:
    s = SHARES.get(token)
    if not s or s["expires"] < now():
        raise HTTPException(403, "link expired")
    if not secrets.compare_digest(body.code.strip(), s["code"]):
        raise HTTPException(401, "wrong code")
    session, expires = secrets.token_urlsafe(16), now() + timedelta(minutes=30)
    SESSIONS[session] = {"token": token, "expires": expires}
    return {"session": session, "expires_at": iso(expires)}


@router.post("/share/{token}/code")
def share_code(token: str) -> dict[str, bool]:
    if token not in SHARES:
        raise HTTPException(403, "link expired")
    return {"ok": True}


@router.get("/share/{token}/record")
def share_record(token: str, x_share_session: str = Header(default="")) -> dict[str, Any]:
    sess = SESSIONS.get(x_share_session)
    if not sess or sess["token"] != token or sess["expires"] < now():
        raise HTTPException(403, "session expired")
    store = get_store()
    m = get_mother_or_404(store, SHARES[token]["mother_id"])
    t = store.open_ticket(m["id"])
    levels = assessment_levels(store, m["id"])
    entries = store.entries(m["id"])
    danger = [{"at": e["created_at"], "what": e["value"] or "", "source": e["source"], "subject": e["subject"],
               "rule_ids": levels.get(e.get("interaction_id") or "", ([], None))[0]}
              for e in entries if e["kind"] in {"symptom", "vital"} and levels.get(e.get("interaction_id") or "", ([], "green"))[1] in {"amber", "red"}]  # fmt: skip
    return {
        "mother": {"name": m["name"], "delivery_date": m["delivery_date"], "delivery_type": m["delivery_type"],
                   "complications": m["complications"] or [], "day_since_delivery": day_since(m["delivery_date"]),
                   "status": m["status"], "language": m["language"]},
        "baby": {"birth_weight_grams": m["birth_weight_grams"], "gestation_weeks": m["gestation_weeks"], "status": m["baby_status"]},
        "alert": {"level": t["level"], "reason": t["reason_text"], "rule_ids": t["rule_ids"] or [], "state": t["state"]} if t else None,
        "danger_signs": danger,
        "medicines": [{"at": e["created_at"], "what": e["value"]} for e in entries if e["kind"] == "medicine"],
        "vitals": vitals(m["id"]),
        "record_verified": store.verify_chain(m["id"])["valid"],
        "entries": len(entries),
        "generated_at": iso(),
    }  # fmt: skip


# ----------------------------------------------------------------------------- live check-in + demo

class CheckinIn(BaseModel):
    transcript: str = Field(min_length=1, max_length=5000)
    speaker: str = "mother"
    language: str | None = None


@router.post("/mothers/{mother_id}/checkin")
def checkin(mother_id: str, body: CheckinIn) -> dict[str, Any]:
    store = get_store()
    m = get_mother_or_404(store, mother_id)
    source = {"family": "family_reported", "asha": "asha_measured", "doctor": "doctor_verified"}.get(body.speaker, "mother_reported")
    return run_checkin(store, m, body.transcript, source=source, source_phone=f"dashboard:{body.speaker}", language=body.language)


class InjectIn(BaseModel):
    mother_id: str
    caller_phone: str = ""
    transcript: str = Field(min_length=1, max_length=5000)


@router.post("/demo/inject")
def inject(body: InjectIn) -> dict[str, Any]:
    """Demo: run a typed transcript through the same pipeline a phone call uses."""
    store = get_store()
    m = get_mother_or_404(store, body.mother_id)
    phone = normalise_phone(body.caller_phone) if body.caller_phone else m["phone"]
    family = {normalise_phone(f["phone"]) for f in m.get("family") or []}
    source = "family_reported" if phone in family else "asha_measured" if store.asha_by_phone(phone) else "mother_reported"
    r = run_checkin(store, m, body.transcript, source=source, source_phone=phone)
    return {"ok": True, "level": r["level"]}


class AdvanceIn(BaseModel):
    mother_id: str
    days: int = 1


@router.post("/demo/advance-day")
def advance_day(body: AdvanceIn) -> dict[str, Any]:
    """Demo: move her delivery date back so the next day of care comes up; overdue alerts escalate."""
    store = get_store()
    m = get_mother_or_404(store, body.mother_id)
    moved = (date.fromisoformat(m["delivery_date"]) - timedelta(days=body.days)).isoformat()
    store.update("mothers", m["id"], delivery_date=moved)
    tickets.escalate_due(store, now() + timedelta(days=body.days))
    return mother_out(store, store.mother(m["id"]))  # type: ignore[arg-type]


@router.post("/demo/fast-forward")
def fast_forward(minutes: int = 61) -> dict[str, Any]:
    return {"escalated": tickets.escalate_due(get_store(), now() + timedelta(minutes=minutes))}


@router.post("/demo/reset")
def reset() -> dict[str, bool]:
    store = get_store()
    store.wipe()
    seed(store)
    SHARES.clear()
    SESSIONS.clear()
    return {"ok": True}

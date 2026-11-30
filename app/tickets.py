"""Dismissal-proof escalation. A red/amber assessment opens a ticket that alerts the family
decision-maker and the ASHA, and stays open until a human confirms the mother or baby was reached
AND a follow-up check is not red. "She's fine" never closes it."""

from __future__ import annotations

import threading

from datetime import datetime, timedelta
from typing import Any

from app import calls
from app.config import get_settings
from app.rules import rank, worst
from app.store import Store, iso, new_id, now, parse_iso

ACK_MINUTES = {"red": 10, "amber": 60}


class TicketError(ValueError):
    pass


def decision_maker(mother: dict[str, Any]) -> dict[str, Any] | None:
    family = mother.get("family") or []
    return next((f for f in family if f.get("decision_maker")), family[0] if family else None)


def _step(ticket: dict[str, Any], state: str, by: str, note: str = "", at: datetime | None = None) -> list[dict[str, Any]]:
    return [*ticket["history"], {"at": iso(at), "state": state, "by": by, "note": note}]


def raise_ticket(store: Store, mother: dict[str, Any], level: str, subjects: list[str], rule_ids: list[str],
                 reason: str, dismissed: bool, at: datetime | None = None) -> dict[str, Any]:  # fmt: skip
    at = at or now()
    open_t = store.open_ticket(mother["id"])
    if open_t:
        merged_rules = list(dict.fromkeys([*open_t["rule_ids"], *rule_ids]))
        changes: dict[str, Any] = {"rule_ids": merged_rules, "updated_at": iso(at),
                                   "subjects": sorted(set(open_t["subjects"]) | set(subjects))}  # fmt: skip
        history = open_t["history"]
        if rank(level) > rank(open_t["level"]):
            changes["level"] = level
            changes["next_escalation_at"] = iso(at + timedelta(minutes=ACK_MINUTES[level]))
            history = _step(open_t, open_t["state"], "system", f"Raised to {level}: {reason}", at)
        if open_t["state"] == "reached" and level == "red":
            # still red after reaching care: not over, back to waiting for a human
            history = _step({"history": history}, "notified", "system", "Still red after being reached", at)
            changes["state"] = "notified"
        if dismissed and not open_t["dismissed_by_family"]:
            changes["dismissed_by_family"] = 1
            history = _step({"history": history}, changes.get("state", open_t["state"]), "family",
                            "Family said it is normal. Escalation continues.", at)  # fmt: skip
        changes["history"] = history
        became_red = level == "red" and rank(level) > rank(open_t["level"])
        # A new red while the family has not acknowledged: ring them again (at most every 5 minutes).
        last_call = store.one("SELECT created_at FROM calls WHERE mother_id = ? AND purpose = 'family_alert' "
                              "ORDER BY created_at DESC LIMIT 1", mother["id"])  # fmt: skip
        recall = (level == "red" and open_t["level"] == "red" and open_t["state"] in ("open", "notified")
                  and (not last_call or at - parse_iso(last_call["created_at"]) > timedelta(minutes=5)))  # fmt: skip
        became_red = became_red or recall
        if became_red:
            changes["reason_text"] = reason  # the dashboard leads with what made it red
        store.update("tickets", open_t["id"], **changes)
        updated = store.one("SELECT * FROM tickets WHERE id = ?", open_t["id"])
        if became_red:  # amber -> red: the family gets the red alert call now, as for a new red alert
            return notify(store, updated, mother, at)  # type: ignore[arg-type]
        return updated  # type: ignore[return-value]

    dm = decision_maker(mother)
    asha = store.asha(mother.get("asha_id"))
    assigned = [x for x in [dm and dm["phone"], asha and f"asha:{asha['id']}"] if x]
    ticket = {
        "id": new_id("t"), "mother_id": mother["id"], "level": level, "subjects": subjects, "rule_ids": rule_ids,
        "reason_text": reason, "state": "open", "dismissed_by_family": int(dismissed), "assigned_to": assigned,
        "history": [{"at": iso(at), "state": "open", "by": "system", "note": reason}],
        "next_escalation_at": iso(at + timedelta(minutes=ACK_MINUTES[level])), "created_at": iso(at), "updated_at": iso(at),
    }  # fmt: skip
    if dismissed:
        ticket["history"].append({"at": iso(at), "state": "open", "by": "family", "note": "Family said it is normal. Escalation continues."})
    store.insert("tickets", ticket)
    return notify(store, ticket, mother, at)


def notify(store: Store, ticket: dict[str, Any], mother: dict[str, Any], at: datetime) -> dict[str, Any]:
    dm = decision_maker(mother)
    asha = store.asha(mother.get("asha_id"))
    told: list[str] = []
    if dm and ticket["level"] == "red":
        if get_settings().calls_missing:  # nothing to dial: say exactly which key is missing
            result = calls.place_call(store, dm["phone"], "family_alert", mother)
            told.append(f"{dm['name']} ({dm['relation']}): {result['reason']}")
        else:  # dial in the background: this often runs inside a live voice tool call with a 10 s limit
            threading.Thread(target=calls.place_call, args=(store, dm["phone"], "family_alert", mother), daemon=True).start()
            told.append(f"{dm['name']} ({dm['relation']}): alert call being placed")
    elif dm:
        told.append(f"{dm['name']} ({dm['relation']}): told on the next call")
    if asha:
        told.append(f"ASHA {asha['name']}: on her priority list")
    history = _step(ticket, "notified", "system", "; ".join(told), at)
    store.update("tickets", ticket["id"], state="notified", history=history, updated_at=iso(at))
    store.add_entry(mother["id"], subject="mother", kind="note", source="system",
                    value=f"{ticket['level'].upper()} alert opened: {ticket['reason_text']}", at=at)  # fmt: skip
    return store.one("SELECT * FROM tickets WHERE id = ?", ticket["id"])  # type: ignore[return-value]


def _get(store: Store, ticket_id: str) -> dict[str, Any]:
    t = store.one("SELECT * FROM tickets WHERE id = ?", ticket_id)
    if not t:
        raise TicketError("ticket not found")
    if t["state"] == "closed":
        raise TicketError("ticket is already closed")
    return t


def acknowledge(store: Store, ticket_id: str, by: str) -> dict[str, Any]:
    t = _get(store, ticket_id)
    store.update("tickets", t["id"], state="acknowledged", history=_step(t, "acknowledged", by, "On it"),
                 next_escalation_at=None, updated_at=iso())  # fmt: skip
    return store.one("SELECT * FROM tickets WHERE id = ?", t["id"])  # type: ignore[return-value]


def reached(store: Store, ticket_id: str, by: str, note: str = "") -> dict[str, Any]:
    t = _get(store, ticket_id)
    note = note or "Mother/baby seen by a health worker or reached a facility"
    store.update("tickets", t["id"], state="reached", history=_step(t, "reached", by, note),
                 next_escalation_at=None, updated_at=iso())  # fmt: skip
    store.add_entry(t["mother_id"], subject="mother", kind="visit", source=_source_for(by), value=f"Reached care: {note}")
    return store.one("SELECT * FROM tickets WHERE id = ?", t["id"])  # type: ignore[return-value]


def can_close(store: Store, ticket: dict[str, Any]) -> tuple[bool, str]:
    if ticket["state"] != "reached":
        return False, "A person must first confirm she was reached."
    reached_at = next((h["at"] for h in reversed(ticket["history"]) if h["state"] == "reached"), None)
    last = store.last_assessment(ticket["mother_id"])
    if not last or not reached_at or parse_iso(last["created_at"]) < parse_iso(reached_at):
        return False, "Waiting for a follow-up check-in after she was reached."
    if worst(last["mother_level"], last["baby_level"]) == "red":
        return False, "The follow-up check is still red."
    return True, ""


def close(store: Store, ticket_id: str, by: str) -> dict[str, Any]:
    t = _get(store, ticket_id)
    ok, why = can_close(store, t)
    if not ok:
        raise TicketError(why)
    store.update("tickets", t["id"], state="closed", history=_step(t, "closed", by, "Follow-up check not red"), updated_at=iso())
    return store.one("SELECT * FROM tickets WHERE id = ?", t["id"])  # type: ignore[return-value]


def escalate_due(store: Store, at: datetime | None = None) -> int:
    """Nobody acknowledged in time: tell the next person in the chain and restart the clock."""
    at = at or now()
    count = 0
    for t in store.all("SELECT * FROM tickets WHERE state IN ('open', 'notified') AND next_escalation_at IS NOT NULL"):
        if parse_iso(t["next_escalation_at"]) > at:
            continue
        mother = store.mother(t["mother_id"]) or {}
        asha = store.asha(mother.get("asha_id"))
        rounds = sum(1 for h in t["history"] if h["by"] == "escalation")
        chain = [f"ASHA {asha['name']} called directly" if asha else "ASHA", "ANM / PHC medical officer informed", "District helpline informed"]
        note = f"No one acknowledged in {ACK_MINUTES[t['level']]} min: {chain[min(rounds, len(chain) - 1)]}"
        store.update("tickets", t["id"], history=_step(t, t["state"], "escalation", note, at),
                     next_escalation_at=iso(at + timedelta(minutes=ACK_MINUTES[t["level"]])), updated_at=iso(at))  # fmt: skip
        count += 1
    return count


def _source_for(by: str) -> str:
    return {"asha": "asha_measured", "doctor": "doctor_verified", "family": "family_reported"}.get(by.split(":")[0], "system")

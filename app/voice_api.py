"""Endpoints the Sarvam voice agent calls: lifecycle hooks and mid-call tools.

Every request carries `Authorization: Bearer <TOOL_SHARED_SECRET>`. Replies are short strings the
agent can speak or store in its variables. Tools answer quickly (Sarvam waits ~10 s at most).
"""

from __future__ import annotations

import hmac
from datetime import date, timedelta
import json
import logging
import re
import threading
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, field_validator

from app import scripts
from app.calls import pending_purpose
from app.translate import localise
from app.extract import caller_words
from app.config import get_settings
from app.extract import lexicon_extract
from app.pipeline import describe, run_checkin, summary_text
from app.seed import nearest_facility
from app.store import Store, day_since, get_store, iso, new_id, normalise_phone, now

log = logging.getLogger("jodi.voice")
_LIVE_SEEN: dict[str, str] = {}  # interaction id -> last answer already shown on the timeline
router = APIRouter(tags=["voice"])


def require_secret(authorization: str | None = Header(default=None)) -> None:
    secret = get_settings().tool_shared_secret
    if not secret:
        raise HTTPException(401, "voice tools are off: TOOL_SHARED_SECRET is not set")
    if not authorization or not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(401, "unauthorized")


class Lenient(BaseModel):
    """Sarvam sends some fields as lists or numbers; accept them as text."""

    model_config = ConfigDict(extra="ignore")

    @field_validator("transcript", mode="before", check_fields=False)
    @classmethod
    def _text(cls, v: Any) -> str:
        return json.dumps(v, ensure_ascii=False) if isinstance(v, list | dict) else str(v or "")

    @field_validator("language", mode="before", check_fields=False)
    @classmethod
    def _lang(cls, v: Any) -> str | None:
        """Keep en/hi/kn (also from 'kn-IN' or 'Kannada'); an unfilled '@language' becomes None."""
        code = str(v or "").strip().lower()[:2]
        return {"ka": "kn"}.get(code, code) if code in {"en", "hi", "kn", "ka"} else None


class OnStartIn(Lenient):
    phone: str = ""
    interaction_id: str = ""
    direction: str | None = None


class TranscriptIn(Lenient):
    phone: str = ""
    caller_phone: str = ""
    interaction_id: str = ""
    transcript: str = ""
    language: str | None = None
    about_mother_phone: str | None = None


class OnEndIn(TranscriptIn):
    duration_seconds: Any = None
    answered: bool = True


class ConfirmIn(BaseModel):
    pending_id: str
    confirmed: bool = True


class FacilityIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    mother_phone: str = ""
    need: str = "routine_checkup"


# ----------------------------------------------------------------------------- who is calling

def identify(store: Store, phone: str) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    """(role, mother, asha) for a phone number."""
    if m := store.mother_by_phone(phone):
        return "mother", m, store.asha(m.get("asha_id"))
    if m := store.mother_by_family_phone(phone):
        return "family", m, store.asha(m.get("asha_id"))
    if a := store.asha_by_phone(phone):
        return "asha", None, a
    return "unknown", None, None


def asha_list(store: Store, asha: dict[str, Any]) -> list[dict[str, Any]]:
    order = {"red": 0, "amber": 1, "green": 2}
    mine = [m for m in store.mothers() if m.get("asha_id") == asha["id"]]
    return sorted(mine, key=lambda m: (order[worst_of(m)], -day_since(m["delivery_date"])))


def worst_of(m: dict[str, Any]) -> str:
    return max((m.get("status") or "green", m.get("baby_status") or "green"), key=["green", "amber", "red"].index)


def focus_topics(day: int) -> str:
    topics = ["bleeding", "headache or vision", "fever", "stitches"]
    baby = ["feeding", "breathing", "warmth"]
    if 2 <= day <= 7:
        baby.append("yellow skin (jaundice window)")
    if day >= 5:
        baby.append("wet nappies")
    return f"Mother: {', '.join(topics)}. Baby: {', '.join(baby)}."


def spoken_phone(phone: str) -> str:
    return " ".join(phone[-10:])


_FORM = re.compile(r"^(tab|tablet|cap|capsule|inj|injection|syp|syrup)\.?\s+", re.I)

# Read-backs are built in her language from fixed phrases, never machine-translated: translation was seen
# changing a dose (100 mg -> 200) and splitting "2.6 kg". Names, numbers and doses are kept exactly as recorded.
WORDS: dict[str, dict[str, str]] = {
    "en": {"delivered": "delivery on {d}", "c_section": "C-section", "normal": "normal delivery", "assisted": "assisted delivery",
           "problems": "problems in pregnancy: {x}", "weight": "baby {w} kilograms at birth", "weeks": "born at {n} weeks",
           "medicines": "medicines: {x}", "family": "family contact {name}, {rel}, number {num}", "mg": "milligram",
           "1x": "once a day", "2x": "two times a day", "3x": "three times a day", "and": "and",
           "readback": "I heard: {x}. Do you agree that Jodi keeps your and your baby's health record and shares it only "
                       "with your family and ASHA, and shall I save this?"},
    "kn": {"delivered": "ಹೆರಿಗೆ ದಿನಾಂಕ {d}", "c_section": "ಸಿಸೇರಿಯನ್ ಹೆರಿಗೆ", "normal": "ಸಹಜ ಹೆರಿಗೆ", "assisted": "ಸಹಾಯದ ಹೆರಿಗೆ",
           "problems": "ಗರ್ಭಾವಸ್ಥೆಯ ತೊಂದರೆ: {x}", "weight": "ಮಗುವಿನ ಹುಟ್ಟು ತೂಕ {w} ಕಿಲೋ", "weeks": "{n} ವಾರಕ್ಕೆ ಹುಟ್ಟಿದೆ",
           "medicines": "ಔಷಧಿಗಳು: {x}", "family": "ಕುಟುಂಬದ ಸಂಪರ್ಕ {name}, {rel}, ನಂಬರ್ {num}", "mg": "ಮಿಲಿಗ್ರಾಂ",
           "1x": "ದಿನಕ್ಕೆ ಒಂದು ಬಾರಿ", "2x": "ದಿನಕ್ಕೆ ಎರಡು ಬಾರಿ", "3x": "ದಿನಕ್ಕೆ ಮೂರು ಬಾರಿ", "and": "ಮತ್ತು",
           "readback": "ನಿಮ್ಮ ದಾಖಲೆಯಲ್ಲಿ ಇರುವುದು: {x}. ಜೋಡಿ ನಿಮ್ಮ ಮತ್ತು ನಿಮ್ಮ ಮಗುವಿನ ಆರೋಗ್ಯ ದಾಖಲೆಯನ್ನು ಇಟ್ಟುಕೊಂಡು, ನಿಮ್ಮ ಕುಟುಂಬ "
                       "ಮತ್ತು ಆಶಾ ಅವರ ಜೊತೆ ಮಾತ್ರ ಹಂಚಿಕೊಳ್ಳಲು ನೀವು ಒಪ್ಪುತ್ತೀರಾ? ನಾನು ಇದನ್ನು ಉಳಿಸಲಾ?"},
    "hi": {"delivered": "डिलीवरी {d} को", "c_section": "सिज़ेरियन डिलीवरी", "normal": "नॉर्मल डिलीवरी", "assisted": "असिस्टेड डिलीवरी",
           "problems": "प्रेग्नेंसी में समस्या: {x}", "weight": "जन्म के समय बच्चे का वज़न {w} किलो", "weeks": "{n} हफ़्ते में जन्म",
           "medicines": "दवाइयाँ: {x}", "family": "परिवार का संपर्क {name}, {rel}, नंबर {num}", "mg": "मिलीग्राम",
           "1x": "दिन में एक बार", "2x": "दिन में दो बार", "3x": "दिन में तीन बार", "and": "और",
           "readback": "आपके रिकॉर्ड में है: {x}। क्या आप मानती हैं कि जोडी आपका और आपके बच्चे का हेल्थ रिकॉर्ड रखे और उसे सिर्फ़ "
                       "आपके परिवार और आशा के साथ साझा करे? क्या मैं इसे सेव कर दूँ?"},
}  # fmt: skip
RELATION = {"kn": {"husband": "ಗಂಡ", "mother": "ಅಮ್ಮ", "mother-in-law": "ಅತ್ತೆ", "father": "ಅಪ್ಪ", "brother": "ಅಣ್ಣ"},
            "hi": {"husband": "पति", "mother": "माँ", "mother-in-law": "सास", "father": "पिता", "brother": "भाई"}}  # fmt: skip
COMPLICATION = {"kn": {"high_bp_in_pregnancy": "ಗರ್ಭಾವಸ್ಥೆಯಲ್ಲಿ ಹೆಚ್ಚಿನ ಬಿಪಿ", "gestational_hypertension": "ಗರ್ಭಾವಸ್ಥೆಯಲ್ಲಿ ಹೆಚ್ಚಿನ ಬಿಪಿ",
                       "gestational hypertension": "ಗರ್ಭಾವಸ್ಥೆಯಲ್ಲಿ ಹೆಚ್ಚಿನ ಬಿಪಿ", "preterm": "ಅವಧಿಗೆ ಮುಂಚೆ ಹೆರಿಗೆ",
                       "gestational_diabetes": "ಗರ್ಭಾವಸ್ಥೆಯ ಸಕ್ಕರೆ ಕಾಯಿಲೆ", "anaemia": "ರಕ್ತಹೀನತೆ"},
                "hi": {"high_bp_in_pregnancy": "प्रेग्नेंसी में हाई बीपी", "gestational_hypertension": "प्रेग्नेंसी में हाई बीपी",
                       "gestational hypertension": "प्रेग्नेंसी में हाई बीपी", "preterm": "समय से पहले डिलीवरी",
                       "gestational_diabetes": "प्रेग्नेंसी में शुगर", "anaemia": "खून की कमी"}}  # fmt: skip


def _w(lang: str) -> dict[str, str]:
    return WORDS.get(lang, WORDS["en"])


def speakable_medicine(text: str, lang: str = "en") -> str:
    """'Tab. Iron & Folic Acid (IFA) 100 mg twice daily' -> 'Iron and Folic Acid 100 milligram two times a day'.
    The drug name and the dose number are kept exactly; only the words around them are said in her language."""
    w = _w(lang)
    t = _FORM.sub("", (text or "").strip())
    t = re.sub(r"\([^)]*\)", "", t).replace("&", f" {w['and']} ").replace("/", " ")
    t = re.sub(r"(\d)\s*mg\b", rf"\1 {w['mg']}", t, flags=re.I)
    t = re.sub(r"\bonce (daily|a day)\b|\bOD\b", w["1x"], t, flags=re.I)
    t = re.sub(r"\btwice (daily|a day)\b|\bBD\b", w["2x"], t, flags=re.I)
    t = re.sub(r"\b(thrice|three times) (daily|a day)\b|\bTDS\b", w["3x"], t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" ,;")


def registered_details(store: Store, m: dict[str, Any], lang: str = "en") -> str:
    """Her record in plain spoken words, in her language (English for the agent's own context)."""
    w, parts = _w(lang), []
    if d := m.get("delivery_date"):
        dd = date.fromisoformat(d)
        parts.append(w["delivered"].format(d=f"{dd.day} {dd.strftime('%B')}"))
    dtype = m.get("delivery_type") or "normal"
    parts.append(w.get(dtype, w["normal"]))
    if c := m.get("complications"):
        names = COMPLICATION.get(lang, {})
        parts.append(w["problems"].format(x=", ".join(dict.fromkeys(names.get(x.lower(), x.replace("_", " ")) for x in c))))
    if g := m.get("birth_weight_grams"):
        parts.append(w["weight"].format(w=f"{g / 1000:g}"))
    if n := m.get("gestation_weeks"):
        parts.append(w["weeks"].format(n=n))
    meds = [e["value"] for e in store.entries(m["id"]) if e["kind"] == "medicine"]
    if meds:
        parts.append(w["medicines"].format(x="; ".join(dict.fromkeys(speakable_medicine(x, lang) for x in meds))))
    fam = next((f for f in m.get("family") or [] if f.get("decision_maker")), None) or next(iter(m.get("family") or []), None)
    if fam:
        rel = RELATION.get(lang, {}).get((fam.get("relation") or "").lower(), fam.get("relation") or "")
        parts.append(w["family"].format(name=fam["name"], rel=rel, num=spoken_phone(fam["phone"])))
    return "; ".join(parts)


def recent_symptoms(store: Store, m: dict[str, Any], days: int = 3) -> str:
    """Danger signs she reported in the last few days, so Jodi asks: better, same or worse?"""
    since = iso(now() - timedelta(days=days))
    seen = [e["value"] for e in store.entries(m["id"])
            if e["kind"] in ("symptom", "vital") and e["created_at"] >= since and not (e["value"] or "").startswith("No ")]  # fmt: skip
    return "; ".join(dict.fromkeys(v.lower() for v in seen[-5:]))


def last_summary_for(store: Store, m: dict[str, Any], purpose: str) -> str:
    """Exactly the phrases the agent's playbooks look for: "Already registered…" and "Recently reported symptoms:"."""
    if purpose == "onboarding" and not m.get("consent_at"):
        return (f"Already registered from her discharge slip and her ASHA: {registered_details(store, m)}. Do NOT ask for these details "
                "again; read them back once with onboarding_save for her confirmation and consent.")  # fmt: skip
    parts = []
    if symptoms := recent_symptoms(store, m):
        parts.append(f"Recently reported symptoms: {symptoms}.")
    last = store.one("SELECT value FROM entries WHERE mother_id = ? AND kind = 'call' ORDER BY seq DESC LIMIT 1", m["id"])
    if last:
        parts.append(f"Last call: {last['value']}")
    return " ".join(parts)


@router.post("/hooks/on-start", dependencies=[Depends(require_secret)])
def on_start(body: OnStartIn) -> dict[str, str]:
    store = get_store()
    phone = normalise_phone(body.phone)
    role, m, asha = identify(store, phone)
    out = {"caller_role": role, "call_purpose": "inbound", "language": "en", "mother_name": "", "day_since_delivery": "",
           "delivery_type": "", "baby_age_days": "", "focus_topics": "", "last_summary": "", "open_ticket": "none",
           "asha_patient_list": "", "next_call_day": ""}  # fmt: skip
    if m:
        day = day_since(m["delivery_date"])
        placed = pending_purpose(store, phone)
        purpose = placed["purpose"] if placed and body.direction != "inbound" else "inbound"
        if role == "mother" and not m.get("consent_at"):
            purpose = "onboarding"
        if placed and body.interaction_id:
            store.update("calls", placed["id"], interaction_id=body.interaction_id)
        t = store.open_ticket(m["id"])
        out.update(call_purpose=purpose if role == "mother" or purpose == "family_alert" else "inbound",
                   language=m["language"], mother_name=m["name"], day_since_delivery=str(day),
                   delivery_type=str(m["delivery_type"] or ""), baby_age_days=str(day), focus_topics=focus_topics(day),
                   last_summary=last_summary_for(store, m, purpose),
                   open_ticket=f"{t['level']}: {t['reason_text']}" if t else "none")  # fmt: skip
        from app.api import plan_days  # late import: api imports this module's neighbours

        out["next_call_day"] = str(next((d for d in plan_days(m) if d > day), 42))
    elif asha:
        mine = asha_list(store, asha)
        out.update(call_purpose="asha", mother_name="", asha_patient_list=" ".join(
            f"{i}. {x['name']}, day {day_since(x['delivery_date'])}, {worst_of(x)}." for i, x in enumerate(mine[:5], 1)))
    store.insert("calls", {"id": new_id("c"), "mother_id": (m or {}).get("id", ""), "phone": phone, "direction": body.direction or "inbound",
                           "purpose": out["call_purpose"], "interaction_id": body.interaction_id, "status": "started",
                           "transcript": "", "note": role, "created_at": iso()})  # fmt: skip
    return out


@router.post("/tools/assess-risk", dependencies=[Depends(require_secret)])
def assess_risk(body: TranscriptIn) -> dict[str, Any]:
    store = get_store()
    phone = normalise_phone(body.phone or body.caller_phone)
    role, m, _ = identify(store, phone)
    if not m:
        return {"level": "green", "rule_ids": [], "say_verbatim": None, "transfer_to": None, "ticket_id": None,
                "clarify_question": localise("Which mother are you calling about? Please tell me her phone number.", body.language)}  # fmt: skip
    source = "family_reported" if role == "family" else "mother_reported"
    log.info("assess-risk %s: %s", body.interaction_id, body.transcript[:400].replace(chr(10), " | "))
    r = run_checkin(store, m, body.transcript, source=source, source_phone=phone,
                    interaction_id=body.interaction_id, language=body.language)  # fmt: skip
    log.info("assess-risk %s: %s via %s -> %s", body.interaction_id, [f["code"] for f in r["facts"]], r["engine"], r["level"])
    said = [ln.strip() for ln in caller_words(body.transcript).splitlines() if ln.strip()]
    latest = said[-1][:160] if said else ""
    if latest and not r["saved_entry_ids"] and _LIVE_SEEN.get(body.interaction_id) != latest:
        # nothing clinical in this answer: still show it on her timeline so the call is visible live
        _LIVE_SEEN[body.interaction_id] = latest
        store.add_entry(m["id"], subject="mother", kind="call", source=source, source_phone=phone,
                        interaction_id=body.interaction_id, quote=latest,
                        value=f"On the call: no danger sign heard ({r['level']})")  # fmt: skip
    if body.interaction_id:  # the dashboard's call view shows what has been said so far
        store.db.execute("UPDATE calls SET transcript = ? WHERE interaction_id = ? AND status != 'done'",
                         (body.transcript[:20000], body.interaction_id))
        store.db.commit()
    if r["engine"] == "lexicon" and get_settings().llm_ready:
        # The LLM was too slow for a live answer: let it finish in the background. Anything extra it hears is
        # saved to the same call, and can still raise the alert and ring the family.
        threading.Thread(target=_late_llm_check, daemon=True, args=(m["id"], body.transcript),
                         kwargs={"source": source, "source_phone": phone, "interaction_id": body.interaction_id,
                                 "language": body.language}).start()  # fmt: skip
    say, level = r["say_verbatim"], r["level"]
    open_t = store.open_ticket(m["id"])
    if role == "family" and open_t and open_t["level"] == "red" and level != "red":
        # Jodi is on the phone with the family about her open red alert: Jodi herself reads the fixed
        # family-alert script (her name, where to take her, 108, say yes) in the family's language.
        lang = body.language or m.get("language") or "en"
        facility = nearest_facility(m.get("lat"), m.get("lng"), "emergency")["name"]
        say, level = scripts.say("FAMILY-ALERT", lang, name=m["name"], facility=facility), "red"
    if r["dismissal_reply"]:
        say = f"{say} {r['dismissal_reply']}" if say else r["dismissal_reply"]
    # No call transfer: the family is rung on a separate call where Jodi speaks to them herself
    # (tickets.notify -> family_alert call), and the mother stays on the line with Jodi.
    return {"level": level, "rule_ids": [x["rule_id"] for x in r["rules"]], "say_verbatim": say,
            "transfer_to": None, "clarify_question": None,
            "ticket_id": (r["ticket"] or open_t or {}).get("id")}  # fmt: skip


def _late_llm_check(mother_id: str, transcript: str, **kw: Any) -> None:
    try:
        store = get_store()
        m = store.mother(mother_id)
        if m:
            late = run_checkin(store, m, transcript, llm_budget=25.0, **kw)
            log.info("late check %s: %s via %s -> %s", kw.get("interaction_id"), [f["code"] for f in late["facts"]], late["engine"], late["level"])
    except Exception:
        log.exception("late LLM check failed")


def _read_summary(body: TranscriptIn) -> dict[str, Any]:
    store = get_store()
    caller = normalise_phone(body.caller_phone or body.phone)
    role, m, asha = identify(store, caller)
    if role == "asha" and body.about_mother_phone:
        target = store.mother_by_phone(body.about_mother_phone)
        if target and target.get("asha_id") == asha["id"]:  # type: ignore[index]
            m = target
    if not m:
        return {"allowed": False, "summary_text": scripts.say("NOT-ALLOWED", "en")}
    return {"allowed": True, "summary_text": summary_text(store, m)}


def _mother_for_update(store: Store, caller: str, body: TranscriptIn) -> tuple[str, dict[str, Any] | None]:
    role, m, asha = identify(store, caller)
    if body.about_mother_phone:
        m = store.mother_by_phone(body.about_mother_phone) or m
    if not m and asha:  # ASHA names the mother: "Lakshmi's BP is 150 over 100"
        for x in asha_list(store, asha):
            if re.search(rf"\b{re.escape(x['name'])}\b", body.transcript, re.IGNORECASE):
                m = x
                break
    return role, m


def _record_update(body: TranscriptIn) -> dict[str, Any]:
    store = get_store()
    caller = normalise_phone(body.caller_phone or body.phone)
    role, m = _mother_for_update(store, caller, body)
    if not m:
        return {"pending_id": None, "readback_text": "Which mother is this about? Please say her name or phone number."}
    facts = lexicon_extract(body.transcript).facts
    heard = ", ".join(describe(f.code, f.present, f.number) for f in facts) or "a note"
    source = {"asha": "asha_measured", "family": "family_reported", "mother": "mother_reported"}.get(role, "doctor_verified")
    pid = new_id("p")
    store.insert("pending", {"id": pid, "mother_id": m["id"], "created_at": iso(), "payload": {
        "kind": "update", "transcript": body.transcript, "source": source, "caller": caller, "interaction_id": body.interaction_id}})
    return {"pending_id": pid, "readback_text": f"I heard for {m['name']}: {heard}. Shall I save this?"}


_WEIGHT = re.compile(r"(\d(?:\.\d+)?)\s*(kg|kilo)", re.IGNORECASE)
_NAME = re.compile(r"(?:my name is|i am|naanu|mera naam|मेरा नाम)\s+([A-Za-zऀ-ॿಀ-೿]+)", re.IGNORECASE)


def _onboarding_save(body: TranscriptIn) -> dict[str, Any]:
    store = get_store()
    phone = normalise_phone(body.phone or body.caller_phone)
    m = store.mother_by_phone(phone)
    if m:  # already registered by her ASHA: read the record back, one yes = consent
        pid = new_id("p")
        store.insert("pending", {"id": pid, "mother_id": m["id"], "created_at": iso(), "payload": {"kind": "consent"}})
        lang = m.get("language") or "en"  # built in her language: not machine-translated (see WORDS)
        return {"pending_id": pid, "native": True,
                "readback_text": _w(lang)["readback"].format(x=registered_details(store, m, lang))}
    text = body.transcript
    dtype = "c_section" if re.search(r"c-?section|caesarean|cesarean|operation|ಆಪರೇಷನ್|ऑपरेशन", text, re.I) else "normal"
    weight = _WEIGHT.search(text)
    name = _NAME.search(text)
    fields = {"name": name.group(1).title() if name else "New mother", "phone": phone, "delivery_type": dtype,
              "birth_weight_grams": int(float(weight.group(1)) * 1000) if weight else None}  # fmt: skip
    pid = new_id("p")
    store.insert("pending", {"id": pid, "mother_id": "", "created_at": iso(), "payload": {"kind": "onboarding", "fields": fields}})
    w = f", baby {fields['birth_weight_grams'] / 1000:.1f} kilograms" if fields["birth_weight_grams"] else ""
    return {"pending_id": pid, "readback_text": f"I heard: {fields['name']}, {dtype.replace('_', '-')} delivery{w}. Shall I save this?"}


def _confirm_update(body: ConfirmIn) -> dict[str, Any]:
    store = get_store()
    p = store.one("SELECT * FROM pending WHERE id = ?", body.pending_id)
    if not p:
        return {"saved": False, "entry_ids": [], "say": "I could not find that update. Please tell me again."}
    store.db.execute("DELETE FROM pending WHERE id = ?", (p["id"],))
    if not body.confirmed:
        return {"saved": False, "entry_ids": [], "say": "Okay, I have not saved it. Please tell me the correct details."}
    payload = p["payload"]
    if payload["kind"] == "consent":
        store.update("mothers", p["mother_id"], consent_at=iso())
        e = store.add_entry(p["mother_id"], subject="mother", kind="note", source="mother_reported", value="Spoken consent given on the call")
        return {"saved": True, "entry_ids": [e["id"]], "say": "Thank you. Saved."}
    if payload["kind"] == "onboarding":
        from app.api import register_mother

        m = register_mother(store, {**payload["fields"], "consent": True})
        return {"saved": True, "entry_ids": [], "say": f"Thank you {m['name']}. Your record is ready."}
    m = store.mother(p["mother_id"])
    r = run_checkin(store, m, payload["transcript"], source=payload["source"], source_phone=payload["caller"],
                    interaction_id=payload.get("interaction_id") or "")  # type: ignore[arg-type]  # fmt: skip
    # the safety script is already in her language and must stay word for word: kept apart from translation
    return {"saved": True, "entry_ids": r["saved_entry_ids"], "say": "Saved. Thank you.", "script": r["say_verbatim"] or ""}


def _find_facility(body: FacilityIn) -> dict[str, Any]:
    m = get_store().mother_by_phone(body.mother_phone) or {}
    f = nearest_facility(m.get("lat"), m.get("lng"), body.need)
    hours = "open 24 hours" if f["open_24x7"] else "open in the daytime"
    return {"facility_id": f["id"], "say_text": f"{f['name']}, {f['distance_km']:g} kilometres away, {hours}.", "distance_km": f["distance_km"]}


def finish_call(store: Store, phone: str, interaction_id: str, transcript: str, answered: bool) -> dict[str, Any]:
    """End of a call: idempotent per interaction id."""
    # Idempotent, but the agent's on-end hook (no transcript) often lands before Sarvam's webhook (with it):
    # only a finish that carried a transcript counts as done.
    done = store.one("SELECT * FROM calls WHERE interaction_id = ? AND status = 'done' AND transcript != ''", interaction_id) if interaction_id else None
    if done:
        return {"ok": True, "duplicate": True}
    if not transcript.strip() and answered:
        return {"ok": True, "waiting_for_transcript": True}
    role, m, _ = identify(store, phone)
    level = None
    if m and not answered:
        store.add_entry(m["id"], subject="mother", kind="call", source="system", value="Call not answered")
    elif m and transcript.strip() and role in ("mother", "family"):
        r = run_checkin(store, m, transcript, source="family_reported" if role == "family" else "mother_reported",
                        source_phone=phone, interaction_id=interaction_id)  # fmt: skip
        level = r["level"]
        store.add_entry(m["id"], subject="mother", kind="call", source="system", interaction_id=interaction_id,
                        value=f"Voice check-in ({role}) finished: {r['level']}")  # fmt: skip
    store.insert("calls", {"id": new_id("c"), "mother_id": (m or {}).get("id", ""), "phone": phone, "direction": "-",
                           "purpose": "end", "interaction_id": interaction_id, "status": "done",
                           "transcript": transcript[:20000], "note": role, "created_at": iso()})  # fmt: skip
    return {"ok": True, "level": level}


@router.post("/hooks/on-end", dependencies=[Depends(require_secret)])
def on_end(body: OnEndIn) -> dict[str, Any]:
    return finish_call(get_store(), normalise_phone(body.phone or body.caller_phone), body.interaction_id, body.transcript, body.answered)


@router.post("/hooks/sarvam-webhook")
async def sarvam_webhook(request: Request, token: str = Query(default="")) -> dict[str, Any]:
    """Sarvam's call-status webhook cannot send our bearer header; it echoes the token we put in metadata."""
    payload: dict[str, Any] = await request.json()
    meta = payload.get("metadata") or (payload.get("webhook_config") or {}).get("metadata") or {}
    secret = get_settings().tool_shared_secret
    supplied = token or str(meta.get("token") or "")
    if not secret or not hmac.compare_digest(supplied.encode(), secret.encode()):
        raise HTTPException(401, "unauthorized")
    store = get_store()
    phone = normalise_phone(payload.get("user_phone_number") or payload.get("phone") or "")
    if not phone and meta.get("mother_id"):
        phone = (store.mother(meta["mother_id"]) or {}).get("phone", "")
    turns = payload.get("interaction_transcript") or []
    transcript = json.dumps(turns, ensure_ascii=False) if turns else str(payload.get("transcript") or "")
    answered = str(payload.get("status", "completed")).lower() not in ("no_answer", "busy", "failed", "not_answered")
    return finish_call(store, phone, str(payload.get("interaction_id") or payload.get("attempt_id") or ""), transcript, answered)


# ----------------------------------------------------------------------------- spoken in her language

def _language_for(phone: str = "", mother_id: str = "", fallback: str | None = None) -> str | None:
    """The language Jodi speaks on this call: the caller's own record first, else the mother's."""
    store = get_store()
    if fallback:
        return fallback
    if mother_id and (m := store.mother(mother_id)):
        return m["language"]
    role, m, _ = identify(store, normalise_phone(phone)) if phone else ("unknown", None, None)
    return m["language"] if m else None


def _spoken(out: dict[str, Any], keys: tuple[str, ...], language: str | None) -> dict[str, Any]:
    if out.pop("native", False):  # already written in her language with exact numbers
        return out
    for k in keys:
        if isinstance(out.get(k), str):
            out[k] = localise(out[k], language)
    return out


@router.post("/tools/read-summary", dependencies=[Depends(require_secret)])
def read_summary(body: TranscriptIn) -> dict[str, Any]:
    out = _read_summary(body)
    return _spoken(out, ("summary_text",), _language_for(body.caller_phone or body.phone, fallback=body.language))


@router.post("/tools/record-update", dependencies=[Depends(require_secret)])
def record_update(body: TranscriptIn) -> dict[str, Any]:
    out = _record_update(body)
    return _spoken(out, ("readback_text",), _language_for(body.caller_phone or body.phone, fallback=body.language))


@router.post("/tools/onboarding-save", dependencies=[Depends(require_secret)])
def onboarding_save(body: TranscriptIn) -> dict[str, Any]:
    out = _onboarding_save(body)
    return _spoken(out, ("readback_text",), _language_for(body.phone or body.caller_phone, fallback=body.language))


@router.post("/tools/confirm-update", dependencies=[Depends(require_secret)])
def confirm_update(body: ConfirmIn) -> dict[str, Any]:
    row = get_store().one("SELECT mother_id FROM pending WHERE id = ?", body.pending_id) or {}
    out = _spoken(_confirm_update(body), ("say",), _language_for(mother_id=row.get("mother_id") or ""))
    if script := out.pop("script", ""):
        out["say"] = f"{out['say']} {script}"
    return out


@router.post("/tools/find-facility", dependencies=[Depends(require_secret)])
def find_facility(body: FacilityIn) -> dict[str, Any]:
    out = _find_facility(body)
    return _spoken(out, ("say_text",), _language_for(body.mother_phone))

"""Discharge-slip reading with Sarvam Document AI (extract with a JSON schema).

Flow: the dashboard uploads a photo -> we start a Document AI job -> the page polls until it is done ->
the ASHA checks the fields before the record is created. Without SARVAM_API_KEY the job ends at once with
empty fields and a "key not set" note, and the ASHA types the details in.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from app.config import get_settings
from app.store import iso, new_id, now, parse_iso

log = logging.getLogger("jodi.slip")

SLIP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "delivery_date": {"type": "string", "description": "Date of delivery, as YYYY-MM-DD"},
        "delivery_type": {"type": "string", "enum": ["normal", "c_section", "assisted"],
                          "description": "Mode of delivery: normal vaginal, caesarean section (c_section), or assisted (forceps/vacuum)"},
        "complications": {"type": "array", "items": {"type": "string", "description": "complication"},
                          "description": "Pregnancy or delivery complications in snake_case English, e.g. high_bp_in_pregnancy"},
        "baby_birth_weight_grams": {"type": "integer", "description": "Baby birth weight in grams"},
        "gestation_weeks": {"type": "integer", "description": "Gestational age at birth in completed weeks"},
        "medicines": {"type": "array", "description": "Discharge medicines for the mother",
                      "items": {"type": "object", "description": "one medicine",
                                "properties": {"name": {"type": "string", "description": "Medicine name"},
                                               "dose": {"type": "string", "description": "Dose, e.g. 100 mg"},
                                               "frequency": {"type": "string", "description": "e.g. twice daily"}}}},
    },
}  # fmt: skip
FIELDS = ["delivery_date", "delivery_type", "complications", "baby_birth_weight_grams", "gestation_weeks", "medicines"]
OK, FAILED = {"completed", "partially_completed"}, {"failed", "rejected"}

JOBS: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _client() -> Any:
    from sarvamai import SarvamAI

    return SarvamAI(api_subscription_key=get_settings().sarvam_api_key)


def _empty(note: str) -> dict[str, Any]:
    return {**{k: None for k in FIELDS}, "confidence": {}, "note": note}


def _clean(result: dict[str, Any]) -> dict[str, Any]:
    out = {k: result.get(k) for k in FIELDS}
    if out["delivery_type"] not in {"normal", "c_section", "assisted"}:
        out["delivery_type"] = None
    for k in ("baby_birth_weight_grams", "gestation_weeks"):
        try:
            out[k] = int(float(out[k])) if out[k] not in (None, "") else None
        except (TypeError, ValueError):
            out[k] = None
    out["complications"] = [str(c) for c in out["complications"] or [] if c]
    out["medicines"] = [{"name": str(m.get("name") or ""), "dose": str(m.get("dose") or ""), "frequency": str(m.get("frequency") or "")}
                        for m in out["medicines"] or [] if isinstance(m, dict) and m.get("name")]  # fmt: skip
    return out


def _confidence(annotations: Any) -> dict[str, float]:
    conf: dict[str, float] = {}
    for key, val in dict(annotations or {}).items():
        if isinstance(val, dict) and "confidence" in val:
            conf[key] = float(val["confidence"])
        elif isinstance(val, list):
            vals = [float(v["confidence"]) for v in val if isinstance(v, dict) and "confidence" in v]
            if vals:
                conf[key] = min(vals)
    return conf


def submit(filename: str, content: bytes, content_type: str, phone: str = "") -> dict[str, Any]:
    job = {"job_id": new_id("job"), "provider_id": None, "status": "pending", "fields": None, "created_at": iso(), "phone": phone}
    if not get_settings().sarvam_api_key:
        job.update(status="done", fields=_empty("SARVAM_API_KEY not set: type her details in"))
    else:
        try:
            started = _client().doc_ai.extract(file=[(filename, content, content_type)],
                                               schema=json.dumps(SLIP_SCHEMA), output_format="json")  # fmt: skip
            job["provider_id"] = str(started.job_id)
        except Exception as exc:  # the ASHA can still type the details in
            log.warning("document ai submit failed: %s", exc)
            job.update(status="done", fields=_empty(f"Could not read the slip: {type(exc).__name__}"))
    with _lock:
        JOBS[job["job_id"]] = job
    if job["status"] == "pending":  # watch Sarvam ourselves so the result is ready the moment it lands
        threading.Thread(target=_watch, args=(job["job_id"],), daemon=True).start()
    return public(job)


def _watch(job_id: str) -> None:
    while JOBS.get(job_id, {}).get("status") == "pending":
        _check(job_id)
        time.sleep(0.7)


def public(job: dict[str, Any]) -> dict[str, Any]:
    return {"job_id": job["job_id"], "fields": job["fields"], "status": job["status"]}


def poll(job_id: str) -> dict[str, Any]:
    """The page asks every second; the watcher thread does the Sarvam calls, so this only reads."""
    job = JOBS.get(job_id)
    if not job:
        return {"job_id": job_id, "fields": None, "status": "done"}
    return public(job)


def _check(job_id: str) -> None:
    job = JOBS[job_id]
    if job["status"] == "pending":
        try:
            client = _client()
            state = str(client.doc_ai.get_status(job["provider_id"]).status)
            if state in OK:
                res = client.doc_ai.get_results(job["provider_id"], format="json")
                fields = _clean(dict(getattr(res, "result", None) or {}))
                job.update(status="done", fields={**fields, "confidence": _confidence(getattr(res, "annotations", None))})
            elif state in FAILED:
                job.update(status="done", fields=_empty(f"Slip could not be read ({state})"))
        except Exception as exc:
            log.warning("document ai poll failed: %s", exc)
        if job["status"] == "pending" and (now() - parse_iso(job["created_at"])).total_seconds() > 120:
            job.update(status="done", fields=_empty("Reading the slip timed out"))


def latest_fields(phone: str) -> dict[str, Any]:
    """What the most recent finished slip read for this phone found (empty values dropped)."""
    done = [j for j in JOBS.values() if j.get("phone") == phone and j["status"] == "done" and j["fields"]]
    if not done:
        return {}
    fields = max(done, key=lambda j: j["created_at"])["fields"]
    return {k: v for k, v in fields.items() if k in FIELDS and v not in (None, [], "")}

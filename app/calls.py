"""Outbound phone calls through Sarvam Voice Agents (Instant Outbound).

Without the Sarvam keys nothing is dialled: the attempt is logged with a "key not set" reason so the
dashboard can show exactly what is missing, and the rest of the flow carries on.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import get_settings
from app.store import Store, iso, new_id

log = logging.getLogger("jodi.calls")
LANGUAGE_NAMES = {"kn": "Kannada", "hi": "Hindi", "en": "English"}


def _body(phone: str, variables: dict[str, str], mother_id: str) -> dict[str, Any]:
    s = get_settings()
    body: dict[str, Any] = {
        "app_config": {
            "app_id": s.sarvam_agent_id,
            "app_version": s.sarvam_agent_version,
            "connection_config": {"connection_id": s.sarvam_connection_id, "agent_phone_number": s.sarvam_from_number},
            "agent_variables": variables,
            "app_overrides": {"initial_language_name": LANGUAGE_NAMES.get(variables.get("language", ""), "English")},
        },
        "user_config": {"user_phone_number": phone},
    }
    if s.public_base_url:
        body["webhook_config"] = {
            "url": f"{s.public_base_url.rstrip('/')}/hooks/sarvam-webhook",
            "metadata": {"token": s.tool_shared_secret, "mother_id": mother_id, "call_purpose": variables["call_purpose"]},
        }
    return body


def place_call(store: Store, phone: str, purpose: str, mother: dict[str, Any] | None,
               extra: dict[str, str] | None = None) -> dict[str, Any]:  # fmt: skip
    s = get_settings()
    # Only variables the Sarvam agent declares: unknown agent_variables are rejected with HTTP 422.
    # Everything else about the mother is fetched by the agent's on-start hook.
    variables = {"call_direction": "outbound", "call_purpose": purpose,
                 "language": (mother or {}).get("language", "en"), **(extra or {})}  # fmt: skip
    mother_id = (mother or {}).get("id", "")
    record = {"id": new_id("c"), "mother_id": mother_id, "phone": phone, "direction": "outbound",
              "purpose": purpose, "interaction_id": "", "transcript": "", "created_at": iso()}  # fmt: skip

    if s.calls_missing:
        reason = "Sarvam voice key not set: " + ", ".join(s.calls_missing)
        store.insert("calls", {**record, "status": "not_placed", "note": reason})
        return {"placed": False, "call_id": record["id"], "reason": reason}

    url = s.sarvam_outbound_url.format(org_id=s.sarvam_org_id, workspace_id=s.sarvam_workspace_id, agent_id=s.sarvam_agent_id)
    headers = {"X-API-Key": s.sarvam_agents_api_key, "Content-Type": "application/json"}
    try:
        resp = httpx.post(url, json=_body(phone, variables, mother_id), headers=headers, timeout=10)
        resp.raise_for_status()
        attempt = str((resp.json() if resp.content else {}).get("attempt_id") or record["id"])
    except httpx.HTTPStatusError as exc:
        reason = f"Sarvam refused the call: HTTP {exc.response.status_code} {exc.response.text[:200]}"
        log.warning("outbound call refused: %s", reason)
        store.insert("calls", {**record, "status": "failed", "note": reason})
        return {"placed": False, "call_id": record["id"], "reason": reason}
    except httpx.HTTPError as exc:
        reason = f"Could not reach Sarvam: {type(exc).__name__}"
        store.insert("calls", {**record, "status": "failed", "note": reason})
        return {"placed": False, "call_id": record["id"], "reason": reason}

    store.insert("calls", {**record, "status": "placed", "interaction_id": attempt, "note": ""})
    log.info("call placed purpose=%s", purpose)
    return {"placed": True, "call_id": record["id"], "attempt_id": attempt, "reason": ""}


def pending_purpose(store: Store, phone: str) -> dict[str, Any] | None:
    """The most recent call we placed to this phone (lets /hooks/on-start know why Jodi is calling)."""
    return store.one(
        "SELECT * FROM calls WHERE phone = ? AND direction = 'outbound' AND status = 'placed' ORDER BY created_at DESC LIMIT 1",
        phone,
    )

import pytest
from fastapi.testclient import TestClient

from app import config
from app.seed import seed
from app.store import Store, set_store

AUTH = {"Authorization": "Bearer test-secret"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("TOOL_SHARED_SECRET", "test-secret")
    config.reset_settings()
    s = Store(":memory:")
    seed(s)
    set_store(s)
    from app.main import create_app

    yield TestClient(create_app())
    config.reset_settings()


def test_status_works_without_keys(client):
    st = client.get("/api/status").json()
    assert st["extraction"] == "offline lexicon" and not st["calls_ready"]
    assert client.get("/health").json()["ok"]


def test_priority_list_puts_red_first(client):
    client.post("/api/mothers/m_003/checkin", json={"transcript": "The baby is not drinking milk", "language": "en"})
    first = client.get("/api/mothers").json()[0]
    assert first["id"] == "m_003" and first["baby"]["status"] == "red"


def test_register_and_call_without_keys(client):
    r = client.post("/api/onboarding/register", json={"name": "Asha", "phone": "9876500000", "language": "kn",
                                                       "family": [{"name": "Raju", "relation": "husband", "phone": "9876500001", "decision_maker": True}]})
    assert r.status_code == 200 and r.json()["mother"]["name"] == "Asha"
    call = client.post("/api/calls", json={"mother_id": r.json()["mother"]["id"], "purpose": "checkin"})
    assert call.status_code == 503 and "key not set" in call.json()["detail"]


def test_ticket_flow_over_http(client):
    t = client.post("/api/mothers/m_001/checkin", json={"transcript": "fits since morning"}).json()["ticket"]
    assert client.post(f"/api/tickets/{t['id']}/close", json={"by": "asha"}).status_code == 409
    assert client.post(f"/api/tickets/{t['id']}/ack", json={"by": "family"}).json()["state"] == "acknowledged"
    r = client.post(f"/api/tickets/{t['id']}/reached", json={"by": "asha"}).json()
    assert r["state"] == "reached" and isinstance(r["assigned_to"], list) and r["dismissed_by_family"] is False
    assert client.get("/api/mothers/m_001/audit").json()["valid"]


def test_dashboard_pages_have_data(client):
    client.post("/api/demo/inject", json={"mother_id": "m_002", "caller_phone": "+919800000009", "transcript": "BP is 150 over 100"})
    assert client.get("/api/mothers/m_002/vitals").json()["bp"]
    assert client.get("/api/mothers/m_002/timeline").json()[0]["subject_id"]
    assert client.get("/api/mothers/m_002/planned-calls").json()
    assert client.get("/api/mothers/m_002/facilities").json()["options"]
    assert client.get("/api/asha/a_001/list").json()[0]["priority"] >= 0
    st = client.get("/api/stats").json()
    assert st["mothers_enrolled"] == 3 and "red" in st["open_alerts"]
    assert client.get("/api/stats/status-by-day").json()


def test_share_link_needs_the_code(client):
    s = client.post("/api/mothers/m_001/share", json={"by": "asha"}).json()
    token = s["url"].rsplit("/", 1)[1]
    assert client.post(f"/api/share/{token}/verify", json={"code": "000000x"}).status_code == 401
    from app.api import SHARES
    session = client.post(f"/api/share/{token}/verify", json={"code": SHARES[token]["code"]}).json()["session"]
    rec = client.get(f"/api/share/{token}/record", headers={"X-Share-Session": session}).json()
    assert rec["mother"]["name"] == "Lakshmi" and rec["record_verified"]


def test_voice_tools_need_the_secret(client):
    assert client.post("/hooks/on-start", json={"phone": "+919800000001"}).status_code == 401


def test_on_start_knows_the_mother(client):
    r = client.post("/hooks/on-start", headers=AUTH, json={"phone": "+919800000001", "interaction_id": "i1"}).json()
    assert r["caller_role"] == "mother" and r["mother_name"] == "Lakshmi" and r["language"] == "kn"


def test_asha_hears_her_priority_list(client):
    r = client.post("/hooks/on-start", headers=AUTH, json={"phone": "+919800000009"}).json()
    assert r["caller_role"] == "asha" and "Lakshmi" in r["asha_patient_list"]


def test_assess_risk_from_family_phone(client):
    r = client.post("/tools/assess-risk", headers=AUTH, json={
        "phone": "+919800000002", "interaction_id": "i2", "transcript": "user: she has severe headache and blurred vision"}).json()
    assert r["level"] == "red" and r["say_verbatim"] and r["ticket_id"]


def test_unknown_caller_cannot_hear_history(client):
    r = client.post("/tools/read-summary", headers=AUTH, json={"caller_phone": "+919111111111"}).json()
    assert r["allowed"] is False


def test_asha_update_needs_readback_then_saves(client):
    p = client.post("/tools/record-update", headers=AUTH, json={
        "caller_phone": "+919800000009", "transcript": "Kavya BP is 150 over 100"}).json()
    assert "150" in p["readback_text"] and p["pending_id"]
    c = client.post("/tools/confirm-update", headers=AUTH, json={"pending_id": p["pending_id"], "confirmed": True}).json()
    assert c["saved"]
    entries = client.get("/api/mothers/m_002/timeline").json()
    assert any(e["source"] == "asha_measured" and e["code"] == "bp_systolic" for e in entries)


def test_on_end_is_idempotent(client):
    body = {"phone": "+919800000003", "interaction_id": "i9", "transcript": "user: bukhar hai", "answered": True}
    client.post("/hooks/on-end", headers=AUTH, json=body)
    again = client.post("/hooks/on-end", headers=AUTH, json=body).json()
    assert again.get("duplicate") is True


def test_voice_onboarding_new_mother(client):
    p = client.post("/tools/onboarding-save", headers=AUTH, json={
        "phone": "+919700000000", "transcript": "My name is Meena, it was a c-section, baby 2.8 kg"}).json()
    assert "Meena" in p["readback_text"]
    client.post("/tools/confirm-update", headers=AUTH, json={"pending_id": p["pending_id"]})
    assert any(m["name"] == "Meena" for m in client.get("/api/mothers").json())


def test_unfilled_language_variable_falls_back_to_mother_language(client):
    r = client.post("/tools/assess-risk", headers=AUTH, json={
        "phone": "+919800000001", "interaction_id": "i3", "transcript": "fits since morning", "language": "@language"}).json()
    assert r["level"] == "red" and r["say_verbatim"]


def test_register_existing_phone_updates_and_uses_slip(client):
    from app import slip
    slip.JOBS["job_t"] = {"job_id": "job_t", "phone": "+919800000001", "status": "done", "created_at": "2026-11-30T10:00:00+05:30",
                          "fields": {"delivery_type": "c_section", "complications": ["gestational_hypertension"],
                                     "baby_birth_weight_grams": 2600, "gestation_weeks": 38, "delivery_date": None,
                                     "medicines": [{"name": "Tab. Labetalol", "dose": "100 mg", "frequency": "twice daily"}]}}
    body = {"name": "Lakshmi R", "phone": "9800000001", "language": "kn", "delivery_date": "2026-11-12",
            "family": [{"name": "Ravi", "relation": "husband", "phone": "9800000002", "decision_maker": True}]}
    r = client.post("/api/onboarding/register", json=body)
    assert r.status_code == 200 and r.json()["mother"]["id"] == "m_001"
    m = r.json()["mother"]
    assert m["name"] == "Lakshmi R" and m["delivery_type"] == "c_section" and r.json()["baby"]["birth_weight_grams"] == 2600
    assert any(e["kind"] == "medicine" for e in client.get("/api/mothers/m_001/timeline").json())
    assert client.post("/api/onboarding/register", json=body).status_code == 200  # twice is fine too


def test_family_alert_call_reads_the_script_and_never_transfers(client):
    client.post("/api/mothers/m_001/checkin", json={"transcript": "She had fits", "language": "en"})
    r = client.post("/tools/assess-risk", headers=AUTH, json={
        "phone": "+919800000002", "interaction_id": "fa1", "transcript": "Agent: Am I speaking with Lakshmi's family? | User: yes", "language": "en"}).json()
    assert r["level"] == "red" and "Lakshmi" in r["say_verbatim"] and "108" in r["say_verbatim"]
    assert r["transfer_to"] is None

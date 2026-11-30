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


def test_home_and_status_work_without_keys(client):
    assert client.get("/").status_code == 200
    st = client.get("/api/status").json()
    assert st["extraction"] == "offline lexicon" and not st["calls_ready"]


def test_priority_list_puts_red_first(client):
    client.post("/api/mothers/m_003/checkin", json={"transcript": "The baby is not drinking milk", "language": "en"})
    first = client.get("/api/mothers").json()[0]
    assert first["id"] == "m_003" and first["level"] == "red"


def test_register_and_call_without_keys(client):
    r = client.post("/api/mothers", json={"name": "Asha", "phone": "9876500000", "call_now": True,
                                          "family": [{"name": "Raju", "phone": "9876500001"}]})
    assert r.status_code == 201
    assert r.json()["call"]["placed"] is False and "key not set" in r.json()["call"]["reason"]


def test_ticket_flow_over_http(client):
    t = client.post("/api/mothers/m_001/checkin", json={"transcript": "fits since morning"}).json()["ticket"]
    assert client.post(f"/api/tickets/{t['id']}/close", json={"by": "asha"}).status_code == 409
    assert client.post(f"/api/tickets/{t['id']}/ack", json={"by": "family"}).json()["state"] == "acknowledged"
    assert client.post(f"/api/tickets/{t['id']}/reached", json={"by": "asha"}).json()["state"] == "reached"
    detail = client.get("/api/mothers/m_001").json()
    assert detail["chain"]["valid"]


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
    entries = client.get("/api/mothers/m_002").json()["entries"]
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

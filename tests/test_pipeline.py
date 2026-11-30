from datetime import timedelta

import pytest

from app import tickets
from app.pipeline import run_checkin, summary_text
from app.seed import seed
from app.store import Store, now


@pytest.fixture
def store():
    s = Store(":memory:")
    seed(s)
    return s


def test_green_checkin_says_thank_you(store):
    m = store.mother("m_002")
    r = run_checkin(store, m, "No fever, no bleeding. Baby is feeding well.")
    assert r["level"] == "green" and r["ticket"] is None
    assert "Kavya" in r["reply"]


def test_red_bleeding_opens_ticket_and_reads_fixed_script(store):
    m = store.mother("m_001")
    r = run_checkin(store, m, "The pad got soaked in one hour, and I feel dizzy", language="en")
    assert r["level"] == "red"
    assert r["script_id"] == "RED-BLEED" and "108" in r["say_verbatim"]
    assert r["transfer_to"] == "+919800000002"
    t = r["ticket"]
    assert t["state"] == "notified"
    assert "key not set" in t["history"][-1]["note"]  # family call not dialled without keys
    assert store.mother("m_001")["status"] == "red"


def test_family_dismissal_does_not_lower_or_close(store):
    m = store.mother("m_001")
    run_checkin(store, m, "Baby is not drinking milk at all")
    r = run_checkin(store, m, "It's normal, she's fine, nothing serious", language="en")
    assert r["ticket"]["state"] != "closed"
    assert r["ticket"]["dismissed_by_family"] == 1
    assert "must be checked" in r["reply"]
    assert store.mother("m_001")["baby_status"] == "red"


def test_ticket_closes_only_after_reached_and_non_red_followup(store):
    m = store.mother("m_001")
    t = run_checkin(store, m, "Baby is not drinking milk")["ticket"]
    with pytest.raises(tickets.TicketError):
        tickets.close(store, t["id"], "asha")
    tickets.acknowledge(store, t["id"], "family")
    tickets.reached(store, t["id"], "asha")
    with pytest.raises(tickets.TicketError):
        tickets.close(store, t["id"], "asha")  # no follow-up check yet
    r = run_checkin(store, m, "Baby is feeding well now, no fever")
    assert r["ticket"]["state"] == "closed"


def test_same_call_checked_twice_merges_facts(store):
    m = store.mother("m_002")
    run_checkin(store, m, "I have fever", interaction_id="int_1")
    r = run_checkin(store, m, "I have fever. The baby is feeding less.", interaction_id="int_1")
    assert "D-INF-01" in [x["rule_id"] for x in r["rules"]]
    fever_entries = [e for e in store.entries("m_002") if e["code"] == "fever"]
    assert len(fever_entries) == 1


def test_unacknowledged_red_escalates(store):
    m = store.mother("m_001")
    run_checkin(store, m, "She had fits")
    assert tickets.escalate_due(store, now() + timedelta(minutes=11)) == 1
    t = store.open_ticket("m_001")
    assert "ASHA Sunita" in t["history"][-1]["note"]


def test_summary_mentions_open_alert(store):
    m = store.mother("m_001")
    run_checkin(store, m, "severe headache and blurred vision")
    text = summary_text(store, store.mother("m_001"))
    assert "Lakshmi" in text and "red alert" in text


def test_amber_raised_to_red_alerts_family(store):
    m = store.mother("m_001")
    first = run_checkin(store, m, "There is heavy bleeding", language="en")["ticket"]
    assert first["level"] == "amber"
    r = run_checkin(store, store.mother("m_001"), "Heavy bleeding and I feel dizzy", language="en")
    t = r["ticket"]
    assert t["level"] == "red" and t["id"] == first["id"]
    assert "key not set" in t["history"][-1]["note"]  # the red family call was attempted (no keys in tests)


def test_kannada_cant_breathe_is_red(store):
    r = run_checkin(store, store.mother("m_002"), "ನನಗೆ ಉಸಿರಾಡೋಕೆ ಆಗ್ತಾ ಇಲ್ಲ", language="kn")
    assert r["level"] == "red"


def test_new_red_on_unacknowledged_red_rings_family_again_after_5_min(store):
    m = store.mother("m_001")
    run_checkin(store, m, "She had fits", language="en")
    calls = lambda: store.all("SELECT * FROM calls WHERE purpose = 'family_alert'")  # noqa: E731
    assert len(calls()) == 1
    run_checkin(store, store.mother("m_001"), "Heavy bleeding and I feel dizzy", language="en")
    assert len(calls()) == 1  # within 5 minutes: not again
    store.db.execute("UPDATE calls SET created_at = '2000-01-01T00:00:00Z' WHERE purpose = 'family_alert'")
    run_checkin(store, store.mother("m_001"), "Heavy bleeding and I feel dizzy again", language="en")
    assert len(calls()) == 2

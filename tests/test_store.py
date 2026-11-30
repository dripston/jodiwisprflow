from app.scripts import choose, say
from app.seed import nearest_facility, seed
from app.store import Store, normalise_phone


def test_hash_chain_detects_tampering():
    s = Store(":memory:")
    seed(s)
    assert s.verify_chain("m_001")["valid"]
    first = s.entries("m_001")[0]
    s.db.execute("UPDATE entries SET value = 'edited' WHERE id = ?", (first["id"],))
    result = s.verify_chain("m_001")
    assert not result["valid"] and result["broken_at"] == first["id"]


def test_lookup_by_phone_and_family_phone():
    s = Store(":memory:")
    seed(s)
    assert s.mother_by_phone("98000 00001")["name"] == "Lakshmi"
    assert s.mother_by_family_phone("+919800000002")["id"] == "m_001"
    assert s.asha_by_phone("9800000009")["name"] == "Sunita"


def test_phone_normalisation():
    assert normalise_phone("98000-00001") == "+919800000001"
    assert normalise_phone("+91 98000 00001") == "+919800000001"


def test_emergency_goes_to_24x7_government_hospital():
    f = nearest_facility(12.925, 77.5838, "emergency")
    assert f["open_24x7"] and f["type"] == "government"
    assert f["id"] != "f_phc"


def test_scripts_fall_back_to_english_and_pick_by_rule():
    assert "108" in say("RED-MOTHER", "xx", name="Asha", facility="X")
    assert choose("red", ["M-BLEED-01"], "green", "red") == "RED-BLEED"
    assert choose("red", ["B-FEED-01"], "red", "green") == "RED-BABY"
    assert choose("amber", ["B-CORD-01"], "amber", "green") == "AMBER-BABY"
    assert choose("green", [], "green", "green") is None


def test_phone_forms_all_match():
    from app.store import normalise_phone
    for raw in ["9876543210", "09876543210", "+919876543210", "919876543210", "0091 98765 43210", "+91-98765-43210"]:
        assert normalise_phone(raw) == "+919876543210", raw

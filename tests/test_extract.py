from app.extract import caller_words, lexicon_extract


def codes(text):
    return {(f.subject, f.code, f.present) for f in lexicon_extract(text).facts}


def test_english_bleeding_and_headache():
    c = codes("I changed four pads since morning. My head is very heavy.")
    assert ("mother", "headache_severe", True) in c
    facts = {f.code: f for f in lexicon_extract("I changed four pads since morning.").facts}
    assert facts["pads_soaked_count"].number == 4


def test_baby_context_turns_fever_into_feels_hot():
    c = codes("The baby feels very hot and is not drinking milk.")
    assert ("baby", "feels_hot", True) in c
    assert ("baby", "not_feeding", True) in c


def test_negation_is_recorded_as_absent():
    c = codes("No fever. Bukhar nahi hai.")
    assert ("mother", "fever", False) in c


def test_hindi_devanagari():
    c = codes("मुझे बुखार है। बच्चा दूध नहीं पी रहा।")
    assert ("mother", "fever", True) in c
    assert ("baby", "not_feeding", True) in c


def test_kannada_romanised():
    c = codes("tale bhaara ide, kannu manju")
    assert ("mother", "headache_severe", True) in c
    assert ("mother", "vision_blurred", True) in c


def test_bp_reading():
    facts = {f.code: f.number for f in lexicon_extract("BP was 150 over 100 today").facts}
    assert facts["bp_systolic"] == 150 and facts["bp_diastolic"] == 100


def test_dismissal_and_safety_words():
    r = lexicon_extract("She had a daura in the morning but it's normal, she's fine now")
    assert r.dismissal is True
    assert r.safety_hit == "daura"


def test_denied_safety_word_is_ignored():
    assert lexicon_extract("no fits, no fever").safety_hit is None


def test_agent_lines_are_ignored():
    t = "agent: Is there any fever or heavy bleeding?\nuser: no, all good"
    assert "bleeding" not in caller_words(t)
    assert ("mother", "bleeding_heavy", True) not in codes(t)


def test_json_turns_use_english_text():
    t = '[{"role":"agent","en_text":"Any fever?"},{"role":"user","en_text":"Yes, fever since night"}]'
    assert ("mother", "fever", True) in codes(t)


def test_kannada_bad_headache_and_blur_is_red_pair():
    from app.extract import lexicon_extract
    codes = {f.code for f in lexicon_extract("tale novu jaasti ide, kannu manju aagide").facts}
    assert {"headache_severe", "vision_blurred"} <= codes


def test_llm_missing_a_sign_does_not_hide_it(monkeypatch):
    from app import extract as ex
    monkeypatch.setattr(ex, "get_settings", lambda: type("S", (), {"llm_ready": True})())
    monkeypatch.setattr(ex, "llm_extract", lambda t, timeout=4.0: ex.Extraction(facts=[], engine="sarvam-105b"))
    codes = {f.code for f in ex.extract("bahut khoon aa raha hai, ek ghante mein pad bhar gaya").facts}
    assert "bleeding_heavy" in codes

"""Everyday speech -> clinical facts.

Two extractors with one output shape:
  * `lexicon_extract`: offline, deterministic phrase patterns (English, Hinglish, romanised Kannada,
    Devanagari and Kannada script). Always available, so the app works with no keys.
  * `llm_extract`: Sarvam-105B with a strict JSON schema, used when SARVAM_API_KEY is set.
    Any failure falls back to the lexicon.
A keyword safety net runs on the raw words regardless of which extractor answered.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

import httpx
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from app.config import get_settings
from app.rules import Fact

log = logging.getLogger("jodi.extract")

MOTHER_CODES = {
    "bleeding_heavy", "pads_soaked_count", "pad_soaked_within_hour", "clots_large", "headache_severe",
    "vision_blurred", "swelling_face_hands", "bp_systolic", "bp_diastolic", "fever", "discharge_foul",
    "abdominal_pain_severe", "wound_red_or_oozing", "breast_red_painful", "calf_pain_swelling", "breathless",
    "chest_pain", "fits", "unconscious", "dizziness_fainting", "stopped_bp_medicine", "stopped_iron",
}  # fmt: skip
BABY_CODES = {
    "not_feeding", "feeding_poor", "fits", "breathing_fast", "breaths_per_minute", "chest_indrawing",
    "feels_hot", "feels_cold", "lethargic", "jaundice_palms_soles", "jaundice_face_body", "cord_red_or_pus",
    "vomiting_everything", "wet_nappies_count", "weight_grams",
}  # fmt: skip

LABELS = {
    "bleeding_heavy": "Heavy bleeding", "pads_soaked_count": "Pads soaked", "pad_soaked_within_hour": "Pad soaked within an hour",
    "clots_large": "Large clots", "headache_severe": "Severe headache", "vision_blurred": "Blurred vision",
    "swelling_face_hands": "Swollen face/hands", "bp_systolic": "BP (upper)", "bp_diastolic": "BP (lower)", "fever": "Fever",
    "discharge_foul": "Foul-smelling discharge", "abdominal_pain_severe": "Severe belly pain", "wound_red_or_oozing": "Stitches red/oozing",
    "breast_red_painful": "Red, painful breast", "calf_pain_swelling": "Calf pain/swelling", "breathless": "Breathless",
    "chest_pain": "Chest pain", "fits": "Fits", "unconscious": "Unconscious", "dizziness_fainting": "Dizzy/fainting",
    "stopped_bp_medicine": "Stopped BP medicine", "stopped_iron": "Stopped iron tablets", "not_feeding": "Not feeding",
    "feeding_poor": "Feeding poorly", "breathing_fast": "Breathing fast", "breaths_per_minute": "Breaths per minute",
    "chest_indrawing": "Chest pulling in", "feels_hot": "Feels hot", "feels_cold": "Feels cold", "lethargic": "Very sleepy/floppy",
    "jaundice_palms_soles": "Yellow palms/soles", "jaundice_face_body": "Yellow face/body", "cord_red_or_pus": "Cord red/pus",
    "vomiting_everything": "Vomiting everything", "wet_nappies_count": "Wet nappies", "weight_grams": "Weight",
}  # fmt: skip

BABY_WORDS = r"baby|babies|child|newborn|infant|magu|maguvige|maguvina|bachcha|bachche|bachchi|beti|beta|बच्चा|बच्चे|बच्ची|शिशु|ಮಗು|ಮಗುವಿಗೆ|ಮಗುವಿನ"
SAFETY_WORDS = [
    "not breathing", "stopped breathing", "unconscious", "blue lips", "fits", "seizure", "jhatke", "daura",
    "behosh", "saans nahi", "usiru illa", "neela", "बेहोश", "दौरा", "झटके", "साँस नहीं", "ಉಸಿರು ಇಲ್ಲ", "ಮೂರ್ಛೆ",
]  # fmt: skip
DISMISSAL = re.compile(
    r"it'?s normal|it is normal|she'?s fine|she is fine|nothing serious|sab theek hai|aisa hota hai|chinta mat"
    r"|normal ide|ella sari ide|सब ठीक है|ऐसा होता है|ಎಲ್ಲಾ ಸರಿ ಇದೆ",
    re.IGNORECASE,
)

# (pattern, subject: "mother" | "baby" | None = decide from the sentence, code or "mother_code|baby_code")
PHRASES: list[tuple[str, str | None, str]] = [
    (r"soaked (with)?in (an|one) hour|pad (full|soaked) in (an|one) hour|ghante (mein|alli).{0,25}(geela|bhar|odde)|एक घंटे में.{0,20}(भीग|भर)|ಗಂಟೆ(ಯಲ್ಲಿ|ಲ್ಲಿ| ಒಳಗೆ).{0,25}(ತುಂಬಿ|ಫುಲ್|ನೆನೆ)|ಪ್ಯಾಡ್.{0,20}ಗಂಟೆ.{0,15}(ತುಂಬಿ|ಫುಲ್)|gante(alli|yalli| olage).{0,25}(full|tumbi)", "mother", "pad_soaked_within_hour"),
    (r"\bclots?\b|gadde|थक्के", "mother", "clots_large"),
    (r"heavy bleeding|bleeding (a lot|heavily)|lot of blood|bahut khoon|zyada khoon|बहुत खून|ज़्यादा खून|ತುಂಬಾ ರಕ್ತ|rakta jaasti|(ತುಂಬಾ|ಜಾಸ್ತಿ|ಹೆಚ್ಚು) ಬ್ಲೀಡಿಂಗ್|ಬ್ಲೀಡಿಂಗ್ (ತುಂಬಾ|ಜಾಸ್ತಿ|ಹೆಚ್ಚು)|ರಕ್ತ (ತುಂಬಾ|ಜಾಸ್ತಿ) ಹೋಗ|ರಕ್ತಸ್ರಾವ|(tumba|jaasti|jasti) bleeding|bleeding (tumba|jaasti|jasti)|rakta tumba|tumba rakta", "mother", "bleeding_heavy"),
    (r"(severe|bad|terrible|very bad) headache|head (is )?(very )?heavy|tale bhaara|tale tumba novu|tale novu (tumba|jaasti|jasti|hechchu)|(tumba|jaasti|jasti) tale novu|sar (mein )?bahut dard|sir (mein )?bahut dard|सिर में (बहुत|तेज़) दर्द|सिर भारी|ತಲೆ ತುಂಬಾ ನೋವು|(ತುಂಬಾ|ಜಾಸ್ತಿ) ತಲೆ ?ನೋವು|ತಲೆ ?ನೋವು.{0,40}(ತಡೆಯೋಕೆ|ತಡೆಯಲು|ತಡ್ಕೊಳ್ಳೋಕೆ|ಸಹಿಸೋಕೆ|ಸಹಿಸಲು) ಆಗ(್ತಾ ಇಲ್ಲ|್ತಿಲ್ಲ|ುತ್ತಿಲ್ಲ|ುತ್ತಾ ಇಲ್ಲ)|ತಲೆ ?ನೋವು (ತುಂಬಾ|ಜಾಸ್ತಿ)|tumba talenovu|talenovu (tumba|jaasti)|ತಲೆ ನೋವು (ಜಾಸ್ತಿ|ತುಂಬಾ)|ತಲೆ ಭಾರ", "mother", "headache_severe"),
    (r"blurr(ed|y) vision|can'?t see (clearly|properly)|lights? (blinking|flashing)|aankhon ke aage (andhera|chamak)|kannu manju|धुंधला|आँखों के आगे अंधेरा|ಕಣ್ಣು ಮಂಜು", "mother", "vision_blurred"),
    (r"(face|hands?) (is |are )?swollen|swelling (of|in) (the |her |my )?(face|hands)|chehra sooj|mukha bandide|चेहरा सूज|ಮುಖ ಊದಿ", "mother", "swelling_face_hands"),
    (r"\bfever\b|bukhar|jvara|jwara|बुखार|ज्वर|ಜ್ವರ", None, "fever|feels_hot"),
    (r"feels? (very )?hot|body (is )?(very )?hot|badan garam|maiyalli bisi|बदन गरम|ಮೈ ಬಿಸಿ", None, "fever|feels_hot"),
    (r"feels? (very )?cold|body (is )?(very )?cold|thanda (pad|lag)|maiyalli thanda|ठंडा पड़|ಮೈ ತಣ್ಣಗ", None, "fever|feels_cold"),
    (r"foul[ -]?smell|bad smell|badboo|बदबू|kettu vaasane|ಕೆಟ್ಟ ವಾಸನೆ", "mother", "discharge_foul"),
    (r"(severe|bad) (stomach|tummy|belly|abdominal) pain|pet (mein )?bahut dard|पेट में बहुत दर्द|hotte tumba novu|ಹೊಟ್ಟೆ ತುಂಬಾ ನೋವು", "mother", "abdominal_pain_severe"),
    (r"stitch(es)?.{0,25}(red|pus|oozing|leaking|swollen)|wound.{0,15}(red|pus|oozing)|taanke.{0,15}(laal|pani|mawad)|टांके.{0,15}(लाल|पानी|मवाद)|holige kempu", "mother", "wound_red_or_oozing"),
    (r"breast.{0,15}(red|painful|hard|swollen)|stan.{0,10}(laal|dard)|स्तन.{0,10}(लाल|दर्द)|edhe kempu", "mother", "breast_red_painful"),
    (r"calf.{0,10}(pain|swell)|leg (is )?swollen|pindli.{0,10}dard|पिंडली|kaalu oodhide|ಕಾಲು ಊದಿ", "mother", "calf_pain_swelling"),
    (r"breathless|short(ness)? of breath|can'?t breathe|difficulty breathing|saans phool|saans lene mein (dikkat|takleef)|साँस फूल|साँस लेने में|usiru kashta|ಉಸಿರಾಡ(ೋಕೆ|ಲು) ಆಗ(್ತಾ ಇಲ್ಲ|್ತಿಲ್ಲ|ುತ್ತಿಲ್ಲ|ುತ್ತಾ ಇಲ್ಲ)|ಉಸಿರು ಕಟ್ಟ|ಉಸಿರು (ಸಿಗ್ತಾ|ಸಿಗುತ್ತಿಲ್ಲ)|usiradoke aagtilla|usiru kattutide|ಉಸಿರಾಟ ಕಷ್ಟ", None, "breathless|breathing_fast"),
    (r"chest pain|pain in (her |my )?chest|seene mein dard|सीने में दर्द|edhe novu|ಎದೆ ನೋವು", "mother", "chest_pain"),
    (r"\bfits?\b|seizures?|convulsions?|jhatke|\bdaura\b|दौरा|झटके|ಫಿಟ್ಸ್|ಸೆಳವು", None, "fits|fits"),
    (r"unconscious|fainted|passed out|behosh|बेहोश|moorchhe|ಮೂರ್ಛೆ", "mother", "unconscious"),
    (r"dizz(y|iness)|chakkar|चक्कर|thale suttu|tale suttu|ತಲೆ ?ಸುತ್ತು|ಮೂರ್ಛೆ ಬರ", "mother", "dizziness_fainting"),
    (r"stopped (the |my |her )?(bp|blood pressure) (medicine|tablets?)|bp ki dawai band|बीपी की दवा बंद", "mother", "stopped_bp_medicine"),
    (r"stopped (the |my |her )?iron|iron.{0,15}(band|stopped|nilsidini)|आयरन.{0,10}बंद", "mother", "stopped_iron"),
    (r"(not|isn'?t|is not|won'?t|stopped) (drinking|feeding|taking)( any)? (milk|feeds?|breast ?milk)|(not|isn'?t|stopped) feeding|doodh nahi?n? pee|दूध नहीं पी|haalu kudiyuttilla|ಹಾಲು ಕುಡಿಯುತ್ತಿಲ್ಲ", "baby", "not_feeding"),
    (r"feeding (less|poorly|badly)|drinking less|less milk|not feeding (well|properly)|kam doodh|kam pee|कम दूध|कम पी|haalu kammi|ಹಾಲು ಕಡಿಮೆ", "baby", "feeding_poor"),
    (r"breathing (very )?fast|fast breathing|tez saans|तेज़ साँस|usiru bega|ಉಸಿರು ವೇಗ", "baby", "breathing_fast"),
    (r"chest (is )?(going|pulling|sinking) in|indrawing|पसली चल", "baby", "chest_indrawing"),
    (r"lethargic|floppy|very sleepy|not moving|hardly moving|bilkul sust|सुस्त|tumba nidre|ತುಂಬಾ ನಿದ್ರೆ", "baby", "lethargic"),
    (r"(palms?|soles?|hands and feet).{0,20}yellow|yellow.{0,20}(palms?|soles?)|hatheli.{0,15}peel|हथेली.{0,15}पील|ಅಂಗೈ.{0,15}ಹಳದಿ", "baby", "jaundice_palms_soles"),
    (r"(face|body|eyes|skin) (is |are |looks? |turned )?yellow|yellow (face|body|eyes|skin)|jaundice|peela|पीला|पीली|haladi|ಹಳದಿ|ಕಾಮಾಲೆ", "baby", "jaundice_face_body"),
    (r"cord.{0,15}(red|pus|smell)|naal.{0,10}(laal|mawad)|नाल.{0,10}(लाल|मवाद)|hokkalu.{0,10}(kempu|keevu)", "baby", "cord_red_or_pus"),
    (r"vomit(s|ing)? (everything|all)|throws up everything|sab ulti|सब उल्टी|ella vaanti", "baby", "vomiting_everything"),
]  # fmt: skip

NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "ek": 1, "do": 2, "teen": 3, "chaar": 4, "char": 4, "paanch": 5, "chhe": 6, "saat": 7, "aath": 8,
    "ondu": 1, "eradu": 2, "mooru": 3, "naalku": 4, "nalku": 4, "aidu": 5, "aaru": 6, "elu": 7, "entu": 8,
    "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "सात": 7, "आठ": 8,
}  # fmt: skip
_NUM = r"(\d+|" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + r")"
_PADS = re.compile(rf"{_NUM}\s+(pads?|cloths?|kapde|kapda|batte|पैड|कपड़े)", re.IGNORECASE)
_NAPPIES = re.compile(rf"{_NUM}\s+(wet\s+)?(nappies|nappy|diapers?|langot)", re.IGNORECASE)
_BP = re.compile(r"\b(\d{2,3})\s*(?:/|over|by|बाय)\s*(\d{2,3})\b", re.IGNORECASE)
_BREATHS = re.compile(r"(\d{2,3})\s*(breaths?|times a minute|per minute)", re.IGNORECASE)
_KG = re.compile(r"(\d+(?:\.\d+)?)\s*(kg|kilo|kilos|kilograms?|किलो)", re.IGNORECASE)
_SENTENCE = re.compile(r"(?:[!?।\n;]|\.(?!\d)|,\s+(?:and|but|aur|lekin)\s)+", re.IGNORECASE)
_NEG_BEFORE = re.compile(r"(\bno\b|\bnot\b|\bnever\b|\bnahi\b|\bkoi\b|नहीं|कोई)\s*\S{0,12}\s*$", re.IGNORECASE)
_NEG_AFTER = re.compile(r"^\s*\S{0,6}\s*(nahi|nahin|illa|नहीं|ಇಲ್ಲ)\b", re.IGNORECASE)
_BABY = re.compile(BABY_WORDS, re.IGNORECASE)
_AGENT_LINE = re.compile(r"^\s*(agent|assistant|bot|jodi|ai)\s*:", re.IGNORECASE)
_USER_PREFIX = re.compile(r"^\s*(user|caller|mother|customer|human)\s*:\s*", re.IGNORECASE)


@dataclass
class Extraction:
    facts: list[Fact] = field(default_factory=list)
    dismissal: bool = False
    safety_hit: str | None = None
    safety_subject: str = "mother"
    engine: str = "lexicon"


def caller_words(transcript: str) -> str:
    """Only what the caller said. Accepts plain text, 'agent:/user:' lines or a JSON turn list."""
    text = (transcript or "").strip()
    if text.startswith("["):
        try:
            turns = json.loads(text)
            said = []
            for t in turns:
                role = str(t.get("role", "user")).lower()
                if role in ("agent", "assistant", "bot"):
                    continue
                said.append(str(t.get("en_text") or t.get("text") or t.get("content") or ""))
            return "\n".join(said)
        except (ValueError, AttributeError):
            pass
    lines = [ln for ln in text.splitlines() if not _AGENT_LINE.match(ln)]
    return "\n".join(_USER_PREFIX.sub("", ln) for ln in lines)


def _negated(sentence: str, start: int, end: int) -> bool:
    return bool(_NEG_BEFORE.search(sentence[:start]) or _NEG_AFTER.search(sentence[end:]))


def _number(token: str) -> float:
    return float(token) if token.isdigit() else float(NUMBER_WORDS.get(token.lower(), 0))


def lexicon_extract(transcript: str) -> Extraction:
    words = caller_words(transcript)
    out = Extraction(engine="lexicon")
    seen: dict[tuple[str, str], Fact] = {}
    last_subject = "mother"

    for raw in _SENTENCE.split(words):
        sentence = raw.strip()
        if not sentence:
            continue
        baby_ctx = bool(_BABY.search(sentence))
        # "she has fever ... and the baby too": a sentence without a subject keeps the previous one
        subject_ctx = "baby" if baby_ctx else ("mother" if re.search(r"\b(i|me|my|she|her|mujhe|nanage)\b", sentence, re.I) else last_subject)
        last_subject = subject_ctx

        for pattern, subject, code in PHRASES:
            for m in re.finditer(pattern, sentence, re.IGNORECASE):
                if "|" in code:
                    mother_code, baby_code = code.split("|")
                    subj = subject_ctx
                    code_now = baby_code if subj == "baby" else mother_code
                else:
                    subj, code_now = subject or subject_ctx, code
                present = not _negated(sentence, m.start(), m.end())
                # "not feeding" is itself a negative phrase: never invert it
                if code_now in ("not_feeding", "lethargic"):
                    present = True
                seen[(subj, code_now)] = Fact(subj, code_now, present, None, sentence[:160])

        if (pm := _PADS.search(sentence)) and _number(pm.group(1)):
            seen[("mother", "pads_soaked_count")] = Fact("mother", "pads_soaked_count", True, _number(pm.group(1)), sentence[:160])
        if (nm := _NAPPIES.search(sentence)) and _number(nm.group(1)):
            seen[("baby", "wet_nappies_count")] = Fact("baby", "wet_nappies_count", True, _number(nm.group(1)), sentence[:160])
        if bp := _BP.search(sentence):
            hi, lo = sorted((float(bp.group(1)), float(bp.group(2))), reverse=True)
            if 70 <= hi <= 250 and 40 <= lo <= 150:
                seen[("mother", "bp_systolic")] = Fact("mother", "bp_systolic", True, hi, sentence[:160])
                seen[("mother", "bp_diastolic")] = Fact("mother", "bp_diastolic", True, lo, sentence[:160])
        if br := _BREATHS.search(sentence):
            seen[("baby", "breaths_per_minute")] = Fact("baby", "breaths_per_minute", True, float(br.group(1)), sentence[:160])
        if baby_ctx and (kg := _KG.search(sentence)):
            grams = float(kg.group(1)) * 1000
            if 500 <= grams <= 8000:
                seen[("baby", "weight_grams")] = Fact("baby", "weight_grams", True, grams, sentence[:160])

    # "not feeding" and "feeding poorly" are one sign at two strengths: keep the stronger
    if ("baby", "not_feeding") in seen:
        seen.pop(("baby", "feeding_poor"), None)
    out.facts = list(seen.values())
    out.dismissal = bool(DISMISSAL.search(words))
    out.safety_hit, out.safety_subject = safety_net(words)
    return out


def safety_net(words: str) -> tuple[str | None, str]:
    low = words.lower()
    for w in SAFETY_WORDS:
        idx = low.find(w.lower())
        if idx < 0:
            continue
        # "no fits", "not unconscious", "fits nahi": an explicit denial is not an emergency
        if _NEG_BEFORE.search(low[max(0, idx - 20):idx]) or _NEG_AFTER.search(low[idx + len(w): idx + len(w) + 12]):
            continue
        window = low[max(0, idx - 60): idx + 60]
        return w, ("baby" if _BABY.search(window) else "mother")
    return None, "mother"


_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["facts", "dismissal_detected"],
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["subject", "code", "present", "numeric_value", "quote", "confidence"],
                "properties": {
                    "subject": {"type": "string", "enum": ["mother", "baby"]},
                    "code": {"type": "string"},
                    "present": {"type": "boolean"},
                    "numeric_value": {"type": ["number", "null"]},
                    "quote": {"type": "string"},
                    "confidence": {"type": "number"},
                },
            },
        },
        "dismissal_detected": {"type": "boolean"},
    },
}

_SYSTEM = (
    "You turn a postpartum check-in call into facts. Only report what the caller actually said. "
    "Never diagnose. Use only these codes. Mother: " + ", ".join(sorted(MOTHER_CODES)) + ". Baby: "
    + ", ".join(sorted(BABY_CODES)) + ". present=false for an explicit 'no'. Numbers go in numeric_value "
    "(BP split into bp_systolic and bp_diastolic, weight in grams). dismissal_detected=true when someone plays "
    "a symptom down ('it's normal', 'sab theek hai'). The call may be in Kannada, Hindi, English or a mix."
)


def llm_extract(transcript: str, timeout: float = 7.0) -> Extraction:
    s = get_settings()
    body = {
        "model": s.sarvam_llm_model,
        "messages": [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": caller_words(transcript)}],
        "temperature": 0,
        "response_format": {"type": "json_schema", "json_schema": {"name": "facts", "strict": True, "schema": _SCHEMA}},
    }
    headers = {"api-subscription-key": s.sarvam_api_key, "Content-Type": "application/json"}
    resp = httpx.post(s.sarvam_llm_url, json=body, headers=headers, timeout=timeout)
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    data = json.loads(content)
    out = Extraction(engine="sarvam-105b", dismissal=bool(data.get("dismissal_detected")))
    for f in data.get("facts", []):
        codes = MOTHER_CODES if f.get("subject") == "mother" else BABY_CODES
        if f.get("code") not in codes or float(f.get("confidence", 0)) < 0.6:
            continue  # unknown code or low confidence: never guess
        out.facts.append(Fact(f["subject"], f["code"], bool(f["present"]), f.get("numeric_value"), str(f.get("quote", ""))[:160]))
    return out


LLM_BUDGET_S = 3.0  # live calls: answer fast (the agent allows 10 s including the network); the LLM finishes in the background
_llm_pool = ThreadPoolExecutor(max_workers=4)


def extract(transcript: str, budget: float = LLM_BUDGET_S) -> Extraction:
    lexicon = lexicon_extract(transcript)
    if not get_settings().llm_ready:
        return lexicon
    try:
        result = _llm_pool.submit(llm_extract, transcript, budget).result(timeout=budget)
    except FutureTimeout:
        log.warning("sarvam extraction over %.0fs, using lexicon", budget)
        return lexicon
    except Exception as exc:  # network, quota, schema: the offline path still answers
        log.warning("sarvam extraction failed, using lexicon: %s", type(exc).__name__)
        return lexicon
    # Union, never "LLM only": a danger sign either reader heard must reach the rules. The LLM wins where
    # both heard the same symptom (it handles negation and numbers in messy speech better).
    heard = {(f.subject, f.code) for f in result.facts}
    result.facts += [f for f in lexicon.facts if (f.subject, f.code) not in heard]
    result.safety_hit, result.safety_subject = lexicon.safety_hit, lexicon.safety_subject
    result.dismissal = result.dismissal or lexicon.dismissal
    return result

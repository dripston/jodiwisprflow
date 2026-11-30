"""Speak tool replies in the caller's language.

The voice agent reads tool text out loud, so English text made Jodi switch to English mid-call.
Sentences the backend builds (read-backs, "saved", summaries, facility directions) are translated with
Sarvam Translate into the mother's language. Safety scripts are never sent here: they are fixed,
pre-written texts per language (app/scripts.py). Without a key, or if translation is slow, English is used.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from functools import lru_cache

from app.config import get_settings

log = logging.getLogger("jodi.translate")
CODES = {"kn": "kn-IN", "hi": "hi-IN"}
_pool = ThreadPoolExecutor(max_workers=4)


@lru_cache(maxsize=512)
def _translate(text: str, target: str) -> str:
    from sarvamai import SarvamAI

    client = SarvamAI(api_subscription_key=get_settings().sarvam_api_key)
    res = client.text.translate(input=text, source_language_code="en-IN", target_language_code=target,
                                mode="formal" if target == "hi-IN" else "modern-colloquial",
                                numerals_format="international")  # fmt: skip
    return str(res.translated_text)


def localise(text: str | None, language: str | None, timeout: float = 4.0) -> str | None:
    target = CODES.get((language or "").lower()[:2])
    if not text or not target or not get_settings().sarvam_api_key:
        return text
    try:
        return _pool.submit(_translate, text, target).result(timeout=timeout)
    except FutureTimeout:
        log.warning("translate timed out; speaking English")
    except Exception as exc:  # never block the call on translation
        log.warning("translate failed: %s", exc)
    return text

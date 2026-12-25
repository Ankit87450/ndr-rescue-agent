"""Optional LLM fallback for messages the rules can't read.

It never sees raw PII (pii.mask runs first) and it only classifies; every action still
goes through the same validated path as a rule-based reading. No key set means this
module does nothing and the agent just asks the customer to rephrase.
"""
import json
import logging

import httpx

from . import config
from .pii import mask

log = logging.getLogger("app.llm")

SYSTEM = (
    "You label one customer message from a delivery chat. Reply with JSON only, no prose: "
    '{"intent": one of "slot","yes","no","refuse","not_ordered","prepaid","address","human","offtopic","abuse","unclear",'
    ' "day_offset": integer 0-3 or null, "slot": "morning"|"afternoon"|"evening"|null}. '
    "The message may be English, Hindi, Hinglish or Tamil. "
    "day_offset is days from today when the customer names a day. Do not invent values."
)


class LLM:
    def __init__(self, key=None, model=None):
        self.key = key if key is not None else config.ANTHROPIC_API_KEY
        self.model = model or config.LLM_MODEL
        self.enabled = bool(self.key)

    def interpret(self, text, step, names=()):
        if not self.enabled:
            return None
        safe = mask(text, names)[:400]
        body = {
            "model": self.model,
            "max_tokens": 120,
            "system": SYSTEM,
            "messages": [{"role": "user", "content": f"Chat step: {step}\nCustomer message: {safe}"}],
        }
        try:
            r = httpx.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json=body,
                timeout=12,
            )
            r.raise_for_status()
            txt = "".join(b.get("text", "") for b in r.json().get("content", []))
            txt = txt[txt.index("{"): txt.rindex("}") + 1]
            return json.loads(txt)
        except Exception as e:
            log.warning("llm fallback failed: %s", type(e).__name__)
            return None

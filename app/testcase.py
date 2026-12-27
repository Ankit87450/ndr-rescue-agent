"""Turn a real conversation into a scripted test case.

The output has the same shape as an entry in evals/demo_scripts.json, so ops can paste it
there. It then shows up under "Replay a scenario" and is run by the test suite, which means
a chat that went wrong once can't go wrong the same way again without a test failing.
"""
from datetime import datetime, timedelta, timezone

from .pii import EMAIL, PHONE

IST = timezone(timedelta(hours=5, minutes=30))


def _clean(text):
    # phone numbers and emails never need to travel; pincodes stay because address replies need them
    return PHONE.sub("[phone]", EMAIL.sub("[email]", text or ""))


def build(store, cid):
    c = store.get(cid)
    if not c:
        return None
    msgs = store.messages(cid)
    turns = [_clean(m["text"]) for m in msgs if m["role"] == "customer"]
    bots = [m["text"] for m in msgs if m["role"] == "bot"]
    case = {
        "id": "saved-" + str(c["awb"])[-6:].lower(),
        "title": f"Saved from {c['awb']}: {c['reason'] or 'unknown reason'}",
        "language": c["lang"] or "en",
        "reason_code": c["raw_reason"] or "CUSTOMER_NOT_REACHABLE",
        "turns": turns,
        "expect": c["status"],
        "note": "Saved from the console on " + datetime.now(IST).strftime("%d %b %Y %H:%M") + " IST"
                + ". Check the expected status is what you want, not just what happened.",
        "agent_last_reply": bots[-1] if bots else "",
    }
    if any(m["role"] == "ops" for m in msgs):
        case["note"] += " A person from ops took part in the original chat; only the customer's side is replayed."
    return case
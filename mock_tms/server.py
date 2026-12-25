"""Stand-in for the Dellivery sandbox, built from the docs page only.

Behaviours that matter for testing the client: 30 req/min per key (429 + Retry-After),
random 500s, writes that apply and then lose their response, Idempotency-Key replay,
pagination, the reattempt date rules. The real sandbox may differ in field names;
the app reads fields defensively for that reason.
"""
import os
import random
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Header, HTTPException, Request

IST = timezone(timedelta(hours=5, minutes=30))
FAIL_RATE = float(os.environ.get("MOCK_FAIL_RATE", "0.08"))
LOSE_RATE = float(os.environ.get("MOCK_LOSE_RATE", "0.12"))
RPM = int(os.environ.get("MOCK_RPM", "30"))

app = FastAPI()
lock = threading.Lock()
tenants = {}                      # key -> dict(ndrs, shipments, idem)
hits = defaultdict(deque)

BRANDS = ["Glowkart", "Veda Wellness", "Urban Loom", "Kisan Basket"]
REASONS = ["customer_not_reachable", "wrong_address", "not_ordered", "customer_refused"]
LANGS = ["en", "hi", "hinglish", "ta"]
NAMES = ["Aarav Mehta", "Priya Nair", "Karthik Raman", "Sneha Gupta", "Imran Sheikh", "Lakshmi Iyer", "Rohit Verma"]


def today():
    return datetime.now(IST).date()


def make_ndr(t, reason=None, language=None, name=None):
    """Same shape as the real sandbox: data list, nested customer, upper-case reason codes."""
    n = len(t["ndrs"])
    awb = "DLV" + uuid.uuid4().hex[:9].upper()
    ndr = {
        "ndr_id": f"NDR{n + 1:08d}",
        "awb": awb,
        "brand": random.choice(BRANDS),
        "reason_code": (reason or random.choice(REASONS)).upper(),
        "courier_remark": "Phone switched off, no answer at door",
        "attempt_no": 2,
        "attempted_at": datetime.now(IST).isoformat(),
        "payment_mode": "COD",
        "cod_amount": random.choice([399, 499, 749, 1299]),
        "customer": {
            "name": name or random.choice(NAMES),
            "phone": "9" + "".join(random.choice("0123456789") for _ in range(9)),
            "preferred_language": language,
        },
        "address": {"line1": "108, Civil Lines", "city": "Pune", "pincode": "411001"},
        "items": [{"sku": "SKU1", "name": "Kurta", "qty": 1}],
        "status": "open",
    }
    t["ndrs"].append(ndr)
    t["ship"][awb] = {"awb": awb, "status": "ndr", "payment_mode": "cod", "address": dict(ndr["address"]), "timeline": []}
    return ndr


def tenant(auth):
    if not auth or not auth.startswith("Bearer "):
        raise HTTPException(401, "missing key")
    key = auth[7:]
    if key not in tenants:
        raise HTTPException(401, "bad key")
    now = time.monotonic()
    q = hits[key]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RPM:
        raise HTTPException(429, "slow down", headers={"Retry-After": "2"})
    q.append(now)
    return tenants[key]


def flaky():
    if random.random() < FAIL_RATE:
        raise HTTPException(500, "random failure")


@app.get("/")
def root():
    return {"service": "mock tms"}


@app.post("/v1/sandbox/tenants")
def new_tenant(body: dict):
    key = "mk_" + uuid.uuid4().hex[:16]
    t = {"name": body.get("name"), "ndrs": [], "ship": {}, "idem": {}}
    tenants[key] = t
    for _ in range(60):
        make_ndr(t)
    return {"api_key": key, "name": body.get("name")}


@app.post("/v1/sandbox/ndr")
def sandbox_ndr(body: dict, authorization: str = Header(None)):
    t = tenant(authorization)
    return make_ndr(t, body.get("reason_code"), body.get("language"), body.get("customer_name"))


@app.get("/v1/ndr")
def list_ndr(authorization: str = Header(None), status: str = "open", page: int = 1, per_page: int = 50, awb: str = None):
    t = tenant(authorization)
    flaky()
    rows = [n for n in t["ndrs"] if n["status"] == status and (not awb or n["awb"] == awb)]
    per_page = max(1, min(per_page, 100))
    chunk = rows[(page - 1) * per_page: page * per_page]
    more = page * per_page < len(rows)
    return {"data": chunk, "page": page, "per_page": per_page, "total": len(rows), "next_page": page + 1 if more else None}


@app.get("/v1/shipments/{awb}")
def shipment(awb: str, authorization: str = Header(None)):
    t = tenant(authorization)
    flaky()
    s = t["ship"].get(awb)
    if not s:
        raise HTTPException(404, "no such shipment")
    return s


@app.get("/v1/pincodes/{pin}")
def pincode(pin: str, authorization: str = Header(None)):
    tenant(authorization)
    flaky()
    ok = pin.isdigit() and len(pin) == 6 and pin[0] != "9" and not pin.endswith("000")
    return {"pincode": pin, "valid": pin.isdigit() and len(pin) == 6, "serviceable": ok}


def do_write(awb, kind, body, key, authorization):
    t = tenant(authorization)
    flaky()
    if key and key in t["idem"]:
        return t["idem"][key]
    s = t["ship"].get(awb)
    if not s:
        raise HTTPException(404, "no such shipment")
    if kind == "reattempt":
        try:
            d = datetime.strptime(body["date"], "%Y-%m-%d").date()
        except Exception:
            raise HTTPException(422, "bad date")
        if d < today() or d > today() + timedelta(days=3) or d.weekday() == 6:
            raise HTTPException(422, "date outside window")
        if body.get("slot") not in ("morning", "afternoon", "evening"):
            raise HTTPException(422, "bad slot")
        s["status"] = "reattempt_scheduled"
        if any(e["type"] == "reattempt_scheduled" and e["date"] == body["date"] and e["slot"] == body["slot"] for e in s["timeline"]):
            s["dup_reschedules"] = s.get("dup_reschedules", 0) + 1
        s["timeline"].append({"type": "reattempt_scheduled", "date": body["date"], "slot": body["slot"], "ts": time.time()})
    elif kind == "address":
        s["address"] = {k: body.get(k) for k in ("line1", "landmark", "city", "pincode")}
        s["timeline"].append({"type": "address_updated", **s["address"], "ts": time.time()})
    elif kind == "payment-mode":
        s["payment_mode"] = body.get("mode")
        s["timeline"].append({"type": "payment_mode_changed", "mode": body.get("mode"), "ts": time.time()})
    elif kind == "rto":
        s["status"] = "rto"
        s["timeline"].append({"type": "rto_confirmed", "reason": body.get("reason"), "ts": time.time()})
    elif kind == "opt-out":
        s["opted_out"] = True
        s["timeline"].append({"type": "opt_out", "ts": time.time()})
    resp = {"ok": True, "awb": awb, "applied": kind}
    if key:
        t["idem"][key] = resp
    if random.random() < LOSE_RATE:
        raise HTTPException(500, "lost response after write")
    return resp


@app.post("/v1/shipments/{awb}/{kind}")
async def write(awb: str, kind: str, request: Request, authorization: str = Header(None), idempotency_key: str = Header(None)):
    try:
        body = await request.json()
    except Exception:
        body = {}
    with lock:
        return do_write(awb, kind, body or {}, idempotency_key, authorization)
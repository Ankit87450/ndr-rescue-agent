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
REASONS = ["CUSTOMER_NOT_REACHABLE", "ADDRESS_ISSUE", "CUSTOMER_REFUSED", "COD_NOT_READY", "FUTURE_DELIVERY_REQUESTED"]
REMARKS = {
    "CUSTOMER_NOT_REACHABLE": ["Phone switched off, no answer at door"],
    "ADDRESS_ISSUE": ["Pincode mismatch", "Address incomplete, house number missing", "Could not locate, landmark needed"],
    "CUSTOMER_REFUSED": ["Refused at door", "Customer says not ordered"],
    "COD_NOT_READY": ["Customer did not have cash"],
    "FUTURE_DELIVERY_REQUESTED": ["Customer asked to come later"],
}
LANGS = ["en", "hi", "hinglish", "ta"]
NAMES = ["Aarav Mehta", "Priya Nair", "Karthik Raman", "Sneha Gupta", "Imran Sheikh", "Lakshmi Iyer", "Rohit Verma"]


def today():
    return datetime.now(IST).date()


def make_ndr(t, reason=None, language=None, name=None, remark=None):
    """Same shape as the real sandbox: data list, nested customer, upper-case reason codes."""
    n = len(t["ndrs"])
    code = (reason or random.choice(REASONS)).upper()
    awb = "DLV" + uuid.uuid4().hex[:9].upper()
    ndr = {
        "ndr_id": f"NDR{n + 1:08d}",
        "awb": awb,
        "brand": random.choice(BRANDS),
        "reason_code": code,
        "courier_remark": remark or random.choice(REMARKS.get(code, ["Delivery failed"])),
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
    t["ship"][awb] = {
        "awb": awb, "brand": ndr["brand"], "status": "NDR", "payment_mode": "COD", "cod_amount": ndr["cod_amount"],
        "address": dict(ndr["address"]), "next_attempt": None, "opted_out": False,
        "timeline": [{"at": ndr["attempted_at"], "event": "DELIVERY_FAILED", "detail": code}],
    }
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


def load_seed(t, key, path):
    """Load the pilot pack's events (one JSON per line), re-keying AWBs for this tenant."""
    import json
    tag = key[-6:].upper()
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f):
            ev = json.loads(line)
            ev["awb"] = f"DLV{tag}{i:05d}"
            ev["ndr_id"] = f"NDR{tag}{i:05d}"
            ev["status"] = "open"
            t["ndrs"].append(ev)
            t["ship"][ev["awb"]] = {
                "awb": ev["awb"], "brand": ev["brand"], "status": "NDR", "payment_mode": ev["payment_mode"],
                "cod_amount": ev["cod_amount"], "address": dict(ev["address"]), "next_attempt": None,
                "opted_out": False,
                "timeline": [{"at": ev["attempted_at"], "event": "DELIVERY_FAILED", "detail": ev["reason_code"]}],
            }


@app.post("/v1/sandbox/tenants")
def new_tenant(body: dict):
    key = "mk_" + uuid.uuid4().hex[:16]
    t = {"name": body.get("name"), "ndrs": [], "ship": {}, "idem": {}}
    tenants[key] = t
    seed = os.environ.get("MOCK_SEED_FILE")
    if seed and os.path.exists(seed):
        load_seed(t, key, seed)
    else:
        for _ in range(60):
            make_ndr(t)
    return {"api_key": key, "name": body.get("name"), "ndr_events": len(t["ndrs"])}


@app.post("/v1/sandbox/ndr")
def sandbox_ndr(body: dict, authorization: str = Header(None)):
    t = tenant(authorization)
    return make_ndr(t, body.get("reason_code"), body.get("language"), body.get("customer_name"), body.get("courier_remark"))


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


def log(s, event, detail):
    s["timeline"].append({"at": datetime.now(IST).isoformat(), "event": event, "detail": detail})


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
        if (s.get("next_attempt") or {}).get("date") == body["date"] and s["next_attempt"].get("slot") == body["slot"]:
            s["dup_reschedules"] = s.get("dup_reschedules", 0) + 1
        s["status"] = "REATTEMPT_SCHEDULED"
        s["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
        log(s, "REATTEMPT_SCHEDULED", f"{body['date']} {body['slot']}")
    elif kind == "address":
        s["address"] = {k: body.get(k) for k in ("line1", "landmark", "city", "pincode")}
        log(s, "ADDRESS_UPDATED", body.get("pincode"))
    elif kind == "payment-mode":
        # like the real sandbox: the shipment waits for payment and a link is sent
        s["payment_mode"] = (body.get("mode") or "").upper() + "_PENDING"
        s["payment_link"] = f"https://pay.dellivery.example/{awb}"
        log(s, "PAYMENT_LINK_SENT", s["payment_link"])
    elif kind == "rto":
        s["status"] = "RTO"
        log(s, "RTO_CONFIRMED", body.get("reason"))
    elif kind == "opt-out":
        s["opted_out"] = True
        log(s, "OPT_OUT", "")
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
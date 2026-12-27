import json
import logging
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse

from . import config, metrics, testcase, triage
from .agent import TERMINAL, Agent
from .pii import install_log_masking, mask_phone
from .store import Store
from .tms import TMSError, pick

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
install_log_masking()
log = logging.getLogger("app")

STATIC = Path(__file__).parent / "static"
store = Store()
agent = Agent(store)


def _background():
    last_poll = 0
    while True:
        time.sleep(15)
        try:
            agent.tick()
            if config.POLL_SECS and config.TMS_API_KEY and time.time() - last_poll > config.POLL_SECS:
                last_poll = time.time()
                sync_open_ndrs(config.TMS_API_KEY)
        except Exception as e:
            log.warning("background tick failed: %s", type(e).__name__)


@asynccontextmanager
async def lifespan(_):
    threading.Thread(target=_background, daemon=True).start()
    yield


app = FastAPI(title="NDR rescue", lifespan=lifespan)


def console_auth(request: Request, token: str = Query(None), x_console_token: str = Header(None)):
    if config.CONSOLE_TOKEN and (token or x_console_token) != config.CONSOLE_TOKEN:
        raise HTTPException(401, "console token required")


def sync_open_ndrs(key, limit=None):
    """Pull open NDRs from the TMS and start a conversation for any we haven't seen."""
    tms = agent.tms_for(key)
    started = skipped = 0
    # read the whole backlog first, then contact the most valuable shipments first
    backlog = triage.order(list(tms.list_ndr(status="open", per_page=100)), time.time())
    for raw in backlog:
        awb = str(pick(raw, "awb", "awb_number"))
        if store.latest_for_awb(awb):
            skipped += 1
            continue
        try:
            agent.start(awb, key, ndr=raw)
            started += 1
        except Exception as e:
            log.warning("could not start %s: %s", awb, e)
        if limit and started >= limit:
            break
    return {"started": started, "skipped": skipped}


# ---------------------------------------------------------------- inbound from the TMS

@app.post("/webhooks/tms")
async def tms_webhook(payload: dict = Body(...), authorization: str = Header(None)):
    ev = payload.get("event") or payload.get("type") or ""
    data = payload.get("data") or payload.get("ndr") or payload
    if "ndr" not in ev and not pick(data, "awb", "awb_number"):
        return {"ignored": True}
    key = (authorization or "").removeprefix("Bearer ").strip() or config.TMS_API_KEY
    awb = str(pick(data, "awb", "awb_number"))
    if store.latest_for_awb(awb):
        return {"duplicate": True}   # webhooks get redelivered
    cid, _ = agent.start(awb, key, ndr=data if pick(data, "reason_code", "reason") else None)
    return {"conversation_id": cid}


@app.post("/api/sync", dependencies=[Depends(console_auth)])
def api_sync(body: dict = Body(default={})):
    key = body.get("tms_api_key") or config.TMS_API_KEY
    if not key:
        raise HTTPException(400, "no TMS key configured")
    return sync_open_ndrs(key, limit=body.get("limit"))


# ---------------------------------------------------------------- eval hooks (flag gated)

if config.ENABLE_EVAL_HOOKS:

    @app.post("/api/eval/conversations")
    def eval_start(body: dict = Body(...)):
        awb, key = body.get("awb"), body.get("tms_api_key")
        if not awb or not key:
            raise HTTPException(400, "awb and tms_api_key required")
        try:
            cid, msgs = agent.start(str(awb), key, force=True)
        except LookupError as e:
            raise HTTPException(404, str(e))
        except TMSError as e:
            raise HTTPException(502, f"TMS error: {e}")
        return {"conversation_id": cid, "messages": [{"text": m} for m in msgs]}

    @app.post("/api/eval/conversations/{cid}/messages")
    def eval_message(cid: str, body: dict = Body(...)):
        if not store.get(cid):
            raise HTTPException(404, "unknown conversation")
        replies = agent.on_customer(cid, body.get("text", ""))
        return {"messages": [{"text": r} for r in replies]}


# ---------------------------------------------------------------- customer chat (web, WhatsApp style)

@app.get("/chat/{cid}")
def chat_page(cid: str):
    return FileResponse(STATIC / "chat.html")


@app.get("/api/chat/{cid}/messages")
def chat_poll(cid: str, after: int = 0):
    c = store.get(cid)
    if not c:
        raise HTTPException(404)
    msgs = store.messages(cid, after)
    return {
        "messages": [{"id": m["id"], "from": "me" if m["role"] == "customer" else "them", "who": m["role"],
                      "text": m["text"], "ts": m["ts"]} for m in msgs],
        "brand": c["brand"], "closed": c["status"] in TERMINAL or c["status"] == "closed_abuse",
    }


@app.post("/api/chat/{cid}/send")
def chat_send(cid: str, body: dict = Body(...)):
    if not store.get(cid):
        raise HTTPException(404)
    text = (body.get("text") or "").strip()[:1000]
    if not text:
        raise HTTPException(400, "empty")
    agent.on_customer(cid, text)
    return {"ok": True}


# ---------------------------------------------------------------- ops console API

def _sla(c):
    """Minutes from the failed delivery to our first message; old backlog is labelled, not scored."""
    failed = triage.failed_at(c)
    if not failed or not c["first_contact_at"]:
        return {"first_contact_min": None, "backlog": False}
    mins = (c["first_contact_at"] - failed) / 60.0
    return {"first_contact_min": round(max(mins, 0), 1), "backlog": mins > 24 * 60}


def _view(c):
    return {
        "id": c["id"], "awb": c["awb"], "brand": c["brand"], "customer": c["customer_name"],
        "phone": mask_phone(c["phone"]), "reason": c["reason"], "lang": c["lang"], "status": c["status"],
        "outcome": c["outcome"], "takeover": bool(c["takeover"]), "reminders": c["reminders_sent"],
        "cod": c["cod_amount"], "updated_at": c["updated_at"], "created_at": c["created_at"],
        "resolved_at": c["resolved_at"],
        **_sla(c),
    }


@app.get("/api/console/conversations", dependencies=[Depends(console_auth)])
def console_list(status: str = None, reason: str = None, lang: str = None, brand: str = None, q: str = None,
                 limit: int = 200):
    sql, args = "select * from conversations where 1=1", []
    for col, val in (("status", status), ("reason", reason), ("lang", lang), ("brand", brand)):
        if val:
            sql += f" and {col}=?"
            args.append(val)
    if q:
        sql += " and (awb like ? or customer_name like ?)"
        args += [f"%{q}%", f"%{q}%"]
    sql += " order by updated_at desc limit ?"
    args.append(min(limit, 500))
    rows = store.q(sql, tuple(args))
    items = []
    for r in rows:
        v = _view(r)            # reads the failure time from ctx, so build the view before dropping it
        items.append(v)
    return {"items": items}


@app.get("/api/console/conversations/{cid}", dependencies=[Depends(console_auth)])
def console_one(cid: str):
    c = store.get(cid)
    if not c:
        raise HTTPException(404)
    writes = store.q("select action,status,attempts,last_error,created_at,done_at from writes where conv_id=? order by id", (cid,))
    return {
        **_view(c),
        "messages": store.messages(cid),
        "timeline": store.timeline(c["awb"]),
        "writes": writes,
        "chat_url": f"/chat/{cid}",
    }


@app.get("/api/console/conversations/{cid}/testcase", dependencies=[Depends(console_auth)])
def console_testcase(cid: str):
    case = testcase.build(store, cid)
    if not case:
        raise HTTPException(404)
    if not case["turns"]:
        raise HTTPException(400, "this conversation has no customer messages yet")
    return case


@app.post("/api/console/conversations/{cid}/takeover", dependencies=[Depends(console_auth)])
def console_takeover(cid: str, body: dict = Body(default={})):
    if not store.get(cid):
        raise HTTPException(404)
    agent.set_takeover(cid, bool(body.get("on", True)))
    return {"ok": True}


@app.post("/api/console/conversations/{cid}/reply", dependencies=[Depends(console_auth)])
def console_reply(cid: str, body: dict = Body(...)):
    text = (body.get("text") or "").strip()
    if not text or not store.get(cid):
        raise HTTPException(400)
    agent.ops_message(cid, text)
    return {"ok": True}


@app.post("/api/console/conversations/{cid}/remind", dependencies=[Depends(console_auth)])
def console_remind(cid: str):
    t = agent.send_reminder(cid)
    return {"sent": bool(t)}


@app.post("/api/console/retry-writes", dependencies=[Depends(console_auth)])
def console_retry():
    return {"completed": agent.retry_pending_writes()}


@app.get("/api/console/metrics", dependencies=[Depends(console_auth)])
def console_metrics():
    return metrics.compute(store)


def _start_demo(key, reason_code, language, name="Demo Customer"):
    tms = agent.tms_for(key)
    payload = {"reason_code": reason_code, "language": language, "customer_name": name}
    try:
        raw = tms.request("POST", "/v1/sandbox/ndr", body=payload)
    except TMSError as e:
        raise HTTPException(502, f"sandbox said {e.status}: {e.body}")
    # the response may be the event itself or wrapped in data / ndr
    node = next((raw[k] for k in ("data", "ndr", "event") if isinstance(raw.get(k), dict)), raw)
    awb = pick(node, "awb", "awb_number")
    if not awb:
        raise HTTPException(502, f"couldn't find an awb in the sandbox reply: {str(raw)[:200]}")
    cid, _ = agent.start(str(awb), key, ndr=node if pick(node, "reason_code") else None)
    return {"conversation_id": cid, "chat_url": f"/chat/{cid}", "awb": str(awb)}


@app.post("/api/console/simulate", dependencies=[Depends(console_auth)])
def console_simulate(body: dict = Body(default={})):
    """Handy for demos: spin up a fresh sandbox NDR and start its conversation."""
    key = body.get("tms_api_key") or config.TMS_API_KEY
    if not key:
        raise HTTPException(400, "no TMS key configured")
    return _start_demo(key, body.get("reason_code", "CUSTOMER_NOT_REACHABLE"),
                       body.get("language", "en"), body.get("customer_name", "Demo Customer"))


def _scripts():
    import json
    return json.loads((Path(__file__).parent.parent / "evals" / "demo_scripts.json").read_text(encoding="utf-8"))


@app.get("/api/console/replay/scripts", dependencies=[Depends(console_auth)])
def replay_scripts():
    return [{k: s[k] for k in ("id", "title", "language", "reason_code")} for s in _scripts()]


@app.post("/api/console/replay", dependencies=[Depends(console_auth)])
def replay(body: dict = Body(...)):
    """Play a scripted customer against a fresh demo shipment so the chat can be watched live."""
    key = body.get("tms_api_key") or config.TMS_API_KEY
    if not key:
        raise HTTPException(400, "no TMS key configured")
    script = next((s for s in _scripts() if s["id"] == body.get("script_id")), None)
    if not script:
        raise HTTPException(404, "no such script")
    started = _start_demo(key, script["reason_code"], script["language"], "Replay Customer")
    cid = started["conversation_id"]

    def play():
        for turn in script["turns"]:
            time.sleep(2.5)
            try:
                agent.on_customer(cid, turn)
            except Exception as e:
                log.warning("replay turn failed: %s", type(e).__name__)
                return

    threading.Thread(target=play, daemon=True).start()
    return {**started, "title": script["title"], "turns": len(script["turns"])}


def _describe(action, p):
    """One plain line saying what an approval would do in the TMS."""
    if action == "reattempt":
        return f"Book a new delivery attempt on {p.get('date')}, {p.get('slot')}"
    if action == "address":
        return "Update the address to: " + ", ".join(x for x in (p.get("line1"), p.get("landmark"), p.get("city"), p.get("pincode")) if x)
    if action == "prepaid":
        return "Switch the order from cash on delivery to prepaid"
    if action == "rto":
        return "Send the order back to the seller (RTO), reason: " + str(p.get("reason", "customer_refused")).replace("_", " ")
    return action


@app.get("/api/console/approvals", dependencies=[Depends(console_auth)])
def console_approvals():
    out = []
    for w in store.writes_awaiting_approval():
        said = [m["text"] for m in store.messages(w["conv_id"]) if m["role"] == "customer"]
        out.append({"id": w["id"], "conv_id": w["conv_id"], "awb": w["awb"], "brand": w["brand"], "reason": w["reason"],
                    "action": w["action"], "what": _describe(w["action"], w["payload"]),
                    "customer_said": said[-1] if said else "", "at": w["created_at"]})
    return {"items": out}


@app.post("/api/console/approvals/{wid}", dependencies=[Depends(console_auth)])
def console_decide(wid: int, body: dict = Body(...)):
    res = agent.decide_write(wid, bool(body.get("approve")))
    if res is None:
        raise HTTPException(409, "already decided, or no such request")
    return {"result": res}


@app.get("/api/console/ledger", dependencies=[Depends(console_auth)])
def console_ledger(limit: int = 200):
    return metrics.ledger(store, max(1, min(limit, 500)))


@app.get("/ledger")
def ledger_page():
    return FileResponse(STATIC / "ledger.html")


@app.get("/api/console/digest", dependencies=[Depends(console_auth)])
def console_digest():
    return {"text": metrics.digest(store)}


# ---------------------------------------------------------------- /proof
# Runs tools/failure_demo.py in a separate process against its own in-memory mock TMS,
# so it never touches real shipments, the real key or this app's database.
ROOT = Path(__file__).resolve().parent.parent
_proof_lock = threading.Lock()
_proof_last = {"at": 0.0, "result": None, "args": None}


@app.get("/proof")
def proof_page():
    return FileResponse(STATIC / "proof.html")


@app.post("/api/proof/run")
def proof_run(body: dict = Body(default={})):
    n = max(5, min(int(body.get("n", 20)), 30))
    fail = max(0.0, min(float(body.get("fail", 0.3)), 0.6))
    lose = max(0.0, min(float(body.get("lose", 0.5)), 0.7))
    if not _proof_lock.acquire(blocking=False):
        raise HTTPException(429, "a run is already in progress, try again in a few seconds")
    try:
        # one run at a time, and not more than one every 8 seconds
        if time.time() - _proof_last["at"] < 8 and _proof_last["result"] and _proof_last["args"] == (n, fail, lose):
            return _proof_last["result"]
        cmd = [sys.executable, "-m", "tools.failure_demo", "--n", str(n), "--fail", str(fail), "--lose", str(lose), "--json"]
        try:
            out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "the demo took too long")
        line = (out.stdout.strip().splitlines() or [""])[-1]
        try:
            result = json.loads(line)
        except ValueError:
            log.warning("proof run failed: %s", out.stderr[-300:])
            raise HTTPException(500, "the demo could not run here")
        _proof_last.update(at=time.time(), result=result, args=(n, fail, lose))
        return result
    finally:
        _proof_lock.release()


@app.get("/api/health")
def health():
    return {"ok": True, "llm": agent.llm.enabled, "eval_hooks": config.ENABLE_EVAL_HOOKS}


@app.get("/")
def console_page():
    return FileResponse(STATIC / "console.html")
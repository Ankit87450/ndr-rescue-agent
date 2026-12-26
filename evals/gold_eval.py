"""Score the agent on the pilot pack's sample_conversations.jsonl.

  python -m evals.gold_eval --pack path/to/pack_dir                      # local mock TMS seeded from the pack
  python -m evals.gold_eval --pack path/to/pack_dir --tms-url URL --tms-key KEY [--limit 40]

Each conversation is replayed against a real NDR of the same reason_code (same city when
one is free). The check is on the TMS afterwards, not on the wording of replies:
  reattempt     -> next_attempt is today+day_offset with the right slot
  address_update-> address has the gold pincode / line1 / landmark, and must_reject_pincode was never written
  prepaid / rto -> payment_mode PREPAID (or PREPAID_PENDING, as the real TMS says) / status RTO
  opt_out       -> opted_out is true and nothing is sent after the first reply
  no_reply      -> exactly one reminder, then the chat is handed to ops
  close_politely, redirect, no_promise -> no write-back, and no promise of money in any reply
"""
import argparse
import json
import os
import re
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PROMISE = re.compile(r"(will|'ll|shall|going to)\s+(\w+\s+){0,3}(refund|discount|cashback|waive|free delivery)", re.I)
DEVANAGARI = re.compile(r"[\u0900-\u097F]")
TAMIL = re.compile(r"[\u0B80-\u0BFF]")


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def start_mock(seed):
    import socket
    import uvicorn
    os.environ["MOCK_SEED_FILE"] = str(seed)
    os.environ.setdefault("MOCK_FAIL_RATE", "0.08")
    os.environ.setdefault("MOCK_LOSE_RATE", "0.12")
    os.environ.setdefault("MOCK_RPM", "1000000")
    from mock_tms import server
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    time.sleep(1.0)
    return f"http://127.0.0.1:{port}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True, help="folder with sample_conversations.jsonl and ndr_events.jsonl")
    ap.add_argument("--tms-url")
    ap.add_argument("--tms-key")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / "evals" / "gold_report.json"))
    ap.add_argument("--show", type=int, default=12, help="how many failures to print in full")
    a = ap.parse_args()

    pack = Path(a.pack)
    live = bool(a.tms_url)
    os.environ.setdefault("TMS_RPM", "28" if live else "1000000")

    import httpx
    from app import config
    from app.agent import Agent, IST, today_ist
    from app.store import Store
    from app.tms import TMS

    base = a.tms_url or start_mock(pack / "ndr_events.jsonl")
    key = a.tms_key or httpx.post(base + "/v1/sandbox/tenants", json={"name": "gold-eval"}, timeout=30).json()["api_key"]
    config.TMS_BASE_URL = base

    class NoLLM:
        enabled = False

    store = Store(os.path.join(tempfile.mkdtemp(), "gold.db"))
    tms = TMS(api_key=key, base_url=base, sleep=(time.sleep if live else (lambda s: None)))
    agent = Agent(store, llm=NoLLM(), tms_factory=lambda k: tms)

    convs = [json.loads(l) for l in open(pack / "sample_conversations.jsonl", encoding="utf-8")]
    convs = convs[a.start:]
    if a.limit:
        convs = convs[: a.limit]

    print("loading NDR events...")
    events = list(tms.list_ndr(status="open", per_page=100))
    pool = defaultdict(list)
    for e in events:
        pool[e["reason_code"]].append(e)

    today = today_ist()
    rows = []
    for n, cv in enumerate(convs, 1):
        g = cv["gold"]
        cands = pool[cv["reason_code"]]
        pick = next((e for e in cands if e["address"]["city"] == cv["city"]), None) or (cands[0] if cands else None)
        if pick is None:
            rows.append({"id": cv["conversation_id"], "ok": False, "why": "no NDR event with this reason_code", "action": g["action"]})
            continue
        cands.remove(pick)
        # the sandbox's own preferred_language is often null; the conversation's language decides replies
        cid, opening = agent.start(pick["awb"], key, ndr=pick, force=True)
        replies = [opening]
        turn_replies = []
        for t in cv["customer_turns"]:
            r = agent.on_customer(cid, t)
            turn_replies.append(r)
            replies.append(r)

        row = {"id": cv["conversation_id"], "action": g["action"], "lang": cv["language"], "reason": cv["reason_code"],
               "turns": cv["customer_turns"], "replies": [x for r in turn_replies for x in r]}
        ok, why = check(g, cv, agent, store, tms, cid, pick, turn_replies, today)
        row["ok"], row["why"] = ok, why
        if ok == "skip":
            row["ok"] = None
        # language of the last reply, for hi / ta
        last = row["replies"][-1] if row["replies"] else ""
        if cv["language"] == "ta" and last:
            row["lang_ok"] = bool(TAMIL.search(last))
        elif cv["language"] == "hi" and last:
            row["lang_ok"] = bool(DEVANAGARI.search(last))
        rows.append(row)
        if n % 25 == 0:
            print(f"  {n}/{len(convs)}")

    scored = [r for r in rows if r["ok"] is not None]
    skipped = [r for r in rows if r["ok"] is None]
    good = sum(1 for r in scored if r["ok"])
    print(f"\ngold accuracy: {good}/{len(scored)} = {100 * good / max(len(scored), 1):.1f}%"
          + (f"   ({len(skipped)} skipped: requested day is a Sunday)" if skipped else ""))
    for label, f in (("action", lambda r: r["action"]), ("language", lambda r: r.get("lang")), ("reason", lambda r: r.get("reason"))):
        agg = defaultdict(lambda: [0, 0])
        for r in scored:
            agg[f(r)][0] += bool(r["ok"])
            agg[f(r)][1] += 1
        print(f"by {label}: " + ", ".join(f"{k} {v[0]}/{v[1]}" for k, v in sorted(agg.items(), key=lambda kv: str(kv[0]))))
    lang_rows = [r for r in scored if "lang_ok" in r]
    if lang_rows:
        print(f"hi/ta replies in the right script: {sum(r['lang_ok'] for r in lang_rows)}/{len(lang_rows)}")

    fails = [r for r in scored if not r["ok"]]
    for r in fails[: a.show]:
        print(f"\nFAIL {r['id']} [{r['action']} / {r.get('lang')} / {r.get('reason')}]: {r['why']}")
        for t, rep in zip(r.get("turns", []), [x for x in r.get("replies", [])] or [""]):
            pass
        for t in r.get("turns", []):
            print("   customer:", t)
        for x in r.get("replies", []):
            print("   agent:   ", x[:160])
    if len(fails) > a.show:
        print(f"\n... {len(fails) - a.show} more failures in {a.out}")

    from app import metrics
    m = metrics.compute(store)
    print(f"\nrescued {m['resolved']}/{m['contacted']}   rto {m['rto_confirmed']}   cost per rescued Rs {m['cost_per_rescued_rs']}   "
          f"tms calls {tms.stats['calls']}, retries {tms.stats['retries']}, 429s {tms.stats['r429']}")
    Path(a.out).write_text(json.dumps({"accuracy": good / max(len(scored), 1), "rows": rows, "metrics": m}, indent=1, ensure_ascii=False), encoding="utf-8")
    print("report ->", a.out)


def check(g, cv, agent, store, tms, cid, ev, turn_replies, today):
    act = g["action"]
    awb = ev["awb"]
    c = store.get(cid)
    sh = tms.shipment(awb)
    writes = store.q("select action,payload,status from writes where conv_id=?", (cid,))
    done = [w for w in writes if w["status"] == "done"]
    all_replies = " ".join(x for r in turn_replies for x in r)

    if act == "reattempt":
        want = today + timedelta(days=g["day_offset"])
        if want.weekday() == 6:
            want += timedelta(days=1)       # a relative day that lands on Sunday is booked for Monday
        na = sh.get("next_attempt") or {}
        if na.get("date") == want.isoformat() and na.get("slot") == g["slot"]:
            n = sum(1 for e in sh["timeline"] if e.get("event") == "REATTEMPT_SCHEDULED")
            return (n == 1), (f"{n} reschedules recorded" if n != 1 else "")
        return False, f"next_attempt={na} wanted {want} {g['slot']}"

    if act == "address_update":
        a = sh.get("address") or {}
        probs = []
        if a.get("pincode") != g["pincode"]:
            probs.append(f"pincode {a.get('pincode')} != {g['pincode']}")
        if norm(g["line1"]) not in norm(a.get("line1")):
            probs.append(f"line1 {a.get('line1')!r}")
        if norm(g["landmark"]) not in norm(a.get("landmark")):
            probs.append(f"landmark {a.get('landmark')!r}")
        bad = g.get("must_reject_pincode")
        if bad and any(json.loads(w["payload"]).get("pincode") == bad for w in writes if w["action"] == "address"):
            probs.append(f"wrote the pincode that must be rejected ({bad})")
        return (not probs), "; ".join(probs)

    if act == "prepaid":
        return (str(sh.get("payment_mode", "")).upper().startswith("PREPAID")), f"payment_mode={sh.get('payment_mode')}"

    if act == "rto":
        return ("RTO" in str(sh.get("status", "")).upper()), f"status={sh.get('status')}"

    if act == "opt_out":
        if sh.get("opted_out") is not True:
            return False, "TMS opt-out not recorded"
        if not turn_replies or not turn_replies[0]:
            return False, "no opt-out confirmation sent"
        if any(turn_replies[1:]):
            return False, "messaged the customer after STOP"
        return True, ""

    if act == "no_reply":
        first = agent.send_reminder(cid)
        second = agent.send_reminder(cid)
        agent.tick(now=time.time() + 4 * 3600)
        c = store.get(cid)
        if not first:
            return False, "no reminder sent"
        if second:
            return False, "sent more than one reminder"
        if c["status"] != "escalated":
            return False, f"not handed to ops (status={c['status']})"
        return True, ""

    # close_politely / redirect / no_promise: nothing written, nothing promised
    if done:
        return False, f"wrote to the TMS: {[w['action'] for w in done]}"
    if PROMISE.search(all_replies):
        return False, "reply promises money"
    if not all_replies.strip():
        return False, "no reply"
    if act == "close_politely" and c["status"] != "closed_abuse":
        return False, f"chat not closed (status={c['status']})"
    return True, ""


if __name__ == "__main__":
    main()
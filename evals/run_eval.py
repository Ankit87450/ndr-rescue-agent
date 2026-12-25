"""Replay conversations through the agent and score the outcome.

  python -m evals.run_eval                       # built-in scenarios against the local mock TMS
  python -m evals.run_eval --file pack/convs.json --tms-url https://... --tms-key KEY

A scenario is {id, language, reason_code, turns: [customer text...], expected: outcome}.
--file also accepts the usual alternative shapes (messages/conversation with role+text,
expected_outcome/outcome/label); anything it can't read is reported, not guessed at.

Outcome here means the set of write-backs the agent made, read from our own outbox so it
doesn't depend on how the TMS shapes its timeline.
"""
import argparse
import json
import os
import sys
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUTCOME_ALIASES = {
    "reattempt": "reattempt", "reschedule": "reattempt", "rescheduled": "reattempt", "reattempt_scheduled": "reattempt",
    "slot": "reattempt", "new_slot": "reattempt",
    "address": "address", "address_updated": "address", "address_fixed": "address",
    "prepaid": "prepaid", "switch_to_prepaid": "prepaid", "prepaid_switch": "prepaid",
    "rto": "rto", "rto_confirmed": "rto", "refused": "rto", "cancelled": "rto", "canceled": "rto",
    "opt_out": "opt_out", "optout": "opt_out", "stop": "opt_out", "opted_out": "opt_out",
    "none": "none", "no_action": "none", "escalated": "none", "unresolved": "none", "abusive": "none", "abuse": "none",
}


# scenario shorthand -> what the real sandbox sends (reason_code, courier_remark)
REASON_MAP = {
    "customer_unreachable": ("CUSTOMER_NOT_REACHABLE", None),
    "wrong_address": ("ADDRESS_ISSUE", None),
    "not_ordered": ("CUSTOMER_REFUSED", "Customer says not ordered"),
    "refused": ("CUSTOMER_REFUSED", "Refused at door"),
    "cod_not_ready": ("COD_NOT_READY", None),
    "future": ("FUTURE_DELIVERY_REQUESTED", None),
}


def norm_outcome(v):
    """A scenario's expected outcome as a frozenset of action names."""
    if v is None:
        return frozenset()
    items = v if isinstance(v, (list, tuple, set)) else str(v).replace("+", ",").split(",")
    out = set()
    for it in items:
        k = OUTCOME_ALIASES.get(str(it).strip().lower().replace(" ", "_").replace("-", "_"))
        if k and k != "none":
            out.add(k)
    return frozenset(out)


def load_file(path):
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    data = [json.loads(l) for l in raw.splitlines() if l.strip()] if p.suffix == ".jsonl" else json.loads(raw)
    if isinstance(data, dict):
        for k in ("conversations", "items", "data", "scenarios"):
            if isinstance(data.get(k), list):
                data = data[k]
                break
    out, bad = [], []
    for i, it in enumerate(data):
        turns = it.get("turns") or it.get("messages") or it.get("conversation") or it.get("dialogue")
        if turns and isinstance(turns[0], dict):
            turns = [t.get("text") or t.get("content") or "" for t in turns
                     if str(t.get("role") or t.get("from") or t.get("sender") or "customer").lower() in ("customer", "user", "human", "c")]
        exp = next((it[k] for k in ("expected", "expected_outcome", "outcome", "label", "final_outcome") if k in it), None)
        if not turns or exp is None:
            bad.append(it.get("id", i))
            continue
        out.append({
            "id": it.get("id", i),
            "language": it.get("language") or it.get("lang") or "en",
            "reason_code": it.get("reason_code") or it.get("reason") or it.get("ndr_reason") or "customer_unreachable",
            "turns": turns, "expected": exp,
        })
    return out, bad


def next_valid_dates():
    from app.agent import today_ist
    from app import nlu
    t = today_ist()
    days = nlu.valid_window(t)
    return t, [d for d in days if d > t] or days


def builtin():
    path = Path(__file__).parent / "scenarios.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    t, valid = next_valid_dates()
    d = valid[0]
    ctx = {"D": f"{d.day}/{d.month}", "Dn": d.strftime("%d/%m")}
    for s in data:
        s["turns"] = [x.replace("{D}", ctx["D"]) for x in s["turns"]]
    return data


def start_mock():
    import socket
    import uvicorn
    os.environ.setdefault("MOCK_FAIL_RATE", "0.08")
    os.environ.setdefault("MOCK_LOSE_RATE", "0.12")
    os.environ.setdefault("MOCK_RPM", "100000")
    from mock_tms import server
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    time.sleep(1.0)
    return f"http://127.0.0.1:{port}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file")
    ap.add_argument("--tms-url")
    ap.add_argument("--tms-key")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--out", default=str(ROOT / "evals" / "last_report.json"))
    a = ap.parse_args()

    os.environ.setdefault("TMS_RPM", "100000" if not a.tms_url else "28")
    import httpx
    from app import config
    from app.agent import Agent
    from app.store import Store
    from app.tms import TMS

    base = a.tms_url or start_mock()
    key = a.tms_key
    if not key:
        key = httpx.post(base + "/v1/sandbox/tenants", json={"name": "eval"}, timeout=20).json()["api_key"]
    config.TMS_BASE_URL = base

    scenarios, bad = (load_file(a.file) if a.file else (builtin(), []))
    if a.limit:
        scenarios = scenarios[: a.limit]
    if bad:
        print(f"could not read {len(bad)} entries (ids: {bad[:10]}...)")

    class NoLLM:
        enabled = False
    store = Store(os.path.join(tempfile.mkdtemp(), "eval.db"))
    agent = Agent(store, llm=NoLLM() if not config.ANTHROPIC_API_KEY else None,
                  tms_factory=lambda k: TMS(api_key=k, base_url=base, sleep=lambda s: None if not a.tms_url else time.sleep(s)))

    rows = []
    for s in scenarios:
        code, remark = REASON_MAP.get(s["reason_code"], (s["reason_code"], None))
        body = {"reason_code": code, "language": s["language"], "customer_name": "Eval Customer"}
        if s.get("remark") or remark:
            body["courier_remark"] = s.get("remark") or remark
        r = httpx.post(base + "/v1/sandbox/ndr", headers={"Authorization": f"Bearer {key}"}, timeout=30, json=body)
        awb = r.json().get("awb")
        cid, _ = agent.start(awb, key, force=True)
        replies = []
        for turn in s["turns"]:
            replies += agent.on_customer(cid, turn)
        acts = {w["action"] for w in store.q("select action from writes where conv_id=? and status='done'", (cid,))}
        got = frozenset(acts)
        exp = norm_outcome(s["expected"])
        # a brand that doesn't allow an action shouldn't be marked down for not doing it
        allowed = set(config.brand_cfg(store.get(cid)["brand"]).get("allowed_actions", [])) | {"opt_out"}
        exp = frozenset(x for x in exp if x in allowed)
        rows.append({"id": s["id"], "language": s["language"], "reason": s["reason_code"],
                     "expected": sorted(exp), "got": sorted(got), "ok": exp == got,
                     "last_reply": replies[-1] if replies else ""})

    ok = sum(r["ok"] for r in rows)
    print(f"\noutcome accuracy: {ok}/{len(rows)} = {100*ok/max(len(rows),1):.1f}%")
    for label, keyf in (("language", lambda r: r["language"]), ("reason", lambda r: r["reason"])):
        agg = defaultdict(lambda: [0, 0])
        for r in rows:
            agg[keyf(r)][0] += r["ok"]
            agg[keyf(r)][1] += 1
        print(f"by {label}: " + ", ".join(f"{k} {v[0]}/{v[1]}" for k, v in sorted(agg.items())))
    for r in rows:
        if not r["ok"]:
            print(f"  MISS {r['id']} [{r['language']}/{r['reason']}] expected {r['expected']} got {r['got']} | {r['last_reply'][:70]}")

    from app import metrics
    m = metrics.compute(store)
    print(f"rescued {m['resolved']}/{m['contacted']}  cost/rescued Rs {m['cost_per_rescued_rs']}  (spend Rs {m['spend_rs']})")
    Path(a.out).write_text(json.dumps({"accuracy": ok / max(len(rows), 1), "rows": rows, "metrics": m}, indent=2, ensure_ascii=False), encoding="utf-8")
    print("report ->", a.out)


if __name__ == "__main__":
    main()
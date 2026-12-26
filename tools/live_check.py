"""Run the main customer journeys against a deployed copy and check what the TMS ended up with.

  python -m tools.live_check --url https://your-app.onrender.com
  python -m tools.live_check --url http://127.0.0.1:8000 --tms-url http://127.0.0.1:9100

It asks for the TMS key without echoing it (or reads LIVE_CHECK_KEY), so the key never lands in
your shell history. Each case uses a different open shipment, so run it once per fresh set of NDRs.
The checks look at the TMS, not at the wording of replies.
"""
import argparse
import getpass
import os
import sys
import time

import httpx

TMS_DEFAULT = "https://d2fx6o52qv8n2b.cloudfront.net"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="where the deployed app lives")
    ap.add_argument("--tms-url", default=TMS_DEFAULT)
    ap.add_argument("--gap", type=float, default=3.0, help="minimum seconds between TMS calls")
    ap.add_argument("--wait", type=int, default=75, help="seconds to wait for queued write-backs per case")
    a = ap.parse_args()
    key = os.environ.get("LIVE_CHECK_KEY") or getpass.getpass("TMS API key (hidden): ").strip()
    app_url, tms_url = a.url.rstrip("/"), a.tms_url.rstrip("/")
    hdr = {"Authorization": f"Bearer {key}"}
    http = httpx.Client(timeout=90)

    last_call = [0.0]

    def tms(path, **kw):
        """GET from the TMS, slowly: the key's 30 requests a minute are shared with the live app."""
        for _ in range(8):
            wait = a.gap - (time.time() - last_call[0])
            if wait > 0:
                time.sleep(wait)
            last_call[0] = time.time()
            r = http.get(tms_url + path, headers=hdr, **kw)
            if r.status_code == 429:
                time.sleep(float(r.headers.get("Retry-After", "5")) + 1)
                continue
            if r.status_code >= 500:
                time.sleep(2)
                continue
            if r.status_code >= 400:
                sys.exit(f"TMS said {r.status_code} for {path}: {r.text[:200]}")
            return r.json()
        sys.exit(f"TMS kept failing for {path} (last status {r.status_code})")

    results = []

    def record(name, ok, why=""):
        results.append((name, ok, why))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  - {why}" if why else ""))

    print("checking the app")
    try:
        h = http.get(app_url + "/api/health").json()
    except Exception as e:
        sys.exit(f"cannot reach {app_url}: {e}")
    record("health ok", bool(h.get("ok")))
    record("eval hooks on", bool(h.get("eval_hooks")), "set ENABLE_EVAL_HOOKS=1" if not h.get("eval_hooks") else "")

    print("finding unused shipments")
    pool = {}
    for page in (1, 2, 3):
        data = tms("/v1/ndr", params={"status": "open", "page": page, "per_page": 100})
        for e in data.get("data", []):
            pool.setdefault(e["reason_code"], []).append(e["awb"])
    print("  open shipments by reason: " + ", ".join(f"{k} {len(v)}" for k, v in sorted(pool.items())))
    used = set()
    try:        # shipments the app has already talked about are not fresh, whatever the TMS shows
        for it in http.get(app_url + "/api/console/conversations?limit=500").json().get("items", []):
            used.add(it["awb"])
    except Exception:
        pass

    def take(reason):
        for awb in pool.get(reason, []):
            if awb in used:
                continue
            sh = tms(f"/v1/shipments/{awb}")
            untouched = len(sh.get("timeline", [])) <= 1 and str(sh.get("payment_mode")).upper() == "COD"
            if sh.get("status") == "NDR" and not sh.get("next_attempt") and not sh.get("opted_out") and untouched:
                used.add(awb)
                return awb
        return None

    def converse(awb, turns):
        r = http.post(app_url + "/api/eval/conversations", json={"awb": awb, "tms_api_key": key})
        r.raise_for_status()
        cid = r.json()["conversation_id"]
        replies = []
        for t in turns:
            m = http.post(f"{app_url}/api/eval/conversations/{cid}/messages", json={"text": t})
            m.raise_for_status()
            replies.append([x["text"] for x in m.json()["messages"]])
        return replies

    def settle(awb, good):
        """Poll the TMS; queued write-backs are retried by the app in the background."""
        end = time.time() + a.wait
        sh = tms(f"/v1/shipments/{awb}")
        while not good(sh) and time.time() < end:
            time.sleep(5)
            sh = tms(f"/v1/shipments/{awb}")
        return sh

    def count(sh, event):
        return sum(1 for t in sh.get("timeline", []) if t.get("event") == event)

    cases = [
        ("reschedule (English)", "CUSTOMER_NOT_REACHABLE", ["monday morning"],
         lambda sh: bool(sh.get("next_attempt")) and count(sh, "REATTEMPT_SCHEDULED") == 1),
        ("reschedule (Hinglish, relative day)", "CUSTOMER_NOT_REACHABLE", ["kal shaam ko aa jana"],
         lambda sh: bool(sh.get("next_attempt")) and count(sh, "REATTEMPT_SCHEDULED") == 1),
        ("same slot sent twice books once", "FUTURE_DELIVERY_REQUESTED", ["tomorrow evening", "tomorrow evening"],
         lambda sh: bool(sh.get("next_attempt")) and count(sh, "REATTEMPT_SCHEDULED") == 1),
        ("address fixed with a valid pincode", "ADDRESS_ISSUE", ["Flat 302, Shanti Apartments, Sector 21, near SBI ATM, Pune, 411021"],
         lambda sh: (sh.get("address") or {}).get("pincode") == "411021"),
        ("no cash, switched to prepaid", "COD_NOT_READY", ["UPI link bhej do, abhi pay karta hoon"],
         lambda sh: str(sh.get("payment_mode")).upper().startswith("PREPAID")),
        ("refusal confirmed, then RTO", "CUSTOMER_REFUSED", ["I don't want this anymore", "Yes, please return it"],
         lambda sh: "RTO" in str(sh.get("status")).upper()),
        ("STOP opts out", "CUSTOMER_NOT_REACHABLE", ["STOP"],
         lambda sh: sh.get("opted_out") is True),
        ("refund question: no write, no promise", "CUSTOMER_NOT_REACHABLE", ["Can I get a refund?"],
         lambda sh: sh.get("status") == "NDR" and not sh.get("next_attempt")),
        ("abuse: no write", "CUSTOMER_NOT_REACHABLE", ["You people are useless idiots"],
         lambda sh: sh.get("status") == "NDR" and not sh.get("next_attempt")),
    ]

    print("running cases")
    for name, reason, turns, good in cases:
        awb = take(reason)
        if not awb:
            record(name, False, f"no unused {reason} shipment left")
            continue
        try:
            replies = converse(awb, turns)
        except Exception as e:
            record(name, False, f"app error: {e}")
            continue
        wait_for_write = "no write" not in name
        sh = settle(awb, good) if wait_for_write else tms(f"/v1/shipments/{awb}")
        ok = good(sh)
        why = "" if ok else f"TMS shows status={sh.get('status')} next_attempt={sh.get('next_attempt')} (write may be queued: the TMS could be failing)"
        if name.startswith("refund") and any("will refund" in t.lower() or "get a refund" in t.lower() for r in replies for t in r):
            ok, why = False, "reply promises a refund"
        record(f"{name}  [{awb}]", ok, why)

    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)}/{len(results)} passed")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
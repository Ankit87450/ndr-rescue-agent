"""Show what happens when the TMS misbehaves on writes.

  python -m tools.failure_demo                      # 40 shipments, 30% 500s, 50% lost responses
  python -m tools.failure_demo --n 100 --fail 0.4 --lose 0.6

It starts the mock TMS in-process, turns the failure rates up, and books a reattempt
for every shipment twice over:
  1. the agent's way (Idempotency-Key, read-back check, durable retry queue)
  2. a naive client that just retries on any error and sends no key
Then it counts the REATTEMPT_SCHEDULED entries on each shipment's timeline. One is right.
"""
import argparse
import os
import socket
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--fail", type=float, default=0.30, help="share of writes that return 500 before anything happens")
    ap.add_argument("--lose", type=float, default=0.50, help="share of writes applied but answered with 500")
    ap.add_argument("--json", action="store_true", help="print one JSON line instead of the table (used by the /proof page)")
    a = ap.parse_args()

    os.environ.setdefault("TMS_RPM", "1000000")
    import httpx
    import uvicorn
    from datetime import timedelta
    from app import config
    from app.agent import Agent, today_ist
    from app.store import Store
    from app.tms import TMS
    from mock_tms import server

    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    time.sleep(1.0)
    base = f"http://127.0.0.1:{port}"
    server.RPM = 1_000_000
    config.TMS_BASE_URL = base

    key = httpx.post(base + "/v1/sandbox/tenants", json={"name": "demo"}).json()["api_key"]
    hdr = {"Authorization": f"Bearer {key}"}
    for _ in range(a.n * 6):
        httpx.post(base + "/v1/sandbox/ndr", headers=hdr, json={"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en"})

    server.FAIL_RATE, server.LOSE_RATE = 0.0, 0.0
    tms = TMS(api_key=key, base_url=base, sleep=lambda s: None)
    events = [e for e in tms.list_ndr(status="open", per_page=100) if e["reason_code"] == "CUSTOMER_NOT_REACHABLE"]
    if len(events) < a.n * 2:
        sys.exit(f"only {len(events)} reschedule-type shipments in the mock; try a smaller --n")
    mine, theirs = events[: a.n], events[a.n: a.n * 2]

    class NoLLM:
        enabled = False

    store = Store(os.path.join(tempfile.mkdtemp(), "demo.db"))
    agent = Agent(store, llm=NoLLM(), tms_factory=lambda k: tms)

    # open every chat while the TMS is healthy, then break it for the writes
    convs = [(e["awb"], agent.start(e["awb"], key, ndr=e, force=True)[0]) for e in mine]
    server.FAIL_RATE, server.LOSE_RATE = a.fail, a.lose

    said_done, said_wait = [], 0
    for awb, cid in convs:
        agent.on_customer(cid, "tomorrow evening")
        if store.get(cid)["status"] == "resolved":
            said_done.append(awb)       # the customer was told it is booked
        else:
            said_wait += 1              # the customer was told it is being confirmed
    rounds = 0
    while store.q("select count(*) n from writes where status='pending'")[0]["n"] and rounds < 60:
        agent.retry_pending_writes()
        rounds += 1

    # naive client: retry on any error, no idempotency key
    day = today_ist() + timedelta(days=1)
    if day.weekday() == 6:
        day += timedelta(days=1)        # no Sunday deliveries
    want = {"date": day.isoformat(), "slot": "evening"}
    for e in theirs:
        for _ in range(6):
            try:
                httpx.post(f"{base}/v1/shipments/{e['awb']}/reattempt", headers=hdr, json=want, timeout=10).raise_for_status()
                break
            except httpx.HTTPError:
                continue

    server.FAIL_RATE, server.LOSE_RATE = 0.0, 0.0

    def tally(awbs):
        c = Counter()
        for awb in awbs:
            sh = httpx.get(f"{base}/v1/shipments/{awb}", headers=hdr).json()
            c[sum(1 for t in sh["timeline"] if t["event"] == "REATTEMPT_SCHEDULED")] += 1
        return c

    ours, naive = tally([e["awb"] for e in mine]), tally([e["awb"] for e in theirs])
    liar = 0
    for awb in said_done:
        sh = httpx.get(f"{base}/v1/shipments/{awb}", headers=hdr).json()
        liar += not sh.get("next_attempt")
    stats = tms.stats
    if a.json:
        import json
        print(json.dumps({
            "n": a.n, "fail": a.fail, "lose": a.lose,
            "agent": {"once": ours[1], "double": sum(v for k, v in ours.items() if k > 1), "never": ours[0]},
            "naive": {"once": naive[1], "double": sum(v for k, v in naive.items() if k > 1), "never": naive[0]},
            "tms_calls": stats["calls"], "retries": stats["retries"], "queue_passes": rounds,
            "told_booked": len(said_done), "told_confirming": said_wait, "told_booked_wrongly": liar,
        }))
        srv.should_exit = True
        return
    print(f"\nTMS misbehaving: {int(a.fail * 100)}% of writes fail, {int(a.lose * 100)}% are applied but the answer is lost\n")
    print(f"{'':28}{'agent':>10}{'naive retry':>14}")
    print(f"{'shipments':28}{a.n:>10}{a.n:>14}")
    print(f"{'booked exactly once':28}{ours[1]:>10}{naive[1]:>14}")
    print(f"{'double-booked (2+)':28}{sum(v for k, v in ours.items() if k > 1):>10}{sum(v for k, v in naive.items() if k > 1):>14}")
    print(f"{'never booked':28}{ours[0]:>10}{naive[0]:>14}")
    print(f"\nagent: {stats['calls']} TMS calls, {stats['retries']} retries, {rounds} queue passes to drain")
    print(f"customers told 'booked' straight away: {len(said_done)}, told 'being confirmed': {said_wait}, told 'booked' when it was not: {liar}")
    srv.should_exit = True


if __name__ == "__main__":
    main()
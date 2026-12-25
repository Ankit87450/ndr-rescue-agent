"""Read every NDR from a sandbox tenant and print what's in it.

  python tools/explore_sandbox.py <api key> [base url]

Saves the raw events to sample/ndr_all.json (keep that out of git).
"""
import json
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("TMS_RPM", "25")

from app.tms import TMS  # noqa: E402

key = sys.argv[1]
base = sys.argv[2] if len(sys.argv) > 2 else "https://d2fx6o52qv8n2b.cloudfront.net"
tms = TMS(api_key=key, base_url=base)

events = []
for status in ("open", "closed"):
    got = list(tms.list_ndr(status=status, per_page=100))
    print(f"{status}: {len(got)} events")
    events += got

Path("sample").mkdir(exist_ok=True)
Path("sample/ndr_all.json").write_text(json.dumps(events, indent=1, ensure_ascii=False), encoding="utf-8")

def show(title, counter, n=30):
    print(f"\n{title}")
    for k, v in counter.most_common(n):
        print(f"  {v:5d}  {k}")

show("reason_code", Counter(e.get("reason_code") for e in events))
show("preferred_language", Counter((e.get("customer") or {}).get("preferred_language") for e in events))
show("brand", Counter(e.get("brand") for e in events))
show("attempt_no", Counter(e.get("attempt_no") for e in events))
show("payment_mode", Counter(e.get("payment_mode") for e in events))
show("keys on an event", Counter(k for e in events for k in e))
by_reason = {}
for e in events:
    by_reason.setdefault(e.get("reason_code"), Counter())[e.get("courier_remark")] += 1
print("\ncourier remarks per reason_code")
for r, c in by_reason.items():
    print(" ", r)
    for remark, n in c.most_common(4):
        print(f"     {n:5d}  {remark}")

if events:
    awb = events[0]["awb"]
    print("\nshipment", awb)
    print(json.dumps(tms.shipment(awb), indent=1, ensure_ascii=False)[:1500])
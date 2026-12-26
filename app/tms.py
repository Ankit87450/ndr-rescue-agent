"""Client for the Dellivery TMS.

Things it has to survive: 429s with Retry-After, random 500s, timeouts, and writes that
succeed on the server but whose response never arrives. Writes carry a stable
Idempotency-Key so a retry replays instead of repeating, and if we still can't tell
what happened we read the shipment back and look for the change.
"""
import json
import logging
import random
import threading
import time
from collections import deque

import httpx

from . import config

log = logging.getLogger("app.tms")


class TMSError(Exception):
    def __init__(self, msg, status=None, body=None):
        super().__init__(msg)
        self.status = status
        self.body = body


class WriteUnconfirmed(TMSError):
    """Retries ran out and the read-back didn't show the change either."""


class Window:
    """Sliding one-minute window shared by every call made with the same key."""

    def __init__(self, per_min):
        self.per_min = per_min
        self.hits = deque()
        self.lock = threading.Lock()

    def wait(self):
        while True:
            with self.lock:
                now = time.monotonic()
                while self.hits and now - self.hits[0] > 60:
                    self.hits.popleft()
                if len(self.hits) < self.per_min:
                    self.hits.append(now)
                    return
                sleep_for = 60 - (now - self.hits[0]) + 0.05
            time.sleep(max(sleep_for, 0.05))

    def penalise(self, secs):
        """Server said 429: pretend the window is full for a while."""
        with self.lock:
            now = time.monotonic()
            while len(self.hits) < self.per_min:
                self.hits.append(now)
        time.sleep(secs)


_windows = {}
_windows_lock = threading.Lock()


def _window_for(key):
    with _windows_lock:
        if key not in _windows:
            _windows[key] = Window(config.TMS_RPM)
        return _windows[key]


class TMS:
    def __init__(self, api_key=None, base_url=None, timeout=None, max_tries=6, sleep=time.sleep):
        self.key = api_key or config.TMS_API_KEY
        self.base = (base_url or config.TMS_BASE_URL).rstrip("/")
        self.timeout = timeout or config.TMS_TIMEOUT
        self.max_tries = max_tries
        self.win = _window_for(self.key)
        self.sleep = sleep
        self.http = httpx.Client(timeout=self.timeout)
        self.stats = {"calls": 0, "retries": 0, "r429": 0, "r5xx": 0, "timeouts": 0}

    def close(self):
        self.http.close()

    # -------------------------------------------------------------- plumbing

    def _headers(self, idem=None):
        h = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        if idem:
            h["Idempotency-Key"] = idem
        return h

    def _backoff(self, attempt):
        base = min(0.4 * (2 ** attempt), 6.0)
        return base * (0.6 + random.random() * 0.8)

    def request(self, method, path, params=None, body=None, idem=None):
        url = self.base + path
        last = None
        for attempt in range(self.max_tries):
            self.win.wait()
            self.stats["calls"] += 1
            try:
                r = self.http.request(method, url, params=params, json=body, headers=self._headers(idem))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                self.stats["timeouts"] += 1
                last = TMSError(f"transport: {type(e).__name__}")
                self.stats["retries"] += 1
                self.sleep(self._backoff(attempt))
                continue

            if r.status_code == 429:
                self.stats["r429"] += 1
                ra = _retry_after(r)
                log.info("429 from TMS, waiting %.1fs", ra)
                self.win.penalise(ra)
                last = TMSError("rate limited", 429)
                continue
            if r.status_code >= 500:
                self.stats["r5xx"] += 1
                self.stats["retries"] += 1
                last = TMSError(f"server {r.status_code}", r.status_code, r.text[:300])
                self.sleep(self._backoff(attempt))
                continue
            if r.status_code >= 400:
                raise TMSError(f"{method} {path} -> {r.status_code}", r.status_code, _json(r))
            return _json(r)
        raise last or TMSError("gave up")

    # -------------------------------------------------------------- reads

    def list_ndr(self, status="open", per_page=50, awb=None, max_pages=200):
        """Walk every page. Yields raw event dicts."""
        page = 1
        seen = set()
        while page and max_pages > 0:
            params = {"status": status, "page": page, "per_page": per_page}
            if awb:
                params["awb"] = awb
            data = self.request("GET", "/v1/ndr", params=params)
            items = _items(data)
            for it in items:
                k = json.dumps(it, sort_keys=True, default=str)
                if k in seen:
                    continue
                seen.add(k)
                yield it
            nxt = data.get("next_page") if isinstance(data, dict) else None
            page = nxt
            max_pages -= 1

    def find_ndr(self, awb):
        """Look for one shipment's NDR, open ones first, then closed."""
        for status in ("open", "closed"):
            try:
                for it in self.list_ndr(status=status, awb=awb, max_pages=3):
                    if str(pick(it, "awb", "awb_number")) == str(awb):
                        return it
            except TMSError as e:
                if e.status in (400, 404):
                    continue
                raise
        return None

    def shipment(self, awb):
        return self.request("GET", f"/v1/shipments/{awb}")

    def pincode(self, pin):
        try:
            return self.request("GET", f"/v1/pincodes/{pin}")
        except TMSError as e:
            if e.status == 404:
                return {"serviceable": False}
            raise

    # -------------------------------------------------------------- writes

    def write(self, awb, action, payload, idem):
        path, body = _route(awb, action, payload)
        try:
            return self.request("POST", path, body=body, idem=idem)
        except TMSError as e:
            # 4xx on a retry usually means "already done" (409/422 on a duplicate reattempt)
            if e.status in (409, 422) or (e.status and e.status >= 500) or e.status is None or e.status == 429:
                if self.confirm(awb, action, payload):
                    log.info("write %s %s confirmed by read-back after %s", action, awb, e)
                    return {"confirmed_by_readback": True}
                if e.status in (409, 422):
                    raise
                raise WriteUnconfirmed(f"{action} for {awb} unconfirmed: {e}", e.status, e.body)
            raise

    def confirm(self, awb, action, payload):
        try:
            sh = self.shipment(awb)
        except TMSError:
            return False
        return evidence_in(sh, action, payload)


def _route(awb, action, p):
    if action == "reattempt":
        return f"/v1/shipments/{awb}/reattempt", {"date": p["date"], "slot": p["slot"], "note": p.get("note", "")}
    if action == "address":
        return f"/v1/shipments/{awb}/address", {k: p.get(k, "") for k in ("line1", "landmark", "city", "pincode")}
    if action == "prepaid":
        return f"/v1/shipments/{awb}/payment-mode", {"mode": "prepaid"}
    if action == "rto":
        return f"/v1/shipments/{awb}/rto", {"reason": p.get("reason", "customer_refused")}
    if action == "opt_out":
        return f"/v1/shipments/{awb}/opt-out", {}
    raise ValueError(action)


def evidence_in(sh, action, p):
    """Does the shipment already show this change? Used when a write's outcome is unknown.
    Timeline entries look like {at, event, detail}; other fields are checked directly."""
    blob = json.dumps(sh, default=str).lower()
    events = " ".join(f"{e.get('event', '')} {e.get('detail', '')}".lower()
                      for e in (sh.get("timeline") or []) if isinstance(e, dict))
    if action == "reattempt":
        na = json.dumps(sh.get("next_attempt"), default=str).lower()
        return (p["date"] in na and p["slot"].lower() in na) or (p["date"] in blob and p["slot"].lower() in blob)
    if action == "address":
        a = json.dumps(sh.get("address"), default=str).lower()
        return str(p.get("pincode", "")) in a and str(p.get("line1", "")).lower()[:20] in a
    if action == "prepaid":
        # the real TMS answers PREPAID_PENDING and sends a payment link; PREPAID comes once it is paid
        return str(sh.get("payment_mode", "")).lower().startswith("prepaid") or "payment_link_sent" in events
    if action == "rto":
        return "rto" in str(sh.get("status", "")).lower() or "rto" in events
    if action == "opt_out":
        return sh.get("opted_out") is True or "opt_out" in events or "opted_out" in events
    return False


# -------------------------------------------------------------- helpers

def _retry_after(r):
    try:
        return min(max(float(r.headers.get("Retry-After", "2")), 0.5), 65)
    except ValueError:
        return 2.0


def _json(r):
    try:
        return r.json()
    except Exception:
        return {"raw": r.text[:500]}


def _items(data):
    if isinstance(data, list):
        return data
    for k in ("items", "data", "results", "ndrs", "events"):
        if isinstance(data.get(k), list):
            return data[k]
    return []


def pick(d, *names, default=None):
    for n in names:
        if isinstance(d, dict) and d.get(n) not in (None, ""):
            return d[n]
    return default
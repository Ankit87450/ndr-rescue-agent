"""The conversation agent: a small state machine.

Language understanding is rules first (nlu.py) with an optional LLM fallback. What gets
written to the TMS is decided here, never by free text from a model.
"""
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from . import config, nlu
from .llm import LLM
from .store import Store
from .templates import SLOT_NAMES, fmt_date, say
from .tms import TMS, TMSError, WriteUnconfirmed, pick
from .tms import _route as _route_for

log = logging.getLogger("app.agent")

IST = timezone(timedelta(hours=5, minutes=30))
TERMINAL = {"resolved", "rto", "opted_out", "closed_abuse", "unresponsive"}


def today_ist():
    override = config.env("FAKE_TODAY")
    if override:
        return datetime.strptime(override, "%Y-%m-%d").date()
    return datetime.now(IST).date()


def canon_reason(raw, remark=""):
    """Map the TMS reason_code (plus the courier remark) onto the cases we handle."""
    r = str(raw or "").lower().replace("-", "_").replace(" ", "_")
    m = str(remark or "").lower()
    # "not ordered" arrives as a remark on CUSTOMER_REFUSED, not as its own code
    if "not ordered" in m or "didn't order" in m or "did not order" in m or "not_order" in r or "fake" in r:
        return "not_ordered"
    if "cod" in r and ("ready" in r or "cash" in r):
        return "cod_not_ready"
    if "future" in r or "later" in r or "reschedul" in r:
        return "future"
    if any(k in r for k in ("address", "pincode", "incomplete", "landmark")):
        return "wrong_address"
    if any(k in r for k in ("refus", "reject", "declin", "cancel", "no_longer", "changed_mind")):
        return "refused"
    if any(k in r for k in ("unreach", "no_answer", "not_reach", "switched_off", "unavail", "not_avail", "not_home")):
        return "unreachable"
    return "other"


OPENERS = {
    "unreachable": "open_unreachable",
    "wrong_address": "open_wrong_address",
    "not_ordered": "open_not_ordered",
    "refused": "open_refused",
    "cod_not_ready": "open_cod_not_ready",
    "future": "open_future",
    "other": "open_generic",
}
START_STEP = {
    "unreachable": "await_slot",
    "wrong_address": "await_address",
    "not_ordered": "await_notordered",
    "refused": "await_refuse_choice",
    "cod_not_ready": "await_slot",
    "future": "await_slot",
    "other": "await_slot",
}
ASK_KEY = {
    "await_slot": "ask_unreachable",
    "await_address": "ask_wrong_address",
    "await_notordered": "ask_not_ordered",
    "await_refuse_choice": "ask_refused",
    "await_yes_rto": "rto_confirm_ask",
    "done": "closed_polite",
}


class Agent:
    def __init__(self, store: Store, llm=None, tms_factory=None):
        self.store = store
        self.llm = llm or LLM()
        self.tms_factory = tms_factory or (lambda key: TMS(api_key=key))
        self._tms = {}

    def tms_for(self, key):
        if key not in self._tms:
            self._tms[key] = self.tms_factory(key)
        return self._tms[key]

    # ------------------------------------------------------------------ start

    def start(self, awb, tms_key, ndr=None, force=False):
        existing = self.store.latest_for_awb(awb)
        if existing and not force:
            c = self.store.get(existing)
            if c["status"] not in TERMINAL and c["tms_key"] == tms_key:
                return existing, [m["text"] for m in self.store.messages(existing) if m["role"] == "bot"][:1]

        tms = self.tms_for(tms_key)
        raw = ndr or tms.find_ndr(awb)
        if not raw:
            raise LookupError(f"no NDR found for {awb}")
        cid = self._open(raw, tms_key)
        self.store.event(awb, "ndr_received", {"reason": raw.get("reason_code") or raw.get("reason")}, cid)
        return cid, self._opening(cid)

    def _open(self, raw, tms_key):
        awb = str(pick(raw, "awb", "awb_number"))
        raw_reason = pick(raw, "reason_code", "reason", "ndr_reason", "failure_reason", default="")
        remark = pick(raw, "courier_remark", "remark", default="")
        reason = canon_reason(raw_reason, remark)
        brand = pick(raw, "brand", "brand_name", "merchant", "seller", default="")
        addr = raw.get("address") if isinstance(raw.get("address"), dict) else {}
        ctx = {
            "step": START_STEP[reason],
            "addr": {},
            "known_city": pick(raw, "city", default=None) or addr.get("city"),
            "known_pin": pick(raw, "pincode", "pin", default=None) or addr.get("pincode"),
            "base_addr": {k: addr.get(k) for k in ("line1", "city", "pincode")} if addr else {},
            "issue": str(remark).lower(),
            "failed_at": pick(raw, "attempted_at", "failed_at", default=None),
            "done": [],
        }
        cust = raw.get("customer") if isinstance(raw.get("customer"), dict) else {}
        pref = cust.get("preferred_language") or pick(raw, "language", "lang", "customer_language")
        return self.store.new_conversation(
            awb=awb,
            tms_key=tms_key,
            brand=brand,
            customer_name=cust.get("name") or pick(raw, "customer_name", "name", "consignee", default="there"),
            phone=cust.get("phone") or pick(raw, "phone", "customer_phone", "mobile", default=""),
            cod_amount=_num(pick(raw, "cod_amount", "amount", "cod", default=None)),
            reason=reason,
            raw_reason=str(raw_reason),
            lang=nlu.canon_lang(pref),     # often null: the customer's first message decides
            ctx=ctx,
        )

    def _opening(self, cid):
        c = self.store.get(cid)
        lang = self._lang(c)
        cfg = config.brand_cfg(c["brand"])
        hello = say(lang, "hello_formal" if cfg.get("tone") == "formal" else "hello_friendly", name=c["customer_name"])
        hint = say(lang, "prepaid_hint") if "prepaid" in cfg.get("allowed_actions", []) else ""
        text = say(lang, OPENERS[c["reason"]], hello=hello, brand=c["brand"] or "your seller", awb=c["awb"], prepaid_hint=hint)
        now = time.time()
        self.store.update(cid, status="awaiting_customer", first_contact_at=now, last_bot_at=now)
        self._say(cid, [text], first=True)
        self.store.event(c["awb"], "conversation_started", {"reason": c["reason"], "lang": lang}, cid)
        return [text]

    # ------------------------------------------------------------------ helpers

    def _lang(self, c):
        cfg = config.brand_cfg(c.get("brand"))
        allowed = cfg.get("languages", ["en", "hinglish", "hi", "ta"])
        return c["lang"] if c["lang"] in allowed else "en"

    def _say(self, cid, texts, role="bot", first=False):
        c = self.store.get(cid)
        for t in texts:
            self.store.add_message(cid, role, t)
            self.store.event(c["awb"], "agent_message" if role == "bot" else "ops_message", {"text": t}, cid)
        n = c["msgs_out"] + len(texts)
        self.store.update(cid, msgs_out=n, last_bot_at=time.time())

    def _allowed(self, c, action):
        if action == "opt_out":      # never a brand decision
            return True
        return action in config.brand_cfg(c["brand"]).get("allowed_actions", [])

    def _needs_approval(self, c, action):
        if action == "opt_out":
            return False
        return action in config.APPROVE_ACTIONS or action in config.brand_cfg(c["brand"]).get("approve_actions", [])

    def _close(self, cid, status, outcome=None):
        f = {"status": status}
        if outcome:
            f["outcome"] = outcome
        if status in ("resolved", "rto", "opted_out", "closed_abuse"):
            f["resolved_at"] = time.time()
        self.store.update(cid, **f)

    def _write(self, cid, action, payload):
        """Queue + send one write-back. Returns 'done', 'pending' or 'rejected'."""
        c = self.store.get(cid)
        if not self._allowed(c, action):
            self.store.event(c["awb"], "action_blocked", {"action": action}, cid)
            return "blocked"
        canon = json.dumps(payload, sort_keys=True)
        # keyed on shipment + payload, not conversation, so a restarted chat can't repeat a write
        idem = hashlib.sha1(f"{c['awb']}|{c['tms_key']}|{action}|{canon}".encode()).hexdigest()[:40]
        wid, fresh = self.store.queue_write(cid, c["awb"], action, payload, idem)
        row = self.store.write_row(wid)
        if row["status"] == "done":
            return "done"
        if row["status"] == "awaiting_approval":      # customer repeated themselves while ops hasn't decided yet
            return "pending"
        if row["status"] == "rejected_by_ops":
            return "blocked"
        if fresh and self._needs_approval(c, action):
            self.store.set_write_status(wid, "awaiting_approval")
            self.store.event(c["awb"], "write_awaiting_approval", {"action": action}, cid)
            return "pending"
        return self._send_write(row, c)

    def _send_write(self, row, c):
        tms = self.tms_for(c["tms_key"])
        try:
            res = tms.write(row["awb"], row["action"], row["payload"], row["idem"])
        except WriteUnconfirmed as e:
            self.store.finish_write(row["id"], "pending", e)
            self.store.event(row["awb"], "tms_write_pending", {"action": row["action"], "error": str(e)}, c["id"])
            return "pending"
        except TMSError as e:
            self.store.finish_write(row["id"], "rejected", e)
            self.store.event(row["awb"], "tms_write_rejected",
                             {"action": row["action"], "status": e.status, "body": e.body}, c["id"])
            return "rejected"
        via = "read-back" if isinstance(res, dict) and res.get("confirmed_by_readback") else "tms reply"
        self.store.finish_write(row["id"], "done", via=via)
        self.store.event(row["awb"], "tms_write", {"action": row["action"], "payload": row["payload"]}, c["id"])
        return "done"

    def retry_pending_writes(self):
        n = 0
        for row in self.store.pending_writes():
            c = self.store.get(row["conv_id"]) if row["conv_id"] else None
            if not c:
                continue
            if self._send_write(row, c) == "done":
                n += 1
                self._after_late_write(c, row)
        return n

    def _after_late_write(self, c, row):
        if row["action"] == "reattempt":
            self.store.update(c["id"], status="resolved", outcome="reattempt_scheduled", resolved_at=time.time())
        elif row["action"] == "rto":
            self._close(c["id"], "rto", "rto_" + str((row.get("payload") or {}).get("reason", "customer_refused")))

    # ------------------------------------------------------------------ ops approval

    def decide_write(self, wid, approve, who="ops"):
        """An ops person approves or rejects a write that was held back. Returns the outcome or None."""
        row = self.store.write_row(wid)
        if not row or row["status"] != "awaiting_approval" or not row["conv_id"]:
            return None
        with self.store.conv_lock(row["conv_id"]):
            row = self.store.write_row(wid)
            if row["status"] != "awaiting_approval":     # someone else got there first
                return None
            c = self.store.get(row["conv_id"])
            if not approve:
                self.store.set_write_status(wid, "rejected_by_ops")
                self.store.event(c["awb"], "write_rejected_by_ops", {"action": row["action"], "by": who}, c["id"])
                self.store.update(c["id"], takeover=1, status="escalated")
                return "rejected"
            self.store.set_write_status(wid, "pending")
            self.store.event(c["awb"], "write_approved", {"action": row["action"], "by": who}, c["id"])
            res = self._send_write(self.store.write_row(wid), c)
            if res == "done":
                self._after_late_write(c, row)
                self._tell_done(c, row)
            return res

    def _tell_done(self, c, row):
        """The customer was told it was being confirmed; now that it is in the TMS, say so."""
        lang, p = self._lang(c), row["payload"]
        if row["action"] == "reattempt":
            d = datetime.strptime(p["date"], "%Y-%m-%d").date()
            text = say(lang, "slot_done", date=fmt_date(d, lang), slot=SLOT_NAMES[lang][p["slot"]])
        elif row["action"] == "rto":
            text = say(lang, "rto_done")
        elif row["action"] == "prepaid":
            text = say(lang, "prepaid_done")
        elif row["action"] == "address":
            text = say(lang, "address_done", addr=", ".join(x for x in (p.get("line1"), p.get("city"), p.get("pincode")) if x))
        else:
            return
        self._say(c["id"], [text])

    # ------------------------------------------------------------------ customer turn

    def on_customer(self, cid, text):
        with self.store.conv_lock(cid):
            return self._turn(cid, text)

    def _turn(self, cid, text):
        c = self.store.get(cid)
        if not c:
            raise LookupError(cid)
        text = (text or "").strip()
        self.store.add_message(cid, "customer", text)
        self.store.event(c["awb"], "customer_message", {"chars": len(text)}, cid)
        lang = nlu.detect_lang(text, fallback=c["lang"]) if text else c["lang"]
        self.store.update(cid, last_customer_at=time.time(), lang=lang)
        c["lang"] = lang

        if c["takeover"]:
            return []
        if c["status"] in ("opted_out", "closed_abuse"):
            return []

        step_before = (c["ctx"] or {}).get("step")
        last_write = (self.store.q("select max(id) m from writes where conv_id=?", (cid,))[0]["m"]) or 0
        replies = self._decide(c, text)
        if replies:
            self._say(cid, replies)
        self._record_decision(cid, text, step_before, last_write)
        return replies

    def _what_they_said(self, text):
        """Plain label for what the customer's message was understood as, for the console."""
        checks = (
            ("stop / opt out", nlu.is_stop), ("human wanted", nlu.wants_human), ("never ordered", nlu.says_not_ordered),
            ("refused the delivery", nlu.says_refuse), ("asked for money back or a discount", nlu.asks_money),
            ("wants to pay online", nlu.says_prepaid), ("hostile", nlu.is_abusive),
        )
        for label, fn in checks:
            if fn(text):
                return label
        d, sl = nlu.parse_slot(text, today_ist())
        found = []
        if d or sl:
            found.append("a day and slot" if d and sl else "a day" if d else "a slot")
        if nlu.find_pincode(text):
            found.append("a pincode")
        if nlu.looks_like_address(text):
            found.append("address details")
        if found:
            return "gave " + " and ".join(found)
        yn = nlu.yes_no(text)
        if yn:
            return "said " + str(yn).lower()
        if nlu.is_offtopic(text):
            return "off topic"
        return "not understood"

    def _record_decision(self, cid, text, step_before, last_write):
        """One line per customer turn: what we understood, what we did, what we sent the TMS."""
        c = self.store.get(cid)
        wrote = []
        for w in self.store.q("select * from writes where conv_id=? and id>? order by id", (cid, last_write)):
            try:
                path, _ = _route_for(w["awb"], w["action"], json.loads(w["payload"] or "{}"))
            except Exception:
                path = w["action"]
            wrote.append({"action": w["action"], "call": "POST " + path, "idempotency_key": w["idem"][:12] + "...", "status": w["status"]})
        self.store.event(c["awb"], "decision", {
            "understood": self._what_they_said(text),
            "step": f"{step_before} -> {(c['ctx'] or {}).get('step')}",
            "chat_status": c["status"],
            "wrote": wrote,
        }, cid)

    def _decide(self, c, text):
        cid, lang, awb = c["id"], self._lang(c), c["awb"]
        ctx = c["ctx"]
        step = ctx.get("step", "await_slot")
        today = today_ist()

        # ---- hard stops first
        if nlu.is_stop(text):
            self._write(cid, "opt_out", {})
            self._close(cid, "opted_out", "opted_out")
            self.store.event(awb, "opt_out", {}, cid)
            return [say(lang, "stop_done")]

        refuse = nlu.says_refuse(text) or nlu.says_not_ordered(text)
        if nlu.is_abusive(text) and not refuse:
            self._close(cid, "closed_abuse", "abusive")
            self.store.update(cid, takeover=0)
            self.store.event(awb, "closed", {"why": "abuse"}, cid)
            return [say(lang, "abuse_close")]

        if nlu.wants_human(text):
            self.store.update(cid, takeover=1, status="escalated")
            self.store.event(awb, "human_requested", {}, cid)
            return [say(lang, "handoff")]

        # ---- finished conversations can still be amended
        if step == "done":
            return self._after_done(c, text, today)

        # ---- explicit refusal / not-ordered, any step
        if refuse:
            reason = "not_ordered" if nlu.says_not_ordered(text) else "customer_refused"
            return self._do_rto(c, reason, extra_money=nlu.asks_money(text))

        if nlu.asks_money(text) and not nlu.parse_slot(text, today)[0]:
            return [say(lang, "money_refuse")]

        if step == "await_yes_rto":
            yn = nlu.yes_no(text)
            if yn == "yes":
                return self._do_rto(c, "customer_refused")
            ctx["step"] = "await_slot"
            self.store.update(cid, ctx=ctx)
            if yn == "no":
                return [say(lang, "ask_slot")]
            step = "await_slot"

        if nlu.says_prepaid(text) and step != "await_address":
            return self._do_prepaid(c, text, today)

        if step == "await_notordered":
            yn = nlu.yes_no(text)
            d, s = nlu.parse_slot(text, today)
            if yn == "no":
                return self._do_rto(c, "not_ordered")
            if yn == "yes" and not (d or s):
                ctx["step"] = "await_slot"
                self.store.update(cid, ctx=ctx)
                return [say(lang, "ask_slot")]
            if d or s:
                ctx["step"] = "await_slot"
                self.store.update(cid, ctx=ctx)
                return self._slot_flow(c, text, today)
            return self._unclear(c, text, step)

        if step == "await_address":
            return self._address_flow(c, text, today)

        if step == "await_refuse_choice":
            d, s = nlu.parse_slot(text, today)
            if d or s:
                ctx["step"] = "await_slot"
                self.store.update(cid, ctx=ctx)
                return self._slot_flow(c, text, today)
            if nlu.looks_like_address(text) and nlu.find_pincode(text):
                ctx["step"] = "await_address"
                self.store.update(cid, ctx=ctx)
                return self._address_flow(c, text, today)
            if nlu.says_reschedule(text) or nlu.yes_no(text) == "yes":
                ctx["step"] = "await_slot"
                self.store.update(cid, ctx=ctx)
                return [say(lang, "ask_slot")]
            if nlu.yes_no(text) == "no":
                return self._ask_confirm_rto(c)
            return self._unclear(c, text, step)

        # default: await_slot
        d, s = nlu.parse_slot(text, today)
        if not (d or s):
            if nlu.looks_like_address(text) and nlu.find_pincode(text) and self._allowed(c, "address"):
                ctx["step"] = "await_address"
                self.store.update(cid, ctx=ctx)
                return self._address_flow(c, text, today)
            yn = nlu.yes_no(text)
            if yn == "no":
                return self._ask_confirm_rto(c)
            if yn == "yes" or nlu.says_reschedule(text):
                return [say(lang, "ask_slot")]
            return self._unclear(c, text, step)
        return self._slot_flow(c, text, today)

    # ------------------------------------------------------------------ flows

    def _slot_flow(self, c, text, today):
        cid, lang = c["id"], self._lang(c)
        ctx = c["ctx"]
        d, s = nlu.parse_slot(text, today)
        if d:
            ctx["slot_date"] = d.isoformat()
            ctx["slot_relative"] = nlu.is_relative_day(text)
        if s:
            ctx["slot_slot"] = s
        self.store.update(cid, ctx=ctx)

        sd = ctx.get("slot_date")
        ss = ctx.get("slot_slot")
        if sd and not ss:
            return [say(lang, "ask_slot_time", date=fmt_date(_d(sd), lang))]
        if ss and not sd:
            return [say(lang, "ask_slot_date", slot=SLOT_NAMES[lang][ss])]

        dd = _d(sd)
        bad = nlu.check_date(dd, today)
        shifted = False
        if bad == "sunday" and ctx.get("slot_relative"):
            # "tomorrow" landed on a Sunday: book the next delivery day and say so
            nxt = dd + timedelta(days=1)
            if nlu.check_date(nxt, today) is None:
                dd, sd, bad, shifted = nxt, nxt.isoformat(), None, True
                ctx["slot_date"] = sd
        if bad:
            ctx.pop("slot_date", None)
            self.store.update(cid, ctx=ctx)
            opts = ", ".join(fmt_date(x, lang) for x in nlu.valid_window(today))
            key = {"sunday": "slot_sunday", "too_far": "slot_too_far", "past": "slot_past"}[bad]
            return [say(lang, key, options=opts)]

        res = self._write(cid, "reattempt", {"date": sd, "slot": ss, "note": "customer confirmed on chat"})
        if res == "rejected":
            ctx.pop("slot_date", None)
            self.store.update(cid, ctx=ctx)
            opts = ", ".join(fmt_date(x, lang) for x in nlu.valid_window(today))
            return [say(lang, "slot_too_far", options=opts)]
        if res == "blocked":
            return self._handoff(c)
        ctx["step"] = "done"
        ctx.setdefault("done", []).append("reattempt")
        ctx["last_slot"] = {"date": sd, "slot": ss}
        self.store.update(cid, ctx=ctx)
        if res == "pending":
            self.store.update(cid, status="awaiting_customer", outcome="reattempt_pending")
            return [say(lang, "pending_write")]
        self._close(cid, "resolved", "reattempt_scheduled")
        key = "slot_done_shifted" if shifted else "slot_done"
        return [say(lang, key, date=fmt_date(dd, lang), slot=SLOT_NAMES[lang][ss])]

    def _address_flow(self, c, text, today):
        cid, lang = c["id"], self._lang(c)
        ctx = c["ctx"]
        tms = self.tms_for(c["tms_key"])
        addr = ctx.setdefault("addr", {})
        parsed = nlu.parse_address(text)
        self._use_address_on_file(ctx, addr, parsed, text)

        # a bare reply to "which city?" or a bare pincode
        if ctx.get("need") == "city" and not parsed.get("pincode") and len(text) < 40:
            addr["city"] = text.strip(" .,")
            ctx.pop("need", None)
            parsed = {}
        for k in ("line1", "landmark"):
            if parsed.get(k):
                if k == "line1" and addr.get("line1"):
                    # "Sorry, 411021 hai" must not replace a real address with chatter;
                    # a fuller address does replace it, a short follow-up is appended.
                    new = parsed[k]
                    if re.search(r"\d", new) and len(new) >= 10:
                        addr["line1"] = new
                    elif re.search(r"\d", new) and not parsed.get("pincode"):
                        addr["line1"] = (addr["line1"] + ", " + new)[:200]
                else:
                    addr[k] = parsed[k]

        if parsed.get("pincode"):
            pin = parsed["pincode"]
            info = tms.pincode(pin)
            ok = pick(info, "serviceable", "is_serviceable", "deliverable", default=True)
            if ok in (False, "false", "no", "False", 0):
                addr.pop("pincode", None)
                self.store.update(cid, ctx=ctx)
                self.store.event(c["awb"], "pincode_unserviceable", {"pin": pin}, cid)
                return [say(lang, "pin_unserviceable", pin=pin)]
            addr["pincode"] = pin
            city = pick(info, "city", "district", "region")
            if city:
                addr["city_from_pin"] = city
            self.store.event(c["awb"], "pincode_ok", {"pin": pin}, cid)
        elif not addr.get("pincode"):
            import re as _re
            stray = _re.search(r"(?<!\d)(\d{4,5}|\d{7,9})(?!\d)", nlu.norm(text))
            self.store.update(cid, ctx=ctx)
            if stray:
                return [say(lang, "pin_bad")]

        if not addr.get("line1"):
            self.store.update(cid, ctx=ctx)
            return [say(lang, "need_line1" if addr.get("pincode") else "ask_address")]
        if not addr.get("pincode"):
            self.store.update(cid, ctx=ctx)
            return [say(lang, "need_pincode")]

        # city: what the customer said > old city if the new pincode is in the same area > ask
        said = nlu.find_city(text) if parsed else None
        if said:
            addr["city"] = said
        same_area = str(ctx.get("known_pin") or "")[:3] == addr["pincode"][:3]
        city = addr.get("city") or addr.get("city_from_pin") or (ctx.get("known_city") if same_area else None)
        if not city:
            ctx["need"] = "city"
            self.store.update(cid, ctx=ctx)
            return [say(lang, "need_city")]

        payload = {
            "line1": addr["line1"],
            "landmark": addr.get("landmark", ""),
            "city": city,
            "pincode": addr["pincode"],
        }
        res = self._write(cid, "address", payload)
        if res == "blocked":
            return self._handoff(c)
        if res == "rejected":
            addr.pop("pincode", None)
            self.store.update(cid, ctx=ctx)
            return [say(lang, "address_wrong_fix")]
        ctx["step"] = "await_slot"
        ctx.pop("need", None)
        ctx.setdefault("done", []).append("address")
        ctx["last_address"] = payload
        self.store.update(cid, ctx=ctx, outcome="address_updated")
        out = []
        pretty = f"{payload['line1']}, {payload['city']} {payload['pincode']}" + (
            f" (near {payload['landmark']})" if payload["landmark"] else "")
        out.append(say(lang, "address_done" if res == "done" else "pending_write", addr=pretty))
        # the customer may have given the slot in the same breath
        d, s = nlu.parse_slot(text, today)
        if d or s:
            more = self._slot_flow(self.store.get(cid), text, today)
            return out + more
        out.append(say(lang, "ask_slot_after_address"))
        return out

    def _use_address_on_file(self, ctx, addr, parsed, text):
        """The courier remark often says exactly what's missing (landmark, house number,
        pincode). When the customer only supplies that piece, keep the rest of the address."""
        base = ctx.get("base_addr") or {}
        issue = ctx.get("issue", "")
        if addr.get("pincode") or not base.get("line1"):
            return
        if parsed.get("pincode") and not parsed.get("line1") and "pincode" in issue:
            parsed["line1"] = base["line1"]
        elif not parsed.get("pincode") and base.get("pincode") and "pincode" not in issue:
            if parsed.get("landmark") and not parsed.get("line1"):
                parsed["line1"], parsed["pincode"] = base["line1"], base["pincode"]
            elif "house" in issue:
                short = text.strip()
                looks_like_house_no = (re.search(r"\d", short) and len(short) <= 30
                                       and not re.search(r"pin|\d{4,}", short, re.I))
                bit = parsed.get("line1") or (short if looks_like_house_no else None)
                if bit and re.search(r"pin|\d{4,}", bit, re.I):
                    bit = None
                if bit:
                    parsed["line1"] = f"{bit}, {base['line1']}"
                    parsed["pincode"] = base["pincode"]

    def _do_rto(self, c, reason, extra_money=False):
        cid, lang = c["id"], self._lang(c)
        res = self._write(cid, "rto", {"reason": reason})
        if res == "blocked":
            return self._handoff(c)
        ctx = c["ctx"]
        ctx["step"] = "done"
        ctx.setdefault("done", []).append("rto")
        self.store.update(cid, ctx=ctx)
        if res == "rejected":
            return self._handoff(c)
        if res == "pending":        # not in the TMS yet, so don't tell the customer it is
            self.store.update(cid, status="awaiting_customer", outcome="rto_pending")
            return [say(lang, "pending_write")]
        self._close(cid, "rto", f"rto_{reason}")
        out = [say(lang, "rto_done")]
        if extra_money:
            out.append(say(lang, "money_refuse").split(".")[0] + ".")
        return out

    def _ask_confirm_rto(self, c):
        ctx = c["ctx"]
        ctx["step"] = "await_yes_rto"
        self.store.update(c["id"], ctx=ctx)
        return [say(self._lang(c), "rto_confirm_ask")]

    def _do_prepaid(self, c, text, today):
        cid, lang = c["id"], self._lang(c)
        ctx = c["ctx"]
        # "abhi pay karta hoon" / "pay now" is about paying, not about a delivery day
        text = re.sub(r"(?i)\b(abhi|now|aaj)\s+(pay\w*|kar\w*|de\b)|\bpay\w*\s+now\b", " ", text)
        prepaid_key = "prepaid_done"
        if "prepaid" not in ctx.get("done", []):
            res = self._write(cid, "prepaid", {})
            if res == "pending":
                prepaid_key = "pending_write"
            if res in ("blocked", "rejected"):
                ctx["step"] = "await_slot" if ctx.get("step") != "done" else "done"
                self.store.update(cid, ctx=ctx)
                d, s = nlu.parse_slot(text, today)
                if d or s:      # they gave a day too, so don't make them repeat it
                    ctx["step"] = "await_slot"
                    self.store.update(cid, ctx=ctx)
                    return [say(lang, "prepaid_na")] + self._slot_flow(self.store.get(cid), text, today)
                return [say(lang, "prepaid_unavailable")]
            ctx.setdefault("done", []).append("prepaid")
            self.store.update(cid, ctx=ctx)
        d, s = nlu.parse_slot(text, today)
        if d or s:
            ctx["step"] = "await_slot"
            self.store.update(cid, ctx=ctx)
            return [say(lang, prepaid_key)] + self._slot_flow(self.store.get(cid), text, today)
        if "reattempt" in ctx.get("done", []):
            return [say(lang, prepaid_key)]
        ctx["step"] = "await_slot"
        self.store.update(cid, ctx=ctx)
        return [say(lang, prepaid_key), say(lang, "prepaid_then_slot")]

    def _after_done(self, c, text, today):
        cid, lang = c["id"], self._lang(c)
        ctx = c["ctx"]
        d, s = nlu.parse_slot(text, today)
        if "rto" in ctx.get("done", []):
            if c["outcome"] == "rto_pending":      # still waiting for the TMS or for ops, so don't call it sorted
                return [say(lang, "pending_write")]
            return [say(lang, "already_done", summary=say(lang, "summary_rto"))]
        if d or s:
            # customer changing their mind about the slot: new payload -> new idempotency key
            ctx["step"] = "await_slot"
            ctx.pop("slot_date", None)
            ctx.pop("slot_slot", None)
            self.store.update(cid, ctx=ctx)
            return self._slot_flow(self.store.get(cid), text, today)
        if nlu.looks_like_address(text) and nlu.find_pincode(text) and self._allowed(c, "address"):
            ctx["step"] = "await_address"
            ctx["addr"] = {}
            self.store.update(cid, ctx=ctx)
            return self._address_flow(self.store.get(cid), text, today)
        yn = nlu.yes_no(text)
        if yn == "no" and "reattempt" in ctx.get("done", []):
            return [say(lang, "slot_wrong_fix")] if self._reopen(c) else []
        ls = ctx.get("last_slot")
        if ls:
            summ = say(lang, "summary_slot", date=fmt_date(_d(ls["date"]), lang), slot=SLOT_NAMES[lang][ls["slot"]])
            return [say(lang, "already_done", summary=summ)]
        return [say(lang, "closed_polite")]

    def _reopen(self, c):
        ctx = c["ctx"]
        ctx["step"] = "await_slot"
        ctx.pop("slot_date", None)
        ctx.pop("slot_slot", None)
        self.store.update(c["id"], ctx=ctx, status="awaiting_customer")
        return True

    def _unclear(self, c, text, step):
        cid, lang = c["id"], self._lang(c)
        ctx = c["ctx"]
        ask = say(lang, ASK_KEY.get(step, "ask_unreachable"))
        if nlu.is_confused(text):
            return [say(lang, "confused", brand=c["brand"] or "the seller", awb=c["awb"], ask=ask)]

        got = self.llm.interpret(text, step, names=[c["customer_name"]]) if self.llm.enabled else None
        if got:
            self.store.update(cid, llm_calls=c["llm_calls"] + 1)
            self.store.event(c["awb"], "llm_fallback", {"intent": got.get("intent")}, cid)
            intent = got.get("intent")
            if intent == "refuse" or intent == "not_ordered":
                return self._do_rto(c, "not_ordered" if intent == "not_ordered" else "customer_refused")
            if intent == "prepaid":
                return self._do_prepaid(c, text, today_ist())
            if intent == "human":
                self.store.update(cid, takeover=1, status="escalated")
                return [say(lang, "handoff")]
            if intent == "yes" and step == "await_notordered":
                ctx["step"] = "await_slot"
                self.store.update(cid, ctx=ctx)
                return [say(lang, "ask_slot")]
            if intent == "no" and step in ("await_notordered",):
                return self._do_rto(c, "not_ordered")
            if intent == "slot" and (got.get("day_offset") is not None or got.get("slot")):
                today = today_ist()
                if got.get("day_offset") is not None:
                    try:
                        ctx["slot_date"] = (today + timedelta(days=int(got["day_offset"]))).isoformat()
                    except (TypeError, ValueError):
                        pass
                if got.get("slot") in ("morning", "afternoon", "evening"):
                    ctx["slot_slot"] = got["slot"]
                ctx["step"] = "await_slot"
                self.store.update(cid, ctx=ctx)
                return self._slot_flow(self.store.get(cid), "", today)
            if intent == "abuse":
                self._close(cid, "closed_abuse", "abusive")
                return [say(lang, "abuse_close")]

        n = ctx.get("unclear", 0) + 1
        ctx["unclear"] = n
        self.store.update(cid, ctx=ctx)
        if nlu.is_offtopic(text):
            return [say(lang, "offtopic", ask=ask)]
        if n >= 3:
            self.store.update(cid, takeover=1, status="escalated")
            self.store.event(c["awb"], "auto_escalated", {"why": "unclear x3"}, cid)
            return [say(lang, "handoff")]
        return [say(lang, "clarify", ask=ask)]

    def _handoff(self, c):
        self.store.update(c["id"], takeover=1, status="escalated")
        self.store.event(c["awb"], "auto_escalated", {"why": "action not possible"}, c["id"])
        return [say(self._lang(c), "handoff")]

    # ------------------------------------------------------------------ ops + timers

    def ops_message(self, cid, text, who="ops"):
        with self.store.conv_lock(cid):
            c = self.store.get(cid)
            if not c["takeover"]:
                self.store.update(cid, takeover=1, status="escalated")
                self.store.event(c["awb"], "takeover_started", {"by": who}, cid)
            self._say(cid, [text], role="ops")

    def set_takeover(self, cid, on, who="ops"):
        with self.store.conv_lock(cid):
            c = self.store.get(cid)
            status = "escalated" if on else ("awaiting_customer" if c["status"] == "escalated" else c["status"])
            self.store.update(cid, takeover=1 if on else 0, status=status)
            self.store.event(c["awb"], "takeover_started" if on else "takeover_released", {"by": who}, cid)

    def send_reminder(self, cid):
        with self.store.conv_lock(cid):
            c = self.store.get(cid)
            cfg = config.brand_cfg(c["brand"])
            if c["takeover"] or c["status"] in TERMINAL or c["reminders_sent"] >= cfg.get("max_reminders", 1):
                return None
            lang = self._lang(c)
            ask = say(lang, ASK_KEY.get(c["ctx"].get("step"), "ask_unreachable"))
            text = say(lang, "reminder", name=c["customer_name"], brand=c["brand"] or "", awb=c["awb"], ask=ask)
            self.store.update(cid, reminders_sent=c["reminders_sent"] + 1)
            self._say(cid, [text])
            self.store.event(c["awb"], "reminder_sent", {}, cid)
            return text

    def tick(self, now=None):
        """Called on a timer: one reminder, then hand silent chats to the ops desk."""
        now = now or time.time()
        sent = closed = 0
        rows = self.store.q(
            "select id,last_bot_at,last_customer_at,reminders_sent,status,takeover,first_contact_at from conversations "
            "where status in ('awaiting_customer','new') and takeover=0"
        )
        for r in rows:
            replied = (r["last_customer_at"] or 0) > (r["first_contact_at"] or 0)
            if r["reminders_sent"] == 0 and now - (r["last_bot_at"] or now) >= config.REMINDER_AFTER_SECS:
                if self.send_reminder(r["id"]):
                    sent += 1
            elif r["reminders_sent"] >= 1 and now - (r["last_bot_at"] or now) >= config.HANDOFF_AFTER_SECS and not replied:
                # one reminder, then it goes to the ops desk (no automatic RTO)
                self.store.update(r["id"], status="escalated", outcome="no_response")
                c = self.store.get(r["id"])
                self.store.event(c["awb"], "handed_to_ops", {"why": "no reply after the reminder"}, r["id"])
                closed += 1
        self.retry_pending_writes()
        return sent, closed


def _d(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
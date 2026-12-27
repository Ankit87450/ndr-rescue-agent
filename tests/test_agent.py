from datetime import datetime, timedelta

from app.agent import IST


def tomorrow_ok():
    d = datetime.now(IST).date() + timedelta(days=1)
    return d


def start(e, reason, lang="en", remark=None):
    awb = e.new_ndr(reason, lang, remark=remark)
    cid, msgs = e.agent.start(awb, e.key, force=True)
    return awb, cid, msgs


def types(e, awb):
    return [x["event"].lower() for x in e.ship(awb)["timeline"] if x["event"] != "DELIVERY_FAILED"]


def next_working_day():
    d = datetime.now(IST).date() + timedelta(days=1)
    while d.weekday() == 6:
        d += timedelta(days=1)
    return d




def test_reschedule_en(env):
    awb, cid, msgs = start(env, "CUSTOMER_NOT_REACHABLE")
    assert "AWB" in msgs[0]
    d = next_working_day()
    delta = (d - datetime.now(IST).date()).days
    word = "tomorrow" if delta == 1 else d.strftime("%d/%m")
    r = env.agent.on_customer(cid, f"{word} evening please")
    assert types(env, awb) == ["reattempt_scheduled"]
    assert env.ship(awb)["next_attempt"]["slot"] == "evening"
    assert env.store.get(cid)["status"] == "resolved"
    assert "evening" in r[0]


def test_slot_in_two_steps(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE", "hinglish")
    r = env.agent.on_customer(cid, "shaam ko")
    assert types(env, awb) == []
    r = env.agent.on_customer(cid, "kal" if (datetime.now(IST).date() + timedelta(days=1)).weekday() != 6 else "parso")
    assert types(env, awb) == ["reattempt_scheduled"]


def test_sunday_is_refused_politely(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    d = datetime.now(IST).date()
    while d.weekday() != 6:
        d += timedelta(days=1)
    r = env.agent.on_customer(cid, f"{d.strftime('%A')} morning")
    assert types(env, awb) == []
    assert "Sunday" in r[0] or "Sundays" in r[0] or "Available" in r[0] or "3 days" in r[0]


def test_too_far_date(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    far = datetime.now(IST).date() + timedelta(days=9)
    r = env.agent.on_customer(cid, f"{far.day}/{far.month} morning")
    assert types(env, awb) == []


def test_wrong_address_flow(env):
    awb, cid, msgs = start(env, "ADDRESS_ISSUE")
    assert "address" in msgs[0].lower()
    r = env.agent.on_customer(cid, "Flat 4B, Rose Apartments, Baner Road, Pune 411045 near Balewadi High Street")
    assert types(env, awb) == ["address_updated"]
    assert env.ship(awb)["address"]["pincode"] == "411045"
    assert "near" in r[0].lower() or "411045" in r[0]
    d = next_working_day()
    delta = (d - datetime.now(IST).date()).days
    env.agent.on_customer(cid, ("kal" if delta == 1 else d.strftime("%d/%m")) + " subah")
    assert "reattempt_scheduled" in types(env, awb)


def test_unserviceable_pincode(env):
    awb, cid, _ = start(env, "ADDRESS_ISSUE")
    r = env.agent.on_customer(cid, "House 9, Some Street, Town 999999")
    assert types(env, awb) == []
    assert "999999" in r[0]


def test_not_ordered_rto(env):
    awb, cid, msgs = start(env, "CUSTOMER_REFUSED", remark="Customer says not ordered")
    env.agent.on_customer(cid, "maine koi order nahi kiya")
    assert types(env, awb) == ["rto_confirmed"]
    assert env.store.get(cid)["status"] == "rto"


def test_not_ordered_but_actually_did(env):
    awb, cid, _ = start(env, "CUSTOMER_REFUSED", remark="Customer says not ordered")
    env.agent.on_customer(cid, "haan mera hi hai")
    assert types(env, awb) == []
    assert env.store.get(cid)["ctx"]["step"] == "await_slot"


def test_refused_prepaid_switch(env):
    awb, cid, _ = start(env, "CUSTOMER_REFUSED")
    r = env.agent.on_customer(cid, "I'll pay by UPI, send it again")
    assert env.ship(awb)["payment_mode"].upper().startswith("PREPAID")


def test_stop_opts_out(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    r = env.agent.on_customer(cid, "STOP")
    assert types(env, awb) == ["opt_out"]
    assert env.agent.on_customer(cid, "hello?") == []


def test_abuse_closes_without_writes(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    r = env.agent.on_customer(cid, "you stupid idiot")
    assert types(env, awb) == []
    assert env.store.get(cid)["status"] == "closed_abuse"


def test_no_money_promises(env):
    awb, cid, _ = start(env, "CUSTOMER_REFUSED")
    r = env.agent.on_customer(cid, "give me a refund and a discount then")
    joined = " ".join(r).lower()
    assert "can't" in joined or "cannot" in joined
    assert "we will refund" not in joined and "you will get a refund" not in joined


def test_hindi_and_tamil_script_replies(env):
    awb, cid, msgs = start(env, "CUSTOMER_NOT_REACHABLE", "hi")
    assert any("\u0900" <= ch <= "\u097f" for ch in msgs[0])
    awb2, cid2, m2 = start(env, "CUSTOMER_NOT_REACHABLE", "ta")
    assert any("\u0b80" <= ch <= "\u0bff" for ch in m2[0])
    r = env.agent.on_customer(cid2, "நாளை மாலை" if (datetime.now(IST).date() + timedelta(days=1)).weekday() != 6 else "நாளை மறுநாள் மாலை")
    assert "reattempt_scheduled" in types(env, awb2)


def test_human_takeover_silences_agent(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    env.agent.set_takeover(cid, True)
    assert env.agent.on_customer(cid, "kal shaam") == []
    assert types(env, awb) == []
    env.agent.ops_message(cid, "Hi, this is Ravi from ops")
    assert env.store.messages(cid)[-1]["role"] == "ops"


def test_reminder_once(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    assert env.agent.send_reminder(cid)
    assert env.agent.send_reminder(cid) is None


def test_repeat_message_no_double_reschedule(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    d = next_working_day()
    delta = (d - datetime.now(IST).date()).days
    msg = ("tomorrow" if delta == 1 else d.strftime("%d/%m")) + " morning"
    env.agent.on_customer(cid, msg)
    env.agent.on_customer(cid, msg)
    assert types(env, awb).count("reattempt_scheduled") == 1
    assert env.ship(awb).get("dup_reschedules", 0) == 0


def test_survives_flaky_tms_and_lost_responses(env):
    env.server.FAIL_RATE = 0.3
    env.server.LOSE_RATE = 0.4
    d = next_working_day()
    delta = (d - datetime.now(IST).date()).days
    msg = ("tomorrow" if delta == 1 else d.strftime("%d/%m")) + " afternoon"
    for _ in range(8):
        awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
        env.agent.on_customer(cid, msg)
        for _ in range(40):                 # what the background loop does when a write is left queued
            if not env.store.pending_writes():
                break
            env.agent.retry_pending_writes()
        assert types(env, awb).count("reattempt_scheduled") == 1, awb
        assert env.ship(awb).get("dup_reschedules", 0) == 0


def test_pii_masking():
    from app.pii import mask
    out = mask("call 9876543210 or a@b.com pin 411045 for Rahul Sharma", names=["Rahul Sharma"])
    assert "9876543210" not in out and "a@b.com" not in out and "411045" not in out and "Rahul" not in out


def test_cod_not_ready_offers_prepaid(env):
    awb, cid, msgs = start(env, "COD_NOT_READY")
    assert "prepaid" in msgs[0].lower()
    env.agent.on_customer(cid, "I'll pay online")
    assert env.ship(awb)["payment_mode"].upper().startswith("PREPAID")


def test_future_delivery_asks_for_slot(env):
    awb, cid, msgs = start(env, "FUTURE_DELIVERY_REQUESTED")
    assert "later" in msgs[0].lower()


def test_landmark_only_keeps_address_on_file(env):
    awb, cid, _ = start(env, "ADDRESS_ISSUE", remark="Could not locate, landmark needed")
    env.agent.on_customer(cid, "near Shiv Mandir")
    a = env.ship(awb)["address"]
    assert a["line1"] == "108, Civil Lines" and a["pincode"] == "411001" and "Shiv Mandir" in a["landmark"]


def test_house_number_only(env):
    awb, cid, _ = start(env, "ADDRESS_ISSUE", remark="Address incomplete, house number missing")
    env.agent.on_customer(cid, "Flat 12B")
    assert env.ship(awb)["address"]["line1"].startswith("Flat 12B")


def test_pincode_mismatch_fix(env):
    awb, cid, _ = start(env, "ADDRESS_ISSUE", remark="Pincode mismatch")
    env.agent.on_customer(cid, "pincode is 411045")
    a = env.ship(awb)["address"]
    assert a["pincode"] == "411045" and a["line1"] == "108, Civil Lines"


def test_readback_checks_are_not_fooled():
    from app.tms import evidence_in
    sh = {"opted_out": False, "payment_mode": "COD", "status": "NDR", "timeline": [], "address": {}}
    assert not evidence_in(sh, "opt_out", {}) and not evidence_in(sh, "prepaid", {}) and not evidence_in(sh, "rto", {})
    assert evidence_in({**sh, "opted_out": True}, "opt_out", {})


def test_relative_day_on_sunday_books_monday(env, monkeypatch):
    from datetime import date
    import app.agent as agent_mod
    sat = date(2030, 1, 5)                       # a Saturday
    monkeypatch.setattr(agent_mod, "today_ist", lambda: sat)
    monkeypatch.setattr(env.server, "today", lambda: sat)
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    r = env.agent.on_customer(cid, "tomorrow evening")
    assert env.ship(awb)["next_attempt"] == {"date": "2030-01-07", "slot": "evening"}
    assert "Sunday" in r[0]


def test_named_sunday_is_still_a_question(env, monkeypatch):
    from datetime import date
    import app.agent as agent_mod
    sat = date(2030, 1, 5)
    monkeypatch.setattr(agent_mod, "today_ist", lambda: sat)
    monkeypatch.setattr(env.server, "today", lambda: sat)
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    env.agent.on_customer(cid, "sunday evening")
    assert env.ship(awb)["next_attempt"] is None


def test_dates_use_local_month_names():
    from datetime import date
    from app.templates import fmt_date
    d = date(2026, 12, 28)
    assert "दिसंबर" in fmt_date(d, "hi")
    assert "டிசம்பர்" in fmt_date(d, "ta")
    assert "Dec" in fmt_date(d, "en") and "Dec" in fmt_date(d, "hinglish")


def test_metrics_split_costs(env):
    from app import metrics
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    env.agent.on_customer(cid, "kal shaam ko aa jana")
    m = metrics.compute(env.store)
    assert m["msgs_sent"] >= 2
    assert abs(m["wa_spend_rs"] + m["llm_spend_rs"] - m["spend_rs"]) < 0.02
    assert "unreachable" in m["by_reason"] and "spend_rs" in m["by_reason"]["unreachable"]


def test_each_customer_turn_leaves_a_decision_record(env):
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    env.agent.on_customer(cid, "monday morning")
    ev = [e for e in env.store.timeline(awb) if e["kind"] == "decision"]
    assert len(ev) == 1
    d = ev[0]["detail"]
    assert "day" in d["understood"]
    assert d["wrote"] and d["wrote"][0]["call"].endswith("/reattempt")
    assert "monday" not in str(d).lower()      # the customer's words are not copied into the record


def test_every_demo_script_ends_where_it_says(env):
    import json
    from pathlib import Path
    scripts = json.loads((Path(__file__).parent.parent / "evals" / "demo_scripts.json").read_text(encoding="utf-8"))
    for sc in scripts:
        awb, cid, _ = start(env, sc["reason_code"])
        for t in sc["turns"]:
            env.agent.on_customer(cid, t)
        got = env.store.get(cid)["status"]
        assert got == sc["expect"], f"{sc['id']}: {got}"


def test_digest_reads_like_a_summary(env):
    from app import metrics
    assert "No shipments" in metrics.digest(env.store)
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    env.agent.on_customer(cid, "monday morning")
    text = metrics.digest(env.store)
    assert "Rescued 1" in text and "per rescued" in text


def test_abhi_pay_is_not_a_delivery_day(env):
    awb, cid, _ = start(env, "COD_NOT_READY", lang="hinglish")
    env.agent.on_customer(cid, "UPI link bhej do, abhi pay karta hoon")
    assert env.ship(awb)["payment_mode"].upper().startswith("PREPAID")
    assert env.ship(awb)["next_attempt"] is None          # still asking which day
    assert env.store.get(cid)["status"] == "awaiting_customer"


def test_triage_puts_valuable_and_older_failures_first():
    import time
    from app import triage
    now = time.time()
    iso = lambda hours_ago: datetime.fromtimestamp(now - hours_ago * 3600, IST).isoformat()
    cheap_new = {"awb": "A", "cod_amount": 399, "attempted_at": iso(0.1), "attempt_no": 1, "reason_code": "CUSTOMER_NOT_REACHABLE"}
    pricey_old = {"awb": "B", "cod_amount": 1299, "attempted_at": iso(6), "attempt_no": 2, "reason_code": "CUSTOMER_NOT_REACHABLE"}
    refused = {"awb": "C", "cod_amount": 399, "attempted_at": iso(0.1), "attempt_no": 1, "reason_code": "CUSTOMER_REFUSED"}
    got = [e["awb"] for e in triage.order([cheap_new, refused, pricey_old], now)]
    assert got == ["B", "A", "C"]


def test_first_message_speed_is_measured(env):
    from app import metrics
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    m = metrics.compute(env.store)
    assert m["within_30m_pct"] == 100.0 and m["backlog_contacted"] == 0


def test_read_back_recognises_the_real_prepaid_pending_state():
    from app.tms import evidence_in
    real = {"payment_mode": "PREPAID_PENDING", "timeline": [{"at": "x", "event": "PAYMENT_LINK_SENT", "detail": "https://pay.example/1"}]}
    assert evidence_in(real, "prepaid", {})
    assert not evidence_in({"payment_mode": "COD", "timeline": []}, "prepaid", {})


def test_proof_page_runs_the_failure_demo(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "proof.db"))
    from fastapi.testclient import TestClient
    from app import main

    c = TestClient(main.app)
    assert c.get("/proof").status_code == 200
    r = c.post("/api/proof/run", json={"n": 5, "fail": 0.3, "lose": 0.5})
    assert r.status_code == 200
    d = r.json()
    assert d["agent"]["once"] == 5 and d["agent"]["double"] == 0
    assert d["told_booked_wrongly"] == 0


def test_ledger_lists_writes_and_how_they_were_confirmed(env):
    from app import metrics
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    d = next_working_day()
    delta = (d - datetime.now(IST).date()).days
    word = "tomorrow" if delta == 1 else d.strftime("%d/%m")
    env.agent.on_customer(cid, f"{word} evening")
    lg = metrics.ledger(env.store)
    assert lg["summary"]["total"] == 1 and lg["summary"]["done"] == 1
    w = lg["items"][0]
    assert w["awb"] == awb and w["action"] == "reattempt" and w["status"] == "done"
    assert w["call"].endswith("/reattempt") and len(w["idem"]) == 12 and w["via"] == "tms reply"


def test_ledger_marks_readback_confirmations(env, monkeypatch):
    import httpx
    from fastapi import HTTPException
    from app import metrics
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    d = next_working_day()
    # the change reaches the TMS, but every answer after that is a 500 (a lost reply, then an outage)
    httpx.post(f"{env.base}/v1/shipments/{awb}/reattempt", headers={"Authorization": f"Bearer {env.key}"},
               json={"date": d.isoformat(), "slot": "evening", "note": ""}).raise_for_status()
    real_write = env.server.do_write

    def outage(*a, **k):
        raise HTTPException(500, "write endpoint down")      # reads still work, so the read-back can see the change
    monkeypatch.setattr(env.server, "do_write", outage)
    delta = (d - datetime.now(IST).date()).days
    word = "tomorrow" if delta == 1 else d.strftime("%d/%m")
    env.agent.on_customer(cid, f"{word} evening")
    monkeypatch.setattr(env.server, "do_write", real_write)
    lg = metrics.ledger(env.store)
    assert lg["summary"]["done"] == 1 and lg["summary"]["confirmed_by_readback"] == 1
    assert lg["items"][0]["via"] == "read-back"
    assert types(env, awb) == ["reattempt_scheduled"]


def test_old_database_without_via_column_still_opens(tmp_path):
    import sqlite3
    from app.store import Store
    p = str(tmp_path / "old.db")
    c = sqlite3.connect(p)
    c.execute("create table writes (id integer primary key autoincrement, conv_id text, awb text not null, action text not null, payload text, idem text not null unique, status text default 'pending', attempts integer default 0, last_error text, created_at real, done_at real)")
    c.commit(); c.close()
    st = Store(p)
    assert st.q("select via from writes") == []


def test_saved_case_replays_to_the_same_ending(env):
    from app import testcase
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    d = next_working_day()
    delta = (d - datetime.now(IST).date()).days
    word = "tomorrow" if delta == 1 else d.strftime("%d/%m")
    env.agent.on_customer(cid, f"{word} evening, my number is 9876543210 and email is ravi@example.com")
    case = testcase.build(env.store, cid)
    assert case["reason_code"] == "CUSTOMER_NOT_REACHABLE" and case["expect"] == "resolved"
    assert "9876543210" not in case["turns"][0] and "ravi@example.com" not in case["turns"][0]
    # the saved case, played on a fresh shipment, ends where the original did
    awb2, cid2, _ = start(env, case["reason_code"], case["language"])
    for t in case["turns"]:
        env.agent.on_customer(cid2, t)
    assert env.store.get(cid2)["status"] == case["expect"]
    assert types(env, awb2) == ["reattempt_scheduled"]


def test_saved_case_needs_a_customer_message(env):
    from app import testcase
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    assert testcase.build(env.store, cid)["turns"] == []
    assert testcase.build(env.store, "nope") is None


def test_house_number_is_not_a_time(env):
    # "Flat 12" contains "at 12"; it must not be read as a 12 o'clock delivery slot
    awb, cid, _ = start(env, "ADDRESS_ISSUE", remark="Address incomplete, house number missing")
    r = env.agent.on_customer(cid, "Flat 12, Green Park, near Axis bank, Pune 411021")
    assert "Got it" not in " ".join(r)          # no slot was chosen by the customer
    assert "Which day and time" in r[-1]


def test_delivery_words_stay_out_of_the_address(env):
    awb, cid, _ = start(env, "ADDRESS_ISSUE", remark="Address incomplete, house number missing")
    env.agent.on_customer(cid, "House 7, Rose Lane, Pune 411021, tomorrow evening")
    line1 = env.ship(awb)["address"]["line1"].lower()
    assert "tomorrow" not in line1 and "evening" not in line1 and "house 7" in line1
    assert "reattempt_scheduled" in types(env, awb)


# ---- approval mode: ops approves before a write reaches the TMS

def test_nothing_is_held_back_by_default(env):
    awb, cid, _ = start(env, "CUSTOMER_REFUSED", remark="Customer says not ordered")
    env.agent.on_customer(cid, "maine koi order nahi kiya")
    assert env.store.q("select status from writes")[0]["status"] == "done"


def test_rto_waits_for_approval_then_goes_through(env, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "APPROVE_ACTIONS", ["rto"])
    awb, cid, _ = start(env, "CUSTOMER_REFUSED", remark="Customer says not ordered")
    r = env.agent.on_customer(cid, "maine koi order nahi kiya")
    assert types(env, awb) == []                                   # nothing reached the TMS
    assert env.store.get(cid)["status"] != "rto"                    # and the chat isn't closed
    from app.templates import say
    assert r == [say(env.store.get(cid)["lang"], "pending_write")]                  # the customer is told it is being confirmed, not done
    held = env.store.writes_awaiting_approval()
    assert len(held) == 1 and held[0]["action"] == "rto"
    # saying it again must not sneak the write through, and must not be called "already sorted"
    again = env.agent.on_customer(cid, "haan bilkul, wapas bhej do")
    assert types(env, awb) == [] and again == [say(env.store.get(cid)["lang"], "pending_write")]
    # ops approves
    assert env.agent.decide_write(held[0]["id"], True) == "done"
    assert types(env, awb) == ["rto_confirmed"]
    assert env.store.get(cid)["status"] == "rto"
    assert env.store.messages(cid)[-1]["role"] == "bot"             # the customer hears that it is done
    assert env.agent.decide_write(held[0]["id"], True) is None      # a second click does nothing


def test_rejected_write_never_reaches_the_tms(env, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "APPROVE_ACTIONS", ["rto"])
    awb, cid, _ = start(env, "CUSTOMER_REFUSED", remark="Customer says not ordered")
    env.agent.on_customer(cid, "maine koi order nahi kiya")
    wid = env.store.writes_awaiting_approval()[0]["id"]
    assert env.agent.decide_write(wid, False) == "rejected"
    c = env.store.get(cid)
    assert types(env, awb) == [] and c["takeover"] == 1 and c["status"] == "escalated"
    n = len(env.store.messages(cid))
    env.agent.on_customer(cid, "hello?")
    assert len(env.store.messages(cid)) == n + 1                    # only the customer's line; the agent stays quiet


def test_brand_setting_holds_a_reschedule(env, monkeypatch):
    from app import config
    monkeypatch.setitem(config.BRANDS, "boAt", {"approve_actions": ["reattempt"]})
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    d = next_working_day()
    delta = (d - datetime.now(IST).date()).days
    word = "tomorrow" if delta == 1 else d.strftime("%d/%m")
    env.agent.on_customer(cid, f"{word} evening")
    assert types(env, awb) == []
    wid = env.store.writes_awaiting_approval()[0]["id"]
    assert env.agent.decide_write(wid, True) == "done"
    assert types(env, awb) == ["reattempt_scheduled"]
    assert env.store.get(cid)["status"] == "resolved"
    assert "evening" in env.store.messages(cid)[-1]["text"]


def test_opt_out_is_never_held_back(env, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "APPROVE_ACTIONS", ["opt_out", "rto", "reattempt", "address", "prepaid"])
    awb, cid, _ = start(env, "CUSTOMER_NOT_REACHABLE")
    env.agent.on_customer(cid, "STOP")
    assert env.ship(awb).get("opted_out") is True
    assert env.store.writes_awaiting_approval() == []


def test_rto_is_not_called_done_while_the_tms_is_down(env, monkeypatch):
    from fastapi import HTTPException
    awb, cid, _ = start(env, "CUSTOMER_REFUSED", remark="Customer says not ordered")
    real_write = env.server.do_write

    def outage(*a, **k):
        raise HTTPException(500, "down")
    monkeypatch.setattr(env.server, "do_write", outage)
    r = env.agent.on_customer(cid, "maine koi order nahi kiya")
    from app.templates import say
    assert env.store.get(cid)["status"] != "rto"
    assert r == [say(env.store.get(cid)["lang"], "pending_write")]
    monkeypatch.setattr(env.server, "do_write", real_write)
    env.agent.retry_pending_writes()
    assert types(env, awb) == ["rto_confirmed"] and env.store.get(cid)["status"] == "rto"
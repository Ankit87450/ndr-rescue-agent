from . import config


def _sla(contacted):
    """Share of fresh failures we messaged within 30 minutes. Backlog older than a day is counted apart."""
    from .triage import failed_at
    fresh = old = quick = 0
    for c in contacted:
        failed = failed_at(c)
        if not failed or not c["first_contact_at"]:
            continue
        mins = (c["first_contact_at"] - failed) / 60.0
        if mins > 24 * 60:
            old += 1
        else:
            fresh += 1
            quick += mins <= 30
    return {"within_30m_pct": round(100.0 * quick / fresh, 1) if fresh else None, "backlog_contacted": old}


def compute(store):
    convs = store.q("select * from conversations")
    contacted = [c for c in convs if c["first_contact_at"]]
    resolved = [c for c in contacted if c["status"] == "resolved"]
    rto = [c for c in contacted if c["status"] == "rto"]
    replied = [c for c in contacted if (c["last_customer_at"] or 0) > (c["first_contact_at"] or 0)]
    times = [c["resolved_at"] - c["first_contact_at"] for c in resolved if c["resolved_at"]]

    msgs = sum(c["msgs_out"] or 0 for c in contacted)
    llm = sum(c["llm_calls"] or 0 for c in contacted)
    spend = msgs * config.COST_PER_WA_MSG + llm * config.COST_PER_LLM_CALL

    def pct(n, d):
        return round(100.0 * n / d, 1) if d else 0.0

    by_reason = {}
    for c in contacted:
        r = by_reason.setdefault(c["reason"] or "other", {"contacted": 0, "rescued": 0})
        r["contacted"] += 1
        r["rescued"] += c["status"] == "resolved"
    for r in by_reason.values():
        r["rescued_pct"] = pct(r["rescued"], r["contacted"])

    # what each reason cost us, so the ops head can see where the money goes
    for c in contacted:
        r = by_reason[c["reason"] or "other"]
        r["spend_rs"] = r.get("spend_rs", 0) + (c["msgs_out"] or 0) * config.COST_PER_WA_MSG + (c["llm_calls"] or 0) * config.COST_PER_LLM_CALL
    for r in by_reason.values():
        r["cost_per_rescued_rs"] = round(r["spend_rs"] / r["rescued"], 2) if r["rescued"] else None
        r["spend_rs"] = round(r["spend_rs"], 2)

    by_lang = {}
    for c in contacted:
        r = by_lang.setdefault(c["lang"] or "en", {"contacted": 0, "rescued": 0})
        r["contacted"] += 1
        r["rescued"] += c["status"] == "resolved"

    pending = store.q("select count(*) n from writes where status='pending'")[0]["n"]
    awaiting = store.q("select count(*) n from writes where status='awaiting_approval'")[0]["n"]
    open_now = sum(1 for c in contacted if c["status"] in ("awaiting_customer", "new"))
    escalated = sum(1 for c in contacted if c["status"] == "escalated" or c["takeover"])

    return {
        "contacted": len(contacted),
        "replied": len(replied),
        "reply_rate_pct": pct(len(replied), len(contacted)),
        "resolved": len(resolved),
        "rescued_pct": pct(len(resolved), len(contacted)),
        "rto_confirmed": len(rto),
        "open": open_now,
        "escalated": escalated,
        "opted_out": sum(1 for c in contacted if c["status"] == "opted_out"),
        "unresponsive": sum(1 for c in contacted if c["status"] == "unresponsive"),
        "avg_time_to_resolve_min": round(sum(times) / len(times) / 60, 1) if times else None,
        "pending_writes": pending,
        "awaiting_approval": awaiting,
        "spend_rs": round(spend, 2),
        "cost_per_rescued_rs": round(spend / len(resolved), 2) if resolved else None,
        "rto_cost_avoided_rs": round(len(resolved) * config.RTO_COST_RS, 0),
        **_sla(contacted),
        "msgs_sent": msgs,
        "llm_calls": llm,
        "wa_spend_rs": round(msgs * config.COST_PER_WA_MSG, 2),
        "llm_spend_rs": round(llm * config.COST_PER_LLM_CALL, 2),
        "net_saving_rs": round(len(resolved) * config.RTO_COST_RS - spend, 0),
        "msgs_per_rescued": round(msgs / len(resolved), 1) if resolved else None,
        "by_reason": by_reason,
        "by_lang": by_lang,
    }


def digest(store):
    """A short plain-text summary an ops head can read in a minute."""
    m = compute(store)
    if not m["contacted"]:
        return "No shipments contacted yet."
    why = {r["kind"]: r["n"] for r in store.q(
        "select kind, count(*) n from events where kind in ('handed_to_ops','auto_escalated','human_requested','takeover_started') group by kind")}
    worst = None
    for name, r in m["by_reason"].items():
        if r["contacted"] >= 3 and (worst is None or r["rescued_pct"] < worst[1]):
            worst = (name, r["rescued_pct"])
    lines = [
        f"Contacted {m['contacted']} shipments; {m['replied']} replied ({m['reply_rate_pct']}%).",
        f"Rescued {m['resolved']} ({m['rescued_pct']}%), sent {m['rto_confirmed']} back as RTO on the customer's word, {m['opted_out']} opted out.",
        f"Average time to resolve: {m['avg_time_to_resolve_min']} minutes." if m["avg_time_to_resolve_min"] is not None else "No resolved shipments yet, so no time to resolve.",
        f"Spend Rs {m['spend_rs']} ({m['msgs_sent']} messages, {m['llm_calls']} model calls); "
        + (f"Rs {m['cost_per_rescued_rs']} per rescued shipment, about Rs {m['net_saving_rs']:.0f} saved against RTO costs." if m["cost_per_rescued_rs"] is not None else "nothing rescued yet."),
        f"With ops: {m['escalated']} chats ("
        + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in why.items()) + ")." if why else f"With ops: {m['escalated']} chats.",
        f"Write-backs waiting on the TMS: {m['pending_writes']}.",
    ]
    if worst:
        lines.append(f"Weakest reason so far: {worst[0].replace('_', ' ')} at {worst[1]}% rescued; read those chats first.")
    return "\n".join(lines)


def ledger(store, limit=200):
    """Every write-back we have sent to the TMS, newest first, with how it ended."""
    import json
    from .tms import _route
    rows = store.q(
        "select w.*, c.brand brand from writes w left join conversations c on c.id = w.conv_id order by w.id desc limit ?",
        (limit,),
    )
    out = []
    for w in rows:
        try:
            path, _ = _route(w["awb"], w["action"], json.loads(w["payload"] or "{}"))
            call = "POST " + path
        except Exception:
            call = w["action"]
        out.append({
            "id": w["id"], "at": w["created_at"], "awb": w["awb"], "brand": w["brand"], "action": w["action"],
            "call": call, "idem": (w["idem"] or "")[:12], "status": w["status"], "attempts": w["attempts"],
            "via": w.get("via"), "error": w["last_error"], "done_at": w["done_at"], "conv_id": w["conv_id"],
        })
    total = store.q("select status, count(*) n from writes group by status")
    by = {r["status"]: r["n"] for r in total}
    readback = store.q("select count(*) n from writes where via='read-back'")[0]["n"]
    retried = store.q("select count(*) n from writes where attempts>1")[0]["n"]
    return {
        "summary": {
            "total": sum(by.values()), "done": by.get("done", 0), "pending": by.get("pending", 0),
            "rejected": by.get("rejected", 0), "awaiting_approval": by.get("awaiting_approval", 0),
            "rejected_by_ops": by.get("rejected_by_ops", 0), "confirmed_by_readback": readback, "needed_retries": retried,
        },
        "items": out,
    }
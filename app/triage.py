"""Which NDR do we contact first?

When a backlog lands (a webhook outage, a morning batch) the first messages should go to the
shipments where a quick rescue is worth the most. The score is deliberately simple so an ops
head can read it and argue with it:

  + COD value: Rs 100 of cash on the line is worth 1 point
  + time since the failed attempt: half a point per hour, capped at 24 hours
  + attempt number: each extra failed attempt is 2 points (closer to a forced return)
  + reason: customers who just missed us or asked for later are the easiest to save
"""
from datetime import datetime, timezone

REASON_POINTS = {
    "CUSTOMER_NOT_REACHABLE": 3,
    "FUTURE_DELIVERY_REQUESTED": 3,
    "COD_NOT_READY": 2,
    "ADDRESS_ISSUE": 1,
    "CUSTOMER_REFUSED": 0,
}


def parse_time(s):
    """ISO time string -> epoch seconds, or None."""
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def score(raw, now):
    try:
        cod = float(raw.get("cod_amount") or 0)
    except (TypeError, ValueError):
        cod = 0.0
    failed = parse_time(raw.get("attempted_at"))
    hours = min(max((now - failed) / 3600.0, 0), 24) if failed else 0
    try:
        attempt = max(int(raw.get("attempt_no") or 1), 1)
    except (TypeError, ValueError):
        attempt = 1
    reason = str(raw.get("reason_code") or "").upper()
    return cod / 100.0 + hours * 0.5 + (attempt - 1) * 2 + REASON_POINTS.get(reason, 1)


def order(events, now):
    """Highest score first; ties keep the order the TMS gave us."""
    return sorted(events, key=lambda e: -score(e, now))


def failed_at(conv):
    """When the delivery failed, from a conversation row (its ctx is a dict or a JSON string)."""
    import json
    ctx = conv.get("ctx")
    if isinstance(ctx, str):
        try:
            ctx = json.loads(ctx)
        except ValueError:
            ctx = {}
    return parse_time((ctx or {}).get("failed_at"))
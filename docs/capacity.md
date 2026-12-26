# Capacity: can we reach every NDR in 30 minutes?

The brief asks for first contact within 30 minutes. The TMS allows 30 requests a minute per key,
and the client uses 28 to leave room for retries. This note works out where the limit really bites.

## What costs a TMS call

| Step | TMS calls |
|---|---|
| Read the whole open backlog | 1 per 100 NDRs (2,000 NDRs is 20 calls) |
| First message to the customer | 0 (the NDR is already in hand; the message goes out on WhatsApp, not through the TMS) |
| Reschedule, prepaid, RTO, opt-out | 1 write each |
| Address fix | 1 pincode check + 1 write |
| A retry after a 500 or a lost reply | 1 more call, same idempotency key |

In the 300-conversation replay of the pilot samples the agent made 678 TMS calls, about 2.3 per
conversation including retries (these runs were on the mock TMS, with 8% failed and 12% lost replies).

## What that means

- Opening messages are not limited by the TMS. A 2,000-NDR backlog can be read in under a minute and
  every customer messaged straight after, as fast as the messaging channel allows.
- The 28 per minute limit applies to write-backs, which only happen when customers answer.
  At about 2.3 calls per conversation, one key can finish roughly 12 conversations a minute,
  or about 700 an hour. That is more than customers reply to in any one hour.
- If the messaging channel is the slow part (for example a WhatsApp sending tier), the order matters.
  Pulled NDRs are sorted by `app/triage.py`: COD value, hours since the failed attempt,
  attempt number and reason. The most valuable, easiest-to-save shipments go out first.

## What the console shows

- "Messaged within 30 min": share of fresh failures we messaged within half an hour of the failed attempt.
- "Old backlog contacted": shipments that had already been waiting more than a day when we picked them up.
  They are counted separately so a one-off backlog does not make a healthy live stream look slow.

## What we would do beyond one key

If write-backs ever queue up: the outbox already retries in the background and never loses a write.
Next steps would be a second TMS key, or asking the vendor to raise the limit.
These figures come from runs against the mock TMS and should be re-measured against the real sandbox
when its writes are working again.
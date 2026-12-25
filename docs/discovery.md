# Discovery note: NDR rescue for Dellivery

## Problem in one paragraph
About 18% of Dellivery's cash-on-delivery orders fail first attempt. A failure that ends as an RTO costs the brand Rs 150-200, plus the lost sale. Ops calls each customer by hand, so the work doesn't scale with 2,000 brands, and calls happen when the ops person has time, not when the customer can answer.

## Users
- **Ops executive** (Dellivery): today makes the calls and updates the TMS. Wants a short queue of cases that actually need a person, and a clear record of what the agent already did.
- **Ops head**: owns RTO rate and brand relationships. Cares about whether a wrong action reached a customer, and what it cost.
- **Customer**: wants the parcel on a day they're home, in their language, with no pressure and no surprises about money.
- **Brand** (indirect): wants fewer RTOs and a say in tone and which actions are allowed on their orders.

## Process today (from the kick-off call)
1. TMS marks the shipment NDR with a reason (unreachable, wrong address, not ordered, refused).
2. Ops calls the customer, usually once or twice, often in a mix of languages.
3. Ops enters the outcome in the TMS by hand (reattempt date, address, RTO).
4. No one tracks which calls worked, so nobody knows the real rescue rate.

## What we're building (and what we aren't)
**In scope (5 days):** web chat in the WhatsApp style with an opening message chosen by failure reason; English, Hinglish, Hindi and Tamil; structured outcomes (new slot, corrected address with pincode check, landmark, switch to prepaid, RTO); one reminder; STOP opt-out; write-back with idempotency; per-shipment timeline; ops console with filters, takeover and metrics; per-brand config; eval harness.

**Out of scope:** real WhatsApp Business API onboarding (templates must be approved by Meta, which takes longer than the pilot), voice calls, payments (we only flip the mode, the brand's gateway sends the link), refunds or disputes, multi-attempt campaigns beyond one reminder, and any decision about fraud.

**Deliberate trade-off:** the agent is mostly rules with an optional LLM fallback, not an LLM that decides. Rules are predictable for the part that touches money and the TMS; the LLM is only used to read messages the rules can't, and it can never trigger an action on its own wording. We lose some flexibility on odd phrasing and accept it.

## Success metrics
| Metric | Definition | Pilot target |
|---|---|---|
| RTO rate | RTOs / shipments that went NDR, pilot brands vs matched control brands | down 20% relative |
| Re-attempt success | re-attempts that deliver / re-attempts scheduled by the agent | at least the manual baseline (measure in week 1) |
| Rescued % | conversations ending in a scheduled reattempt / customers contacted | 35% to start |
| Reply rate | customers who answered at least once / contacted | 50% |
| Time to resolve | first message to write-back | median under 2 h, vs hours-to-days by call |
| Cost per rescued | messages + LLM spend / rescued | under Rs 10, against Rs 150-200 per RTO |
| Wrong-action rate | writes later reversed by a human or contradicted by the customer | under 1% |

Re-attempt success matters more than rescued %: a rescue that fails again is worse than no rescue, because the customer has now been promised a day.

## Risks
| Risk | What we do |
|---|---|
| Wrong reschedule or address reaches the TMS | Act only on complete, validated input (date window, serviceable pincode); confirm back in every reply; idempotency key per action; ops console shows every write and can take over |
| TMS flakiness: 429s, 500s, lost responses | Retry with backoff, honour Retry-After, read-back after ambiguous failures, durable outbox that retries later |
| Customer is abusive or asks about money | Close politely, no write-back on abuse; refunds and discounts are never promised, templates contain no such wording |
| PII leaks to the LLM or logs | Mask phone, email, pincode, long digit strings and the customer's name before any prompt or log line |
| Language mistakes (Hinglish, Tamil) | Language detected per message, with script winning; eval set per language; wrong-language replies are a week-1 metric |
| Brand wants different behaviour | `config/brands.toml` sets tone, languages and allowed actions |
| NDR schema differs from our assumptions | The docs page we had doesn't list response fields. The code reads fields through aliases and the mock mirrors the documented endpoints only. First job in week 1: run against the real sandbox and fix mismatches |
| Opt-out misses | STOP in English, Hindi, Hinglish and Tamil is checked before anything else, on every message, and posts to the TMS opt-out endpoint |

## Open questions for Dellivery
- Does the customer's phone number arrive on the NDR event, and can we message it on WhatsApp Business?
- Who decides when the 3-day reattempt window can be widened?
- Are repeat NDRs for the same AWB a new event or an update?

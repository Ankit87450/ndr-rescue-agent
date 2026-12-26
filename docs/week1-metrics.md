# Week 1: what we measure and what we do with it

The client's four-week targets: RTO down from 31% to under 24%, reattempt success above 70%,
median time to resolve under 2 hours, and cost per rescued shipment under about Rs 10.
Week 1 is about learning whether the agent is safe and where it loses people, not about hitting those numbers.

## Numbers to look at every day (all in the console)

| Number | Why it matters | Worry if |
|---|---|---|
| Time to first message | Brief asks for every NDR within 30 minutes | any NDR waits more than 30 min |
| Reply rate | Shows whether customers engage at all | below about 40% in a language or state |
| Rescued % by reason | Which problem types the agent can fix | one reason is far below the others |
| Rescued % by language | Catches weak Tamil, Hindi or Hinglish handling | one language trails the rest by more than 15 points |
| Median time to resolve | Target is under 2 hours | above 4 hours |
| Handed to ops, and why | Silent customers, unclear replies, human requests | more than a third of chats |
| Write-backs waiting | TMS trouble shows up here first | anything waiting for more than 15 min |
| Cost per rescued shipment | Ops head wants it, and over Rs 10 needs a story | above Rs 10 |

## Things that must stay at zero

- Double-booked reattempts (checked from the TMS timeline, one reschedule entry per shipment).
- Messages sent after a STOP.
- Any reply that promises a refund, a discount or free delivery.
- A customer told a change is done when the TMS has not confirmed it.
- Customer phone numbers or addresses in model prompts or logs.

If any of these is above zero, the agent is switched to hand-off only while we fix it.

## Day by day

- **Day 1-2:** run on a small slice (for example one brand). Read every conversation that ended in escalation or "not understood". Fix wording and rules.
- **Day 3-4:** widen to all brands. Compare rescued % by language and by reason. Check the ones that went to ops.
- **Day 5-7:** look at cost per rescue and median time. Decide whether reminder timing (30 min) and hand-off timing (1 hour) need to change.

## What we change based on the numbers

- A reason with low rescue: read its failed chats and add the missing phrasings or a better question.
- A language that trails: add examples from real messages to the rules; consider the model fallback only for that language.
- Many silent customers: try a different reminder time, still one reminder only.
- Cost above Rs 10: look at messages per rescued shipment; shorten flows that need many turns.

## What week 1 cannot tell us

Whether RTO fell from 31% to under 24%. That needs a few weeks of delivered-or-returned outcomes and a comparison with shipments the agent did not touch. In week 1 we only report rescued shipments and early reattempt results.
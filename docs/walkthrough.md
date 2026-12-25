# Walkthrough prep

## Role-play: explaining a wrong reschedule to the ops head
Say what happened, plainly, before anything else: "Customer asked for Saturday evening, our agent booked Sunday morning. That's our error. I've fixed the shipment and the customer has a corrected message."
Then, in order: how many other shipments could be affected and how I know (query the write-back log for the same pattern), the root cause in one sentence (e.g. day name resolved against the wrong date), the fix and the test that now covers it, and what changes in the pilot (that class of request goes to a human until the fix has run clean for a week).
Don't hide behind the model. The date parsing is rules, so the cause can be named and reproduced.

## Scoping trade-offs to be ready for
- Rules first, LLM as fallback: predictable for money and TMS writes, less flexible on odd phrasing.
- Web chat instead of WhatsApp Business API: the API needs approved templates and onboarding; the channel adapter is the only part that changes.
- Act immediately on complete, valid input, then confirm: fewer turns than ask-then-confirm. Destructive actions (RTO) from an ambiguous "no" do ask first.
- One reminder, no campaign logic: more nudges hurt opt-out rate and Dellivery's sender reputation.
- No voice in the pilot: it's the bonus, and the web channel is where reply data comes from.

## Week 1 of a real rollout: what to measure
1. Reply rate by hour sent and by language (when to send).
2. Rescued %, and re-attempt success of rescued orders, against the manual baseline.
3. Wrong-action rate: ops reversals plus customer contradictions in the next message.
4. Share of chats that need a human, and why (reason tags on takeover).
5. TMS write health: retries, pending outbox size, read-back confirmations.
6. Opt-outs and abusive closes per 100 chats.
7. Cost per rescued shipment against the Rs 150-200 RTO cost.
Decision at day 7: widen to more brands only if wrong-action rate is under 1% and re-attempt success is at least the manual baseline.

# Discovery note: NDR rescue for Dellivery

## The problem
About 18% of Dellivery's cash-on-delivery shipments fail on the first attempt. The 40-person NDR desk calls customers from a spreadsheet and reaches about 35% of them, usually after the courier has already marked the shipment for return. Each return costs the brand ₹150 to 200 in freight both ways, and brands are leaving over their RTO rates.

## Who it is for
- **Ops executive:** today makes the calls and types the result into the TMS. Wants a short list of cases that really need a person, and a clear record of what the agent already did.
- **Ops head (Ritu):** owns the RTO rate. Wants to open one screen, see every conversation, jump in, and know how many were rescued and what each cost.
- **Customer:** wants the parcel on a day they're home, in their own language, with no pressure and no surprises about money.
- **Brand:** wants fewer returns, and a say in tone and which actions are allowed on their orders.

## How it works today
1. The TMS marks the shipment NDR with a reason.
2. Someone on the desk calls the customer, once or twice, often in a mix of languages.
3. They type the outcome into the TMS by hand: a new date, an address, or a return.
4. Nobody tracks which calls worked, so nobody knows the real rescue rate.

## What I built, and what I left out
**In scope:** a web chat in the style of WhatsApp. The opening message depends on the failure reason. English, Hinglish, Hindi and Tamil. Outcomes: new day and slot, corrected address with a pincode check and landmark, switch to prepaid, return to origin. One reminder, STOP opt-out, safe write-back to the TMS, a timeline for each shipment, and an ops console with filters, takeover and numbers. Brand settings, and an eval set.

**Left out:**
- The real WhatsApp Business API. It needs templates approved by Meta, which takes longer than a pilot. Only the chat endpoints would change.
- Voice calls.
- Taking payments. The agent only switches the mode; the TMS sends the payment link.
- Refunds, disputes and fraud decisions.
- Follow-up campaigns beyond one reminder.

**One trade-off on purpose:** the agent is mostly plain rules, with an optional LLM that can only read a message and return a label. Rules behave the same every time, which matters when the agent changes money and delivery dates in the TMS. The cost is less flexibility with unusual wording. I accepted that.

## How success is measured
The first three targets come from the client brief. The rest are starting points I chose and would adjust after week 1.

| Measure | How it's counted | Target |
|---|---|---|
| RTO rate | RTO shipments / shipments that failed, pilot brands | 31% down to under 24% (brief) |
| Re-attempt success | re-attempts that deliver / re-attempts the agent booked | above 70% (brief) |
| Time to resolve | first message to the TMS write | median under 2 hours (brief) |
| Rescued | chats ending in a booked re-attempt / customers contacted | 35% to start |
| Reply rate | customers who answered / customers contacted | 50% to start |
| Cost per rescued shipment | messages and model calls / rescued | under ₹10 (the ops head asked for this) |
| Wrong actions | writes later reversed or contradicted by the customer | under 1% |

Re-attempt success matters more than the rescued share. A rescue that fails again is worse than none, because the customer was promised a day.

## Risks and what I did about them

| Risk | What I did |
|---|---|
| A wrong reschedule or address reaches the TMS | Only valid input is written (date in the window, serviceable pincode). Every reply says what was done. One idempotency key per action. The console shows every write and lets ops take over. |
| The TMS fails: 429s, 500s, lost replies | Retries with growing delays, waits when told to, reads the shipment back after an unclear failure, and keeps a queue of writes to retry later. |
| A customer is abusive or asks for money | Closed politely with no write. No template contains a promise of refunds, discounts or free delivery. |
| Personal data leaks to an LLM or logs | Phone numbers, emails, pincodes, long digit strings and names are hidden before any prompt or log line. The LLM is off by default. |
| Language mistakes (Hinglish, Tamil) | Language is detected on each message. 300 sample conversations and 76 hand-written scenarios are tested per language. |
| A brand wants different behaviour | `config/brands.toml` sets tone, languages and allowed actions. |
| The customer says STOP and we message again | STOP is checked first on every message, in four languages, and is sent to the TMS opt-out endpoint. Nothing is sent afterwards. |
| The sandbox fields differ from the docs | I checked the real sandbox responses and built to them, for example `PREPAID_PENDING` after a prepaid switch. |

## Questions for Dellivery
- Does the customer's phone number arrive with each NDR event, and can we message it through WhatsApp Business?
- Who can decide to widen the 3-day re-attempt window?
- Is a repeat NDR for the same shipment a new event or an update of the old one?
- What is the real cost per message, so cost per rescued shipment is billed figures and not estimates?
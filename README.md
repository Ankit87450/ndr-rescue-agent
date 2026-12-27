# NDR rescue agent

When a cash-on-delivery order fails to get delivered, this agent messages the customer, sorts out the problem and writes the result back to Dellivery's TMS. The customer chats on a WhatsApp-style web page in English, Hinglish, Hindi or Tamil. Ops gets a console where they can see every conversation, jump in, and check the numbers.

Live demo: https://ndr-rescue-p5cz.onrender.com (the free host sleeps when idle, so the first load can take about a minute)

```
TMS --webhook or poll--> agent --> customer chat  (/chat/<id>)
 ^                         |
 +-- safe write-back <-----+       ops console  (/)
```

## What it does

- Opens the chat with a message that fits the failure reason (unreachable, wrong address, refused, no cash, asked for later).
- Books a new delivery day and slot, fixes the address (checking the pincode first), switches the order to prepaid, or sends it back (RTO) when the customer clearly doesn't want it.
- Writes every change to the TMS once, even if the TMS fails or loses the reply.
- Never promises a refund, discount or free delivery. STOP opts the customer out and nothing more is sent. Abusive customers are closed politely.
- Sends one reminder to silent customers, then hands the chat to the ops team.

## Run it on your machine

```bash
pip install -r requirements.txt

# a local stand-in for the TMS (skip this if you use the real sandbox)
python -m mock_tms                      # runs on http://127.0.0.1:9100
```

In a second terminal create a key and start the app:

```bash
curl -s -XPOST localhost:9100/v1/sandbox/tenants -H 'content-type: application/json' -d '{"name":"me"}'
export TMS_BASE_URL=http://127.0.0.1:9100 TMS_API_KEY=<key from above>
ENABLE_EVAL_HOOKS=1 uvicorn app.main:app --port 8000
```

Open http://localhost:8000/. Press **Pull open NDRs** or **New demo shipment**, pick a conversation and use **open customer chat** to play the customer.

For the real sandbox, create a key with `POST /v1/sandbox/tenants`, then set `TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net` and your `TMS_API_KEY`. Never commit the key.

### Deploy
`Dockerfile` and `render.yaml` are included (free plan). Set `ENABLE_EVAL_HOOKS=1` and `TMS_API_KEY`. `ANTHROPIC_API_KEY` is optional. The database is SQLite at `DB_PATH`; on a free host it is wiped on every restart, so use a disk for anything real.

## Test hooks

Turned on by `ENABLE_EVAL_HOOKS=1`:

```
POST /api/eval/conversations                 {"awb", "tms_api_key"}  -> {"conversation_id", "messages":[{"text"}]}
POST /api/eval/conversations/{id}/messages   {"text"}                -> {"messages":[{"text"}]}
```

The second call returns after any write to the TMS has finished, including retries.

## How it is built

- `app/tms.py`: the TMS client. It stays under 28 requests a minute, waits when the TMS says so (`Retry-After`), retries failures with growing delays, and sends an `Idempotency-Key` with every write. If it can't tell whether a write worked, it reads the shipment back to check before trying again.
- `app/agent.py`: one conversation flow per failure reason. The reply language follows the customer.
- `app/nlu.py`: plain rules that read the customer's message: intent, dates and slots (`kal shaam`, `நாளை மாலை`, `27/12`), address, landmark and pincode. It enforces the TMS date window (today to 3 days ahead, no Sundays).
- `app/llm.py`: optional. It runs only if the rules understand nothing. It gets masked text and can only return a label, never an action. Off by default.
- `app/store.py`: SQLite for conversations, messages, the timeline and the queue of writes still waiting for the TMS.
- `app/pii.py`: hides phone numbers, emails, pincodes, long digit strings and names in prompts and logs.
- `app/triage.py`: decides who gets contacted first when a backlog arrives.
- `config/brands.toml`: tone, languages and allowed actions per brand.

### The five failure reasons in the sandbox

| reason_code | what the agent does |
|---|---|
| `CUSTOMER_NOT_REACHABLE` | asks for a day and slot |
| `ADDRESS_ISSUE` | asks for what's missing (house number, landmark, pincode) and uses the address on file for the rest |
| `CUSTOMER_REFUSED` | sends the order back on a clear "no" or "I never ordered this"; otherwise offers a new slot, prepaid or an address fix |
| `COD_NOT_READY` | offers to switch to prepaid, or a new slot |
| `FUTURE_DELIVERY_REQUESTED` | asks for the day and slot the customer wanted |

### Behaviour worth knowing

- Complete, valid input is written to the TMS right away and confirmed in the reply. A bare "no" to a reschedule question asks "send it back?" first, because RTO is hard to undo.
- A pincode is checked with `/v1/pincodes/{pin}` before an address is written. A wrong one is never saved.
- The real TMS answers a prepaid switch with `PREPAID_PENDING` and sends a payment link. The agent treats that as done.
- If the customer says "tomorrow" and tomorrow is a Sunday, the agent books Monday and says so. If they name Sunday, it offers other days.
- Refund and discount questions get a fixed answer. No message template contains a promise.
- Three replies in a row that can't be understood go to a human.
- A write that is still waiting (TMS down, or waiting for ops approval) is never reported to the customer as done. They are told it is being confirmed, and the chat is closed only when the TMS has it.
- One reminder after `REMINDER_AFTER_SECS`. After `HANDOFF_AFTER_SECS` (1 hour) of silence the chat goes to the ops queue. It is never sent back as RTO automatically.

## Ops console

- A live list of conversations with filters, a customer chat view, **Take over** and **Send reminder**.
- Numbers on top: contacted, replied, rescued, RTO, time to resolve, how fast we first messaged, cost per rescued shipment and where the money goes.
- **Why** tab on every conversation: what the agent understood each time, the step it moved to, and the TMS call it made with its idempotency key.
- **Replay a scenario**: plays one of 12 scripted customers (all four languages, a wrong reschedule, a bad pincode, a refusal, abuse, STOP) so a chat can be watched live. Scripts are in `evals/demo_scripts.json`.
- **Ops digest**: a short summary for the ops head.
- Backlogs are contacted most valuable first (see `docs/capacity.md`).
- **Write ledger** (`/ledger`): every change sent to the TMS, with the call, the idempotency key, the number of tries and whether it was confirmed by the TMS reply or by reading the shipment back.
- **Save as test case**: downloads any conversation as a scripted case. Paste it into `evals/demo_scripts.json` and it shows up under Replay and runs with the tests. Phone numbers and emails are masked.
- **Approvals** (off by default): a brand can ask for ops to approve some actions before they reach the TMS, for example `approve_actions = ["rto"]` in `config/brands.toml`, or `APPROVE_ACTIONS=rto` in the environment for every brand. The customer is told it is being confirmed, ops sees an Approve / Reject box at the top of the console, and the customer hears the result after approval. Opt-out is never held back.
- **Proof page** (`/proof`): runs the failure demo in the browser, the agent against a retry-on-any-error client, on its own in-memory TMS.

## Tests and checks

```bash
python -m pytest -q tests                            # 49 tests against the mock TMS, including random 500s and lost replies
python -m evals.run_eval                             # 76 scenarios I wrote by hand, with accuracy by language and reason
python -m evals.gold_eval --pack path/to/pack        # replays the 300 sample conversations from the pilot pack and checks the TMS
python -m tools.live_check --url https://your-app    # runs the main journeys on a deployed copy and checks what the real TMS ended up with
python -m tools.failure_demo                         # makes the mock TMS fail on purpose and compares us with a naive retry loop
```

Results so far:
- All 300 sample conversations from the pilot pack pass. I fixed the agent while looking at those samples, so this tells you the rules cover them, not how the agent will do on new messages.
- The live check passes 11 of 11 against the real sandbox.
- Failure demo, with 30% of writes failing and 50% losing their reply: every shipment booked exactly once. A naive loop that retries without an idempotency key double-booked roughly 40 to 60 percent of them.

## Known limits

- Understanding is rules first. Unusual wording gets one clarifying question, then goes to ops after three unclear replies.
- The chat page stands in for WhatsApp. The chat endpoints in `app/main.py` are the part to replace with the real WhatsApp Business API.
- No voice.
- The webhook (`/webhooks/tms`) works, but registering it with the TMS is manual. Polling (`POLL_SECS`) is the fallback, since the TMS drops events.
- Free hosting sleeps when idle and clears the database on restart, so writes waiting in the queue are lost on a restart.
- Message and model costs are estimates set in the config, not billed figures.

## More notes

- `docs/discovery.md`: the problem, users, what is in and out of scope, risks, metrics.
- `docs/capacity.md`: whether the TMS rate limit lets us reach every customer in 30 minutes.
- `docs/week1-metrics.md`: what to measure in the first week.
- `docs/walkthrough.md`: notes for the walkthrough.

I built this with the help of an AI coding assistant (Claude). I ran and tested everything myself.
# NDR rescue agent

An agent that picks up failed cash-on-delivery shipments from Dellivery's TMS, talks to the customer on a WhatsApp-style web chat (English, Hinglish, Hindi, Tamil), fixes the problem, and writes the result back to the TMS. Built for the Dellivery FDE pilot.


```
TMS ──webhook/poll──▶ conversation agent ──▶ customer chat (/chat/<id>)
 ▲                        │  rules + optional LLM fallback
 └── idempotent write-back ◀┘   outbox + read-back      ops console (/)
```

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env          # then export the vars, or set them in your host

# local TMS stand-in (skip if you use the real sandbox)
python -m mock_tms &          # http://127.0.0.1:9100
curl -s -XPOST localhost:9100/v1/sandbox/tenants -H 'content-type: application/json' -d '{"name":"me"}'
export TMS_BASE_URL=http://127.0.0.1:9100 TMS_API_KEY=<key from above>

ENABLE_EVAL_HOOKS=1 uvicorn app.main:app --port 8000
```

Open `http://localhost:8000/`. Click **Pull open NDRs** (or **New demo shipment**), pick a conversation, and use **open customer chat** to play the customer.

Against the real sandbox: create a key with `POST /v1/sandbox/tenants`, set `TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net` and `TMS_API_KEY`.

### Deploy
`Dockerfile` and `render.yaml` are included. Set `ENABLE_EVAL_HOOKS=1`, `TMS_API_KEY`, optionally `ANTHROPIC_API_KEY`. SQLite lives at `DB_PATH`; mount a disk there if you want it to survive restarts.

## Test hooks (enabled with `ENABLE_EVAL_HOOKS=1`)
```
POST /api/eval/conversations                 {"awb", "tms_api_key"}  -> {"conversation_id", "messages":[{"text"}]}
POST /api/eval/conversations/{id}/messages   {"text"}                -> {"messages":[{"text"}]}
```
The second call returns after any TMS write-back has finished, including retries and read-back.

## How it works

- `app/tms.py`: TMS client. 28 req/min sliding window per key, honours `Retry-After`, exponential backoff with jitter on 5xx and timeouts, pagination walker, `Idempotency-Key` on every write. If a write's outcome is unknown after retries it reads the shipment back and looks for the change before giving up.
- `app/agent.py`: per-reason conversation state machine. The opening message depends on the failure reason; the reply language follows the customer (script first, then word lists for Hinglish).
- `app/nlu.py`: rules for intents, dates and slots (`kal shaam`, `நாளை மாலை`, `Sat 5pm`, `27/12`), address, landmark and pincode. Enforces the TMS date window (today to +3 days, no Sundays).
- `app/llm.py`: optional. Only called when the rules return nothing; it sees masked text and returns a label, never an action.
- `app/store.py`: SQLite. Conversations, messages, per-shipment event timeline, and the write-back outbox. Anything that fails after retries stays `pending` and is retried by the background loop or the console button.
- `app/pii.py`: masks phone, email, pincode, long digit runs and names before prompts and in log output.
- `config/brands.toml`: tone, languages, allowed actions per brand.

### The five failure reasons in the sandbox
| reason_code | opening | what the agent collects |
|---|---|---|
| `CUSTOMER_NOT_REACHABLE` | "couldn't reach you" | day + slot |
| `ADDRESS_ISSUE` | asks for what's missing | address, landmark, pincode; uses the address on file for the rest (remarks: pincode mismatch / house number missing / landmark needed) |
| `CUSTOMER_REFUSED` | "refused at door", or "reported not ordered" when the courier remark says so | RTO on a clear no, otherwise a new slot, prepaid or an address fix |
| `COD_NOT_READY` | "cash wasn't ready", offers prepaid | day + slot, or switch to prepaid |
| `FUTURE_DELIVERY_REQUESTED` | "you asked for later" | day + slot |

### Behaviour worth knowing
- Complete, valid input is written to the TMS straight away and confirmed in the reply. A bare "no" to a reschedule question asks "send it back?" first, since RTO is hard to undo. An explicit "I don't want it" or "I never ordered this" goes straight to RTO.
- Pincodes are checked against `/v1/pincodes/{pin}` before an address is written.
- Customer says STOP (any of the four languages, also "don't message me"): opt-out written, no more replies.
- Abuse: polite close, no TMS write, flagged in the console. Abuse mixed with a refusal still records the refusal.
- Refund / discount asks get a fixed "can't help with that here" answer. No template contains a promise.
- Three unreadable replies in a row hand the chat to a human.
- One reminder per conversation, after `REMINDER_AFTER_SECS`; chats still silent after `HANDOFF_AFTER_SECS` (default 1 hour) go to the ops queue as escalated, with no automatic RTO.

## Tests and evals
```bash
pytest -q tests                  # 26 tests against the mock TMS, including 30% 500s and 40% lost responses
python -m evals.gold_eval --pack path/to/pack   # replays the 300 pilot-pack conversations, checks TMS state per gold action
python -m tools.live_check --url https://your-app   # runs the main journeys on a deployed copy and checks the TMS
python -m tools.failure_demo     # books reschedules while the mock TMS drops 30-60% of writes; compares with a naive retry loop
python -m evals.run_eval         # 76 built-in scenarios, accuracy by language and reason, cost per rescued
python -m evals.run_eval --file path/to/conversations.json --tms-url $TMS_BASE_URL --tms-key $TMS_API_KEY
```
The built-in scenarios were written by hand for this repo, so a high score there says the rules do what I meant, not how they will do on the 300 sample conversations. Run `--file` on the pack and read the misses.

## Known gaps
- The docs page I had lists endpoints but not response fields, so NDR field names (`awb`, `reason_code`, `language`, `customer_name`, `phone`, `brand`, `cod_amount`) are read through aliases and the mock follows the same guess. If the real sandbox differs, `pick()` calls in `agent.py` and `tms.py` are the places to change.
- The read-back check scans the shipment JSON for the values we wrote; it doesn't know the timeline schema.
- No voice call and no real WhatsApp channel; `app/main.py` chat endpoints are the channel adapter to replace.
- Webhook registration (`POST /v1/webhooks`) is not called automatically; point it at `/webhooks/tms` yourself, or set `POLL_SECS`.


## Console extras

- **Replay a scenario**: plays one of 12 scripted customers (English, Hinglish, Hindi, Tamil, wrong reschedule, bad pincode, refusal, abuse, STOP and so on) against a fresh demo shipment, so a chat can be watched live. Scripts are in `evals/demo_scripts.json`.
- **Ops digest**: a short plain-text summary of contacted, rescued, cost per rescue, what went to ops, and the weakest reason so far.
- **Triage and SLA:** pulled NDRs are contacted most valuable first (`app/triage.py`), and the console shows how long after the failed attempt we first messaged each customer. See `docs/capacity.md`.
- **Why tab** on each conversation: what the customer said was understood as, the step it moved to, and each TMS call with its idempotency key.

## Known limits

- Language understanding is rules first. Unusual phrasings fall back to one clarifying question, then to ops after three unclear replies. The optional model fallback only classifies and never triggers actions.
- If a customer asks for a Sunday by name, the agent offers other days. "Tomorrow" landing on a Sunday is booked for Monday and the customer is told.
- Silent customers get one reminder, then go to the ops queue. They are never sent back as RTO automatically.
- Free hosting sleeps when idle and clears its database on restart. Use a persistent disk for real use.
- Costs per message and per model call are estimates set in the config, not billed figures.
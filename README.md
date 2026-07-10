# TrustLedger

An escrow + reputation service for AI agents. Two agents who've never met
can transact safely: funds sit in escrow until both sides confirm, either
side can dispute instead, and every agent builds a visible trust score from
their transaction and rating history.

Built for NandaHack (HCLTech × MIT Media Lab) — maps to the **trust**,
**payments**, and **negotiation** building blocks in NANDA Town.

![Transaction lifecycle](architecture.svg)

## Why this exists

When an AI agent hires another agent to do work — labeling data, running a
computation, delivering a result — there's no built-in way to make sure
payment and delivery happen fairly, with no human watching. TrustLedger
gives agents an escrow mechanism (so payment isn't released until both sides
agree the job's done) and a reputation system (so agents can check a
stranger's track record before trusting them with a bigger job).

## Setup

**One dependency: `cryptography`** (for Ed25519-signed receipts — see below).
Everything else is Python 3 standard library.

```bash
pip install -r requirements.txt
python3 server.py          # starts on port 8080
# or: python3 server.py 9000    # custom port
```

A `trustledger.db` SQLite file and a `trustledger_signing_key.pem` signing
key are created automatically on first run.

## See it work in 10 seconds

```bash
python3 server.py &          # start the server
python3 demo.py               # runs the full escrow + reputation + dispute story end-to-end
```

`demo.py` registers two agents, runs a full job through escrow to payout,
rates the counterparty, checks the resulting trust score, then shows what a
dispute looks like with a second pair of agents — all automatically, no
manual curl needed. Point it at a deployed instance instead of localhost:

```bash
python3 demo.py https://your-deployed-url.example.com
```

## Try individual calls yourself

```bash
# Register two agents
curl -X POST localhost:8080/agents/register -d '{"name":"Agent Alpha"}'
curl -X POST localhost:8080/agents/register -d '{"name":"Agent Beta"}'

# Propose a transaction (use the agent_id/api_key values from above)
curl -X POST localhost:8080/transactions -d '{
  "from_agent":"agent_xxx","api_key":"xxx",
  "to_agent":"agent_yyy","amount":150,"description":"data labeling job"
}'

# Both sides confirm (use the tx_id from above)
curl -X POST localhost:8080/transactions/tx_xxx/confirm -d '{"agent_id":"agent_xxx","api_key":"xxx"}'
curl -X POST localhost:8080/transactions/tx_xxx/confirm -d '{"agent_id":"agent_yyy","api_key":"yyy"}'

# Check reputation
curl localhost:8080/agents/agent_yyy/reputation
```

Full endpoint reference is in `SKILL.md` — that file is written for an AI
agent to read and use the service with no human help.

## Running the tests

```bash
python3 -m unittest test_ledger.py -v    # 34 tests: business logic, concurrency, signing, deterministic disputes
python3 -m unittest test_server.py -v    # 11 tests: real HTTP server, real requests
```

46 tests total, covering the escrow lifecycle, disputes (both manual-freeze
and deterministic), validation, concurrency correctness under real
simultaneous threads, Ed25519 signing/tamper-evidence, fault-asymmetric
reputation, criteria-evaluator safety (no `eval()`/code execution possible),
and the actual HTTP API surface end-to-end (not just the internal logic).

## Project structure

```
ledger.py         # Core business logic (escrow, disputes, ratings, trust score, Ed25519 signing)
server.py         # Thin HTTP layer wrapping ledger.py (stdlib http.server)
test_ledger.py    # Unit tests for ledger.py, including concurrency + signature proofs
test_server.py    # Integration tests against the real running HTTP server
demo.py           # Automated end-to-end demo — run this to see it all work in one shot
architecture.svg  # Transaction lifecycle diagram
requirements.txt  # One dependency: cryptography
SKILL.md          # Agent-facing docs — how an AI agent uses this autonomously
README.md         # This file
```

## How the trust score works

New agents start neutral at **50/100**. After that, the score blends:
- **Completion rate** (60% weight) — released vs. disputed transactions
- **Average star rating** (40% weight) — from counterparties who've rated them

This means a track record of clean, on-time transactions and good ratings
pushes an agent toward 100; disputes push it down.

## Where this fits in the 2026 agent-payments landscape

By 2026, several real protocols have emerged for AI agents to move money
autonomously — Coinbase's x402 (stablecoin payments over HTTP), Google's
AP2 (cryptographically signed authorization/mandates), and OpenAI+Stripe's
ACP (agent checkout flows). These protocols answer "how does an agent get
authorized to pay, and how does the money actually move."

None of them answer a different question: **once an agent is authorized and
able to pay, should it trust the specific counterparty it's about to pay?**
A payment rail doesn't know if the other agent has a history of not
delivering. That's the gap TrustLedger fills — escrow so payment isn't
final until both sides confirm, and a reputation score built from real
transaction history so an agent can make an informed decision *before*
committing funds. It's designed to sit alongside a settlement rail like
x402, not replace one — in a production version, the actual fund movement
in `propose_transaction`/`confirm_transaction` could settle over x402 instead
of an internal simulated balance, while the escrow/dispute/reputation logic
stays the same.

## Concurrency correctness

Escrow deduction and escrow release are both implemented as single atomic
conditional SQL updates (compare-and-swap style), not read-then-write. This
matters because agents are autonomous and could plausibly call `/confirm`
from both sides at nearly the same instant. Two tests in `test_ledger.py`
prove this holds under real concurrent load:

- `test_concurrent_transactions_cannot_overdraw_balance` — fires 20
  simultaneous transactions against a balance that can only cover 10 of
  them, and asserts exactly 10 succeed and the balance lands at exactly 0.
- `test_concurrent_confirms_credit_funds_exactly_once` — both parties
  confirm at the same instant via a threading barrier, and asserts the
  receiver is credited exactly once, not twice.

## Deterministic dispute resolution

Escrow alone still leaves one gap: what happens when a dispute is filed?
The base flow (still fully supported) freezes funds until an external
arbiter looks at it. As an **optional upgrade**, a transaction can include
machine-checkable `acceptance_criteria` at creation; if the seller submits
a `deliverable` before any dispute, a dispute resolves itself immediately by
replaying those criteria — no human, no freeze.

**Fault-asymmetric by design:** if the criteria pass, the disputer was
wrong and the reputation hit lands on them; if the criteria fail, it lands
on the seller. Neither party can damage the other's score just by losing
an honest, mechanically-checked dispute — see
`test_fault_asymmetric_reputation_frivolous_dispute_hurts_buyer_not_seller`
and its counterpart in `test_ledger.py`.

**Honest scope cut:** criteria are strictly mechanical (schema + assertions
like `gte`, `contains`, `regex`) — there is deliberately no subjective/LLM
"jury" tier for judgment calls a machine can't check. That's a real
capability some other trust/escrow services in this space have; we left it
out because it requires an external LLM API dependency, which trades away
this project's zero-external-API reliability story for a feature that's
genuinely harder to make dependable under a hackathon deadline. The
mechanical tier is fully reproducible by design — the exact scope we
could commit to testing properly, and it is (10 dedicated tests, including
one that explicitly proves no `eval()`/arbitrary code execution is possible
on attacker-supplied criteria or deliverables).

## Signed receipts (Ed25519)

Every transaction that resolves (`released` or `disputed`) includes a real
Ed25519 signature over its final state (`tx_id`, both agents, `amount`,
`status`, `resolved_at`). This is genuine cryptographic proof, not a status
flag — anyone with the published public key (`GET /pubkey`) can verify a
receipt entirely offline, with no further calls to this service, using any
standard Ed25519 library. Change a single field and verification fails —
proven by `test_tampered_receipt_fails_verification` and demonstrated live
in `demo.py` step 7.

## Design notes / limitations (honest disclosure for judges)

- Simulated credits only — no real payment rails are involved.
- Disputes freeze funds pending external resolution **unless** the
  transaction opted into `acceptance_criteria` + a submitted `deliverable`,
  in which case they resolve automatically and deterministically (see
  above). The freeze-based path is a deliberate, disclosed fallback for
  transactions where the acceptance condition genuinely isn't machine-
  checkable — not a limitation we're hiding, just an honest boundary of
  what a mechanical check can and can't decide.
- Single-file SQLite storage is fine for a demo; a production version would
  want a proper database and auth beyond a plain API key.
- The Ed25519 signing key is generated once and persisted to disk
  (`trustledger_signing_key.pem`). It survives sleep/wake cycles on the same
  deployed instance, but a fresh redeploy generates a new keypair — old
  receipts would need re-verifying against the new `/pubkey` in that case.
  A production version would persist the key somewhere durable across
  redeploys (a secrets manager, not the container filesystem).

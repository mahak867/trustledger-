"""
TrustLedger live demo — runs the full agent-to-agent escrow + reputation
workflow end-to-end against a running server, with no manual steps.

Usage:
    # Terminal 1:
    python3 server.py

    # Terminal 2:
    python3 demo.py                  # defaults to http://localhost:8080
    python3 demo.py https://your-deployed-url.example.com

This exists purely so a human judge (or you) can see the whole story in one
shot: two agents, a job, escrow, mutual confirmation, a rating, and the
resulting trust score — plus what a dispute looks like.
"""

import json
import sys
import urllib.request

BASE_URL = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://localhost:8080"


def call(method, path, body=None):
    url = BASE_URL + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def step(label):
    print(f"\n--- {label} ---")


def show(obj):
    print(json.dumps(obj, indent=2))


def main():
    print(f"TrustLedger demo against {BASE_URL}")

    step("1. Register two agents: DataBot and LabelBot")
    databot = call("POST", "/agents/register", {"name": "DataBot"})
    labelbot = call("POST", "/agents/register", {"name": "LabelBot"})
    show({"DataBot": databot, "LabelBot": labelbot})

    step("2. DataBot checks LabelBot's reputation before hiring it (new agent, neutral score expected)")
    show(call("GET", f"/agents/{labelbot['agent_id']}/reputation"))

    step("3. DataBot hires LabelBot for a job — funds move into escrow immediately")
    tx = call(
        "POST",
        "/transactions",
        {
            "from_agent": databot["agent_id"],
            "api_key": databot["api_key"],
            "to_agent": labelbot["agent_id"],
            "amount": 200,
            "description": "label 1,000 images for a training set",
        },
    )
    show(tx)
    tx_id = tx["tx_id"]

    step("4. LabelBot delivers the work; both sides confirm")
    show(call("POST", f"/transactions/{tx_id}/confirm",
              {"agent_id": databot["agent_id"], "api_key": databot["api_key"]}))
    final_tx = call("POST", f"/transactions/{tx_id}/confirm",
                     {"agent_id": labelbot["agent_id"], "api_key": labelbot["api_key"]})
    show(final_tx)
    assert final_tx["status"] == "released", "expected funds to release on mutual confirm"

    step("5. DataBot rates LabelBot 5 stars")
    show(call("POST", f"/transactions/{tx_id}/rate",
              {"agent_id": databot["agent_id"], "api_key": databot["api_key"],
               "stars": 5, "comment": "fast, accurate, on time"}))

    step("6. LabelBot's reputation now reflects the completed job + rating")
    show(call("GET", f"/agents/{labelbot['agent_id']}/reputation"))

    step("7. Verify the transaction's signed receipt (real Ed25519 crypto, not a flag)")
    receipt = {
        "tx_id": final_tx["tx_id"],
        "from_agent": final_tx["from_agent"],
        "to_agent": final_tx["to_agent"],
        "amount": final_tx["amount"],
        "status": final_tx["status"],
        "resolved_at": final_tx["resolved_at"],
        "signature": final_tx["signature"],
    }
    result = call("POST", "/verify", receipt)
    print(f"Genuine receipt verifies as: {result}")
    assert result["valid"] is True, "expected genuine receipt to verify"

    tampered = dict(receipt)
    tampered["amount"] = receipt["amount"] + 1  # change ONE thing
    tampered_result = call("POST", "/verify", tampered)
    print(f"Same receipt with amount off by 1 verifies as: {tampered_result}")
    assert tampered_result["valid"] is False, "expected tampered receipt to fail"

    step("8. Old-style dispute (no criteria): funds freeze, needs external resolution")
    scammer = call("POST", "/agents/register", {"name": "FlakyBot"})
    victim = call("POST", "/agents/register", {"name": "HonestBot"})
    bad_tx = call(
        "POST",
        "/transactions",
        {
            "from_agent": victim["agent_id"],
            "api_key": victim["api_key"],
            "to_agent": scammer["agent_id"],
            "amount": 75,
            "description": "job that never got delivered",
        },
    )
    disputed = call(
        "POST",
        f"/transactions/{bad_tx['tx_id']}/dispute",
        {"agent_id": victim["agent_id"], "api_key": victim["api_key"],
         "reason": "work was never delivered"},
    )
    show(disputed)
    assert disputed["status"] == "disputed" and disputed["resolution_tier"] == "manual-freeze"
    print("FlakyBot's reputation now shows the dispute — future agents will see this before dealing with it")
    show(call("GET", f"/agents/{scammer['agent_id']}/reputation"))

    step("9. NEW: deterministic dispute resolution — no human needed, resolved instantly")
    buyer = call("POST", "/agents/register", {"name": "PickyBuyer"})
    flaky_seller = call("POST", "/agents/register", {"name": "UnderdeliveringSeller"})
    dtx = call(
        "POST", "/transactions",
        {
            "from_agent": buyer["agent_id"], "api_key": buyer["api_key"],
            "to_agent": flaky_seller["agent_id"], "amount": 100,
            "description": "deliver a dataset with at least 100 rows",
            "acceptance_criteria": {
                "assertions": [{"path": "rows", "op": "gte", "value": 100}]
            },
        },
    )
    print(f"Proposed WITH machine-checkable acceptance criteria: {dtx['acceptance_criteria']}")

    print("Seller under-delivers on purpose (only 40 of the required 100 rows)...")
    show(call("POST", f"/transactions/{dtx['tx_id']}/deliver",
              {"agent_id": flaky_seller["agent_id"], "api_key": flaky_seller["api_key"],
               "deliverable": {"rows": 40}}))

    print("Buyer disputes — this time it resolves ITSELF, instantly:")
    auto_resolved = call(
        "POST", f"/transactions/{dtx['tx_id']}/dispute",
        {"agent_id": buyer["agent_id"], "api_key": buyer["api_key"],
         "reason": "only 40 of 100 required rows"},
    )
    show(auto_resolved)
    assert auto_resolved["status"] == "refunded", "expected automatic refund, no human involved"
    assert auto_resolved["resolution_tier"] == "deterministic"
    print(f"Resolved automatically: {auto_resolved['status']} — "
          f"reason: {auto_resolved['checks'][0]['detail']}")

    buyer_balance = call("GET", f"/agents/{buyer['agent_id']}")["balance"]
    print(f"Buyer was refunded automatically — balance back to {buyer_balance}")

    print("\nFault-asymmetric check: only the seller who actually under-delivered is dinged...")
    seller_rep = call("GET", f"/agents/{flaky_seller['agent_id']}/reputation")
    buyer_rep = call("GET", f"/agents/{buyer['agent_id']}/reputation")
    print(f"  Seller disputed_transactions: {seller_rep['disputed_transactions']} (should be 1)")
    print(f"  Buyer disputed_transactions:  {buyer_rep['disputed_transactions']} (should be 0 — buyer was right)")
    assert seller_rep["disputed_transactions"] == 1
    assert buyer_rep["disputed_transactions"] == 0

    print("\n=== Demo complete. Full escrow lifecycle, signed receipts, and deterministic ===")
    print("=== dispute resolution all verified end-to-end. ===")


if __name__ == "__main__":
    main()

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

    step("8. Bonus: what a DISPUTE looks like (separate transaction, separate agents)")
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
    step("FlakyBot's reputation now shows the dispute — future agents will see this before dealing with it")
    show(call("GET", f"/agents/{scammer['agent_id']}/reputation"))

    print("\n=== Demo complete. Full escrow lifecycle + trust scoring verified end-to-end. ===")


if __name__ == "__main__":
    main()

"""
Integration tests against the REAL running HTTP server (not the internal
ledger.py logic directly). This closes an important gap: test_ledger.py
proves the business logic is correct, but doesn't prove the HTTP layer
(routing, JSON parsing, status codes, CORS) actually works end-to-end the
way an agent calling this over the network would experience it.

Run with: python3 -m unittest test_server.py -v

Spins up server.py as a real subprocess on a throwaway port, talks to it
over real HTTP via urllib, and tears it down after.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request

PORT = 8099
BASE = f"http://localhost:{PORT}"
DB_FILE = "trustledger_test_http.db"


def _wait_for_server(timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("localhost", PORT), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def call(method, path, body=None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
    )
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class ServerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Run the server in its own working directory so its DB file doesn't
        # collide with test_ledger.py's temp files or a real dev DB.
        os.makedirs("test_http_workdir", exist_ok=True)
        for f in (DB_FILE, DB_FILE + "-wal", DB_FILE + "-shm"):
            path = os.path.join("test_http_workdir", f)
            if os.path.exists(path):
                os.remove(path)

        env = dict(os.environ)
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.abspath("server.py"), str(PORT)],
            cwd="test_http_workdir",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
        )
        if not _wait_for_server():
            cls.proc.terminate()
            raise RuntimeError("server did not start in time")

    @classmethod
    def tearDownClass(cls):
        cls.proc.send_signal(signal.SIGTERM)
        cls.proc.wait(timeout=5)

    def _register(self, name):
        status, body = call("POST", "/agents/register", {"name": name})
        self.assertEqual(status, 200)
        return body

    def test_health_check(self):
        status, body = call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_register_and_fetch_agent(self):
        a = self._register("HTTP Test Agent")
        self.assertIn("agent_id", a)
        self.assertIn("api_key", a)
        self.assertEqual(a["balance"], 1000.0)

        status, body = call("GET", f"/agents/{a['agent_id']}")
        self.assertEqual(status, 200)
        self.assertNotIn("api_key", body)  # must never leak over this route

    def test_full_escrow_flow_over_http(self):
        a = self._register("HTTP Alice")
        b = self._register("HTTP Bob")

        status, tx = call(
            "POST",
            "/transactions",
            {
                "from_agent": a["agent_id"],
                "api_key": a["api_key"],
                "to_agent": b["agent_id"],
                "amount": 250,
                "description": "http integration test job",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(tx["status"], "pending")

        status, _ = call(
            "POST",
            f"/transactions/{tx['tx_id']}/confirm",
            {"agent_id": a["agent_id"], "api_key": a["api_key"]},
        )
        self.assertEqual(status, 200)

        status, final_tx = call(
            "POST",
            f"/transactions/{tx['tx_id']}/confirm",
            {"agent_id": b["agent_id"], "api_key": b["api_key"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(final_tx["status"], "released")

        status, rep = call("GET", f"/agents/{b['agent_id']}/reputation")
        self.assertEqual(status, 200)
        self.assertEqual(rep["completed_transactions"], 1)

    def test_invalid_amount_returns_400_not_500(self):
        a = self._register("HTTP Validator A")
        b = self._register("HTTP Validator B")
        status, body = call(
            "POST",
            "/transactions",
            {
                "from_agent": a["agent_id"],
                "api_key": a["api_key"],
                "to_agent": b["agent_id"],
                "amount": -50,
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_wrong_api_key_returns_400_not_crash(self):
        a = self._register("HTTP Auth A")
        b = self._register("HTTP Auth B")
        status, body = call(
            "POST",
            "/transactions",
            {
                "from_agent": a["agent_id"],
                "api_key": "totally-wrong-key",
                "to_agent": b["agent_id"],
                "amount": 10,
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_unknown_route_returns_404(self):
        status, body = call("GET", "/this/route/does/not/exist")
        self.assertEqual(status, 404)

    def test_list_agents_excludes_api_keys(self):
        self._register("HTTP List Test")
        status, body = call("GET", "/agents")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(body["agents"]), 1)
        for agent in body["agents"]:
            self.assertNotIn("api_key", agent)

    def test_cors_header_present(self):
        status, _ = call("GET", "/health")
        # Re-fetch manually to inspect headers (call() only returns parsed body)
        req = urllib.request.Request(BASE + "/health")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

    def test_skill_md_served_live(self):
        req = urllib.request.Request(BASE + "/skill.md")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            content_type = resp.headers.get("Content-Type", "")
            self.assertIn("text/markdown", content_type)
            body = resp.read().decode("utf-8")
            self.assertIn("TrustLedger", body)
            self.assertIn("/agents/register", body)

    def test_pubkey_endpoint(self):
        status, body = call("GET", "/pubkey")
        self.assertEqual(status, 200)
        self.assertEqual(body["algorithm"], "Ed25519")
        self.assertEqual(len(body["public_key"]), 64)

    def test_verify_endpoint_end_to_end_over_http(self):
        a = self._register("HTTP Verify A")
        b = self._register("HTTP Verify B")
        _, tx = call(
            "POST", "/transactions",
            {"from_agent": a["agent_id"], "api_key": a["api_key"],
             "to_agent": b["agent_id"], "amount": 60},
        )
        call("POST", f"/transactions/{tx['tx_id']}/confirm",
             {"agent_id": a["agent_id"], "api_key": a["api_key"]})
        _, final_tx = call("POST", f"/transactions/{tx['tx_id']}/confirm",
                            {"agent_id": b["agent_id"], "api_key": b["api_key"]})

        self.assertIn("signature", final_tx)

        status, result = call("POST", "/verify", {
            "tx_id": final_tx["tx_id"],
            "from_agent": final_tx["from_agent"],
            "to_agent": final_tx["to_agent"],
            "amount": final_tx["amount"],
            "status": final_tx["status"],
            "resolved_at": final_tx["resolved_at"],
            "signature": final_tx["signature"],
        })
        self.assertEqual(status, 200)
        self.assertTrue(result["valid"])

        # Tampered amount must fail verification
        status, bad_result = call("POST", "/verify", {
            "tx_id": final_tx["tx_id"],
            "from_agent": final_tx["from_agent"],
            "to_agent": final_tx["to_agent"],
            "amount": 999999,
            "status": final_tx["status"],
            "resolved_at": final_tx["resolved_at"],
            "signature": final_tx["signature"],
        })
        self.assertEqual(status, 200)
        self.assertFalse(bad_result["valid"])

    def test_deliver_and_deterministic_dispute_resolution_over_http(self):
        buyer = self._register("HTTP Buyer")
        seller = self._register("HTTP Seller")

        status, tx = call(
            "POST", "/transactions",
            {"from_agent": buyer["agent_id"], "api_key": buyer["api_key"],
             "to_agent": seller["agent_id"], "amount": 80,
             "acceptance_criteria": {
                 "assertions": [{"path": "rows", "op": "gte", "value": 50}]
             }},
        )
        self.assertEqual(status, 200)
        self.assertIn("acceptance_criteria", tx)

        status, delivered = call(
            "POST", f"/transactions/{tx['tx_id']}/deliver",
            {"agent_id": seller["agent_id"], "api_key": seller["api_key"],
             "deliverable": {"rows": 20}},  # deliberately short
        )
        self.assertEqual(status, 200)
        self.assertEqual(delivered["deliverable"], {"rows": 20})

        status, resolved = call(
            "POST", f"/transactions/{tx['tx_id']}/dispute",
            {"agent_id": buyer["agent_id"], "api_key": buyer["api_key"],
             "reason": "only 20 rows"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(resolved["status"], "refunded")
        self.assertEqual(resolved["resolution_tier"], "deterministic")
        self.assertIn("signature", resolved)  # still a real signed receipt

        # Buyer got refunded automatically, no human/arbiter involved
        status, buyer_info = call("GET", f"/agents/{buyer['agent_id']}")
        self.assertEqual(buyer_info["balance"], 1000.0)

        # Only the seller (who actually under-delivered) is dinged
        status, seller_rep = call("GET", f"/agents/{seller['agent_id']}/reputation")
        self.assertEqual(seller_rep["disputed_transactions"], 1)
        status, buyer_rep = call("GET", f"/agents/{buyer['agent_id']}/reputation")
        self.assertEqual(buyer_rep["disputed_transactions"], 0)


if __name__ == "__main__":
    unittest.main()

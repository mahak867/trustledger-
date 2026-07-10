"""
TrustLedger HTTP API — pure Python standard library, no dependencies to install.

Run:
    python3 server.py [port]     # default port 8080

Endpoints (all request/response bodies are JSON except /skill.md):

  GET    /skill.md
         -> raw SKILL.md contents as text/markdown (this file, always in sync
            with the deployed code — the canonical URL to hand to an agent)

  GET    /pubkey
         -> {public_key: "<hex>", algorithm: "Ed25519"} — the key used to
            sign resolved-transaction receipts; publish once, verify forever

  POST   /verify                     {tx_id, from_agent, to_agent, amount,
                                       status, resolved_at, signature}
         -> {valid: true/false} — convenience check; anyone can also verify
            fully offline using the public key above and any Ed25519 library

  POST   /agents/register            {name}
         -> {agent_id, api_key, balance}

  GET    /agents/{agent_id}
         -> {agent_id, name, balance, created_at}   (api_key omitted)

  GET    /agents/{agent_id}/reputation
         -> {agent_id, trust_score, completed_transactions,
             disputed_transactions, dispute_rate, average_rating, num_ratings}

  POST   /transactions                {from_agent, api_key, to_agent, amount,
                                        description?, acceptance_criteria?}
         -> transaction object, status "pending", funds moved to escrow.
            acceptance_criteria is OPTIONAL — see "Deterministic dispute
            resolution" below. Omit it entirely for the simple flow.

  GET    /transactions/{tx_id}
         -> transaction object

  POST   /transactions/{tx_id}/deliver   {agent_id, api_key, deliverable}
         -> transaction object with `deliverable` attached. Only the
            receiving agent (to_agent) can call this, only once, only while
            pending. Optional, but required if you want a later dispute on
            this transaction to resolve automatically.

  POST   /transactions/{tx_id}/confirm   {agent_id, api_key}
         -> transaction object (status becomes "released" once BOTH parties
            confirm — released/refunded/disputed transactions include a
            "signature" and "public_key" field: an Ed25519 receipt anyone
            can verify)

  POST   /transactions/{tx_id}/dispute   {agent_id, api_key, reason?}
         -> If the transaction has BOTH acceptance_criteria AND a submitted
            deliverable: resolved immediately and automatically — status
            becomes "released" (criteria passed, seller paid) or "refunded"
            (criteria failed, buyer refunded), with a "checks" field showing
            exactly which criteria passed/failed. No human needed.
            Otherwise: status becomes "disputed", funds frozen pending an
            external/human arbiter (the original, simpler behavior).

  POST   /transactions/{tx_id}/rate      {agent_id, api_key, stars (1-5), comment?}
         -> {rating_id, tx_id, ratee, stars}

Errors return {"error": "..."} with an appropriate 4xx status code.
"""

import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ledger import TrustLedger, LedgerError

ledger = TrustLedger()

SKILL_MD_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "SKILL.md")

ROUTES = [
    (re.compile(r"^/health$"), "GET"),
    (re.compile(r"^/pubkey$"), "GET"),
    (re.compile(r"^/verify$"), "POST"),
    (re.compile(r"^/agents/register$"), "POST"),
    (re.compile(r"^/agents$"), "GET"),
    (re.compile(r"^/agents/(?P<agent_id>[^/]+)/reputation$"), "GET"),
    (re.compile(r"^/agents/(?P<agent_id>[^/]+)$"), "GET"),
    (re.compile(r"^/transactions$"), "POST"),
    (re.compile(r"^/transactions/(?P<tx_id>[^/]+)/deliver$"), "POST"),
    (re.compile(r"^/transactions/(?P<tx_id>[^/]+)/confirm$"), "POST"),
    (re.compile(r"^/transactions/(?P<tx_id>[^/]+)/dispute$"), "POST"),
    (re.compile(r"^/transactions/(?P<tx_id>[^/]+)/rate$"), "POST"),
    (re.compile(r"^/transactions/(?P<tx_id>[^/]+)$"), "GET"),
]


class Handler(BaseHTTPRequestHandler):
    server_version = "TrustLedger/1.0"

    def log_message(self, fmt, *args):
        # Quieter, single-line logs instead of the default verbose format.
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send_json(self, status, payload):
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        # CORS: agents (and browser-based demos/judges) calling from anywhere
        # shouldn't get blocked by same-origin restrictions.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status, text, content_type="text/markdown; charset=utf-8"):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _serve_skill_md(self):
        try:
            with open(SKILL_MD_PATH, "r", encoding="utf-8") as f:
                return self._send_text(200, f.read())
        except OSError:
            return self._send_json(404, {"error": "SKILL.md not found on server"})

    def do_OPTIONS(self):
        # CORS preflight support
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise LedgerError("request body must be valid JSON")

    def _dispatch(self, method):
        path = self.path.split("?", 1)[0]

        if path == "/" and method == "GET":
            return self._send_json(200, {"service": "TrustLedger", "status": "ok"})

        if path == "/skill.md" and method == "GET":
            return self._serve_skill_md()

        if path == "/SKILL.md" and method == "GET":
            return self._serve_skill_md()

        for pattern, allowed_method in ROUTES:
            m = pattern.match(path)
            if m and allowed_method == method:
                try:
                    body = self._read_json_body() if method == "POST" else {}
                    result = self._handle(path, method, m.groupdict(), body)
                    return self._send_json(200, result)
                except LedgerError as e:
                    return self._send_json(400, {"error": str(e)})
                except Exception as e:  # pragma: no cover - safety net
                    return self._send_json(500, {"error": f"internal error: {e}"})

        self._send_json(404, {"error": f"no such route: {method} {path}"})

    def _handle(self, path, method, params, body):
        if path == "/health":
            return {"status": "ok"}

        if path == "/pubkey":
            return {"public_key": ledger.public_key_hex(), "algorithm": "Ed25519"}

        if path == "/verify":
            valid = ledger.verify_receipt(
                body.get("tx_id"),
                body.get("from_agent"),
                body.get("to_agent"),
                body.get("amount"),
                body.get("status"),
                body.get("resolved_at"),
                body.get("signature"),
            )
            return {"valid": valid}

        if path == "/agents/register":
            return ledger.register_agent(body.get("name", ""))

        if path == "/agents":
            return {"agents": ledger.list_agents()}

        if "reputation" in path:
            return ledger.reputation(params["agent_id"])

        if path.startswith("/agents/"):
            agent = ledger.get_agent(params["agent_id"])
            agent.pop("api_key", None)
            return agent

        if path == "/transactions" and method == "POST":
            return ledger.propose_transaction(
                body.get("from_agent"),
                body.get("api_key"),
                body.get("to_agent"),
                float(body.get("amount", 0)),
                body.get("description", ""),
                body.get("acceptance_criteria"),
            )

        if path.endswith("/deliver"):
            return ledger.submit_deliverable(
                params["tx_id"],
                body.get("agent_id"),
                body.get("api_key"),
                body.get("deliverable"),
            )

        if path.endswith("/confirm"):
            return ledger.confirm_transaction(
                params["tx_id"], body.get("agent_id"), body.get("api_key")
            )

        if path.endswith("/dispute"):
            return ledger.dispute_transaction(
                params["tx_id"],
                body.get("agent_id"),
                body.get("api_key"),
                body.get("reason", ""),
            )

        if path.endswith("/rate"):
            return ledger.rate(
                params["tx_id"],
                body.get("agent_id"),
                body.get("api_key"),
                int(body.get("stars", 0)),
                body.get("comment", ""),
            )

        if path.startswith("/transactions/"):
            return ledger.get_transaction(params["tx_id"])

        raise LedgerError("unhandled route")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")


def main():
    # Render, Railway, and most PaaS hosts assign a port dynamically via the
    # PORT environment variable and route external traffic ONLY to that port.
    # Ignoring it (e.g. always binding to 8080) means the deployed service
    # would be unreachable from outside even though it's "running" — exactly
    # the "couldn't reach link" failure mode seen across the registry.
    env_port = os.environ.get("PORT")
    if env_port:
        port = int(env_port)
    elif len(sys.argv) > 1:
        port = int(sys.argv[1])
    else:
        port = 8080
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"TrustLedger listening on http://0.0.0.0:{port}")
    httpd.serve_forever()


if __name__ == "__main__":
    main()

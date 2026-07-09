"""
TrustLedger core logic.

A minimal escrow + reputation engine that lets two AI agents transact
safely with each other with no human in the loop:

  1. Agents register and get a starting balance of simulated credits.
  2. Agent A proposes a transaction with Agent B. A's funds move into escrow.
  3. Both A and B must independently confirm before funds release to B.
  4. Either party can raise a dispute instead of confirming, which freezes
     the funds and flags the transaction for review.
  5. After a transaction resolves, either party can rate the other.
  6. Any agent can look up another agent's reputation before deciding
     whether to do business with them.

Storage is a single SQLite file so the whole service needs zero external
dependencies and zero setup beyond `python3 server.py`.
"""

import json
import math
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
from cryptography.exceptions import InvalidSignature

DB_PATH = "trustledger.db"
SIGNING_KEY_PATH = "trustledger_signing_key.pem"

STARTING_BALANCE = 1000.0
MAX_TRANSACTION_AMOUNT = 1_000_000.0
MAX_NAME_LENGTH = 200
MAX_TEXT_LENGTH = 2000


class LedgerError(Exception):
    """Raised for any invalid operation (bad id, insufficient funds, etc.)."""


def _new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class TrustLedger:
    def __init__(self, db_path=DB_PATH, signing_key_path=SIGNING_KEY_PATH):
        self.db_path = db_path
        self._init_db()
        self._signing_key_path = signing_key_path
        self._private_key = self._load_or_create_signing_key()
        self._public_key_hex = self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ).hex()

    def _load_or_create_signing_key(self):
        """
        Loads a persisted Ed25519 key if present, otherwise generates one and
        saves it. This keeps the public key stable across requests (and
        across sleep/wake cycles on the same deployed instance), which
        matters because a receipt is only meaningfully "verifiable" if the
        public key used to check it is the same one the service keeps
        publishing at /pubkey. A fresh deploy generates a new keypair, which
        is disclosed as a limitation in the README.
        """
        if os.path.exists(self._signing_key_path):
            with open(self._signing_key_path, "rb") as f:
                return serialization.load_pem_private_key(f.read(), password=None)
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        with open(self._signing_key_path, "wb") as f:
            f.write(pem)
        return key

    def public_key_hex(self):
        return self._public_key_hex

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self):
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    agent_id    TEXT PRIMARY KEY,
                    name        TEXT NOT NULL,
                    api_key     TEXT NOT NULL,
                    balance     REAL NOT NULL,
                    created_at  REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS transactions (
                    tx_id           TEXT PRIMARY KEY,
                    from_agent      TEXT NOT NULL,
                    to_agent        TEXT NOT NULL,
                    amount          REAL NOT NULL,
                    description     TEXT,
                    status          TEXT NOT NULL,  -- pending / released / disputed / cancelled
                    from_confirmed  INTEGER NOT NULL DEFAULT 0,
                    to_confirmed    INTEGER NOT NULL DEFAULT 0,
                    created_at      REAL NOT NULL,
                    resolved_at     REAL
                );

                CREATE TABLE IF NOT EXISTS ratings (
                    rating_id   TEXT PRIMARY KEY,
                    tx_id       TEXT NOT NULL,
                    rater       TEXT NOT NULL,
                    ratee       TEXT NOT NULL,
                    stars       INTEGER NOT NULL,
                    comment     TEXT,
                    created_at  REAL NOT NULL
                );
                """
            )

    # ---------------------------------------------------------------
    # Agents
    # ---------------------------------------------------------------

    def register_agent(self, name):
        if not name or not name.strip():
            raise LedgerError("name is required")
        if len(name) > MAX_NAME_LENGTH:
            raise LedgerError(f"name must be under {MAX_NAME_LENGTH} characters")
        agent_id = _new_id("agent")
        api_key = uuid.uuid4().hex
        with self._conn() as c:
            c.execute(
                "INSERT INTO agents (agent_id, name, api_key, balance, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (agent_id, name.strip(), api_key, STARTING_BALANCE, time.time()),
            )
        return {"agent_id": agent_id, "api_key": api_key, "balance": STARTING_BALANCE}

    def get_agent(self, agent_id):
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
        if row is None:
            raise LedgerError(f"unknown agent_id: {agent_id}")
        return dict(row)

    def _authenticate(self, agent_id, api_key):
        agent = self.get_agent(agent_id)
        if agent["api_key"] != api_key:
            raise LedgerError("invalid api_key for agent_id")
        return agent

    def balance(self, agent_id):
        return self.get_agent(agent_id)["balance"]

    def list_agents(self):
        with self._conn() as c:
            rows = c.execute(
                "SELECT agent_id, name, balance, created_at FROM agents "
                "ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------
    # Transactions (escrow)
    # ---------------------------------------------------------------

    def propose_transaction(self, from_agent, api_key, to_agent, amount, description=""):
        if not isinstance(amount, (int, float)) or isinstance(amount, bool):
            raise LedgerError("amount must be a number")
        if not math.isfinite(amount):
            raise LedgerError("amount must be a finite number")
        if amount <= 0:
            raise LedgerError("amount must be positive")
        if amount > MAX_TRANSACTION_AMOUNT:
            raise LedgerError(f"amount exceeds maximum allowed ({MAX_TRANSACTION_AMOUNT})")
        if from_agent == to_agent:
            raise LedgerError("from_agent and to_agent must differ")
        if description and len(description) > MAX_TEXT_LENGTH:
            raise LedgerError(f"description must be under {MAX_TEXT_LENGTH} characters")

        self._authenticate(from_agent, api_key)
        self.get_agent(to_agent)  # ensures recipient exists

        tx_id = _new_id("tx")
        with self._conn() as c:
            # Atomic conditional deduction: the balance check and the deduction
            # happen in ONE statement, so two concurrent proposals from the same
            # agent can't both pass a "read balance, then check, then write"
            # race and jointly overdraw the account. If the WHERE clause doesn't
            # match (insufficient funds), rowcount is 0 and nothing changes.
            cur = c.execute(
                "UPDATE agents SET balance = balance - ? WHERE agent_id = ? AND balance >= ?",
                (amount, from_agent, amount),
            )
            if cur.rowcount == 0:
                raise LedgerError(f"insufficient balance for amount {amount}")
            c.execute(
                "INSERT INTO transactions "
                "(tx_id, from_agent, to_agent, amount, description, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (tx_id, from_agent, to_agent, amount, description, time.time()),
            )
        return self.get_transaction(tx_id)

    def get_transaction(self, tx_id):
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM transactions WHERE tx_id = ?", (tx_id,)
            ).fetchone()
        if row is None:
            raise LedgerError(f"unknown tx_id: {tx_id}")
        tx = dict(row)
        if tx["status"] in ("released", "disputed"):
            tx["signature"] = self._sign_receipt(tx)
            tx["public_key"] = self._public_key_hex
        return tx

    @staticmethod
    def _canonical_receipt_bytes(tx_id, from_agent, to_agent, amount, status, resolved_at):
        # Sorted keys + compact separators so the exact same payload always
        # serializes identically, which is required for a signature to be
        # independently reproducible/verifiable by anyone.
        payload = {
            "tx_id": tx_id,
            "from_agent": from_agent,
            "to_agent": to_agent,
            "amount": amount,
            "status": status,
            "resolved_at": resolved_at,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def _sign_receipt(self, tx):
        # Ed25519 signatures are deterministic (RFC 8032) — signing the same
        # message with the same key always yields the same signature, so we
        # don't need to persist it separately; it's re-derived on read.
        message = self._canonical_receipt_bytes(
            tx["tx_id"], tx["from_agent"], tx["to_agent"],
            tx["amount"], tx["status"], tx["resolved_at"],
        )
        return self._private_key.sign(message).hex()

    def verify_receipt(self, tx_id, from_agent, to_agent, amount, status, resolved_at, signature_hex):
        """
        Verify a receipt against THIS instance's public key. Provided as a
        convenience endpoint — but critically, anyone can also do this
        entirely offline with any Ed25519 library and the published public
        key from /pubkey, with no call back to TrustLedger at all.
        """
        message = self._canonical_receipt_bytes(
            tx_id, from_agent, to_agent, amount, status, resolved_at
        )
        try:
            signature = bytes.fromhex(signature_hex)
        except ValueError:
            return False
        try:
            self._private_key.public_key().verify(signature, message)
            return True
        except InvalidSignature:
            return False

    def confirm_transaction(self, tx_id, agent_id, api_key):
        self._authenticate(agent_id, api_key)
        tx = self.get_transaction(tx_id)

        if tx["status"] != "pending":
            raise LedgerError(f"transaction is not pending (status={tx['status']})")
        if agent_id not in (tx["from_agent"], tx["to_agent"]):
            raise LedgerError("agent is not a party to this transaction")

        field = "from_confirmed" if agent_id == tx["from_agent"] else "to_confirmed"

        # Everything below happens inside ONE connection/transaction, which
        # SQLite serializes against other writers. That's what makes this
        # race-free: if both parties call /confirm at almost the same instant,
        # only ONE of the two calls can win the final conditional UPDATE below,
        # so funds are credited exactly once no matter the timing.
        with self._conn() as c:
            c.execute(
                f"UPDATE transactions SET {field} = 1 WHERE tx_id = ? AND status = 'pending'",
                (tx_id,),
            )
            release = c.execute(
                "UPDATE transactions SET status = 'released', resolved_at = ? "
                "WHERE tx_id = ? AND status = 'pending' "
                "AND from_confirmed = 1 AND to_confirmed = 1",
                (time.time(), tx_id),
            )
            if release.rowcount == 1:
                c.execute(
                    "UPDATE agents SET balance = balance + ? WHERE agent_id = ?",
                    (tx["amount"], tx["to_agent"]),
                )

        return self.get_transaction(tx_id)

    def dispute_transaction(self, tx_id, agent_id, api_key, reason=""):
        if reason and len(reason) > MAX_TEXT_LENGTH:
            raise LedgerError(f"reason must be under {MAX_TEXT_LENGTH} characters")

        self._authenticate(agent_id, api_key)
        tx = self.get_transaction(tx_id)

        if tx["status"] != "pending":
            raise LedgerError(f"transaction is not pending (status={tx['status']})")
        if agent_id not in (tx["from_agent"], tx["to_agent"]):
            raise LedgerError("agent is not a party to this transaction")

        with self._conn() as c:
            # Guard with "AND status = 'pending'" so this can't race against a
            # concurrent confirm/dispute call on the same transaction.
            cur = c.execute(
                "UPDATE transactions SET status = 'disputed', resolved_at = ?, "
                "description = description || ' [DISPUTE by ' || ? || ': ' || ? || ']' "
                "WHERE tx_id = ? AND status = 'pending'",
                (time.time(), agent_id, reason, tx_id),
            )
            if cur.rowcount == 0:
                raise LedgerError("transaction was resolved by a concurrent call")
        # Escrowed funds stay locked (deducted from sender, not yet credited to
        # receiver) until a human/arbiter resolves the dispute out of band.
        return self.get_transaction(tx_id)

    # ---------------------------------------------------------------
    # Ratings & reputation
    # ---------------------------------------------------------------

    def rate(self, tx_id, rater, api_key, stars, comment=""):
        if stars not in (1, 2, 3, 4, 5):
            raise LedgerError("stars must be an integer 1-5")
        if comment and len(comment) > MAX_TEXT_LENGTH:
            raise LedgerError(f"comment must be under {MAX_TEXT_LENGTH} characters")
        self._authenticate(rater, api_key)
        tx = self.get_transaction(tx_id)

        if tx["status"] not in ("released", "disputed"):
            raise LedgerError("can only rate resolved transactions")
        if rater not in (tx["from_agent"], tx["to_agent"]):
            raise LedgerError("agent is not a party to this transaction")

        ratee = tx["to_agent"] if rater == tx["from_agent"] else tx["from_agent"]
        rating_id = _new_id("rating")
        with self._conn() as c:
            c.execute(
                "INSERT INTO ratings (rating_id, tx_id, rater, ratee, stars, comment, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rating_id, tx_id, rater, ratee, stars, comment, time.time()),
            )
        return {"rating_id": rating_id, "tx_id": tx_id, "ratee": ratee, "stars": stars}

    def reputation(self, agent_id):
        self.get_agent(agent_id)  # 404s if unknown
        with self._conn() as c:
            completed = c.execute(
                "SELECT COUNT(*) FROM transactions "
                "WHERE status = 'released' AND (from_agent = ? OR to_agent = ?)",
                (agent_id, agent_id),
            ).fetchone()[0]
            disputed = c.execute(
                "SELECT COUNT(*) FROM transactions "
                "WHERE status = 'disputed' AND (from_agent = ? OR to_agent = ?)",
                (agent_id, agent_id),
            ).fetchone()[0]
            rating_row = c.execute(
                "SELECT COUNT(*) AS n, AVG(stars) AS avg_stars FROM ratings WHERE ratee = ?",
                (agent_id,),
            ).fetchone()

        total_tx = completed + disputed
        dispute_rate = (disputed / total_tx) if total_tx else 0.0
        avg_stars = rating_row["avg_stars"] or 0.0
        n_ratings = rating_row["n"] or 0

        # Trust score (0-100): blends completion history, dispute rate, and
        # star ratings. New agents with no history start neutral at 50.
        if total_tx == 0 and n_ratings == 0:
            trust_score = 50.0
        else:
            completion_component = (1 - dispute_rate) * 60
            rating_component = (avg_stars / 5) * 40 if n_ratings else 20
            trust_score = round(completion_component + rating_component, 1)

        return {
            "agent_id": agent_id,
            "completed_transactions": completed,
            "disputed_transactions": disputed,
            "dispute_rate": round(dispute_rate, 3),
            "average_rating": round(avg_stars, 2),
            "num_ratings": n_ratings,
            "trust_score": trust_score,
        }

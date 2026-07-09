"""
Unit tests for ledger.py. Run with: python3 -m unittest test_ledger.py -v

Uses a fresh temp SQLite file per test so tests don't interfere with each
other or with any real trustledger.db the service is using.
"""

import os
import tempfile
import threading
import unittest

from ledger import TrustLedger, LedgerError, STARTING_BALANCE


class TrustLedgerTests(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db_path = path
        fd2, key_path = tempfile.mkstemp(suffix=".pem")
        os.close(fd2)
        os.remove(key_path)  # TrustLedger creates it fresh
        self.key_path = key_path
        self.ledger = TrustLedger(db_path=path, signing_key_path=key_path)

    def tearDown(self):
        os.remove(self.db_path)
        if os.path.exists(self.key_path):
            os.remove(self.key_path)

    def _register(self, name):
        return self.ledger.register_agent(name)

    # -- registration -------------------------------------------------

    def test_register_gives_starting_balance(self):
        a = self._register("Agent A")
        self.assertEqual(a["balance"], STARTING_BALANCE)
        self.assertTrue(a["agent_id"].startswith("agent_"))

    def test_register_rejects_blank_name(self):
        with self.assertRaises(LedgerError):
            self._register("   ")

    # -- happy path escrow flow ----------------------------------------

    def test_full_transaction_lifecycle_releases_funds(self):
        a = self._register("A")
        b = self._register("B")

        tx = self.ledger.propose_transaction(
            a["agent_id"], a["api_key"], b["agent_id"], 100, "test job"
        )
        self.assertEqual(tx["status"], "pending")
        # funds leave sender's balance immediately (held in escrow)
        self.assertEqual(self.ledger.balance(a["agent_id"]), STARTING_BALANCE - 100)
        self.assertEqual(self.ledger.balance(b["agent_id"]), STARTING_BALANCE)

        # only one side confirms -> still pending
        tx = self.ledger.confirm_transaction(tx["tx_id"], a["agent_id"], a["api_key"])
        self.assertEqual(tx["status"], "pending")
        self.assertEqual(self.ledger.balance(b["agent_id"]), STARTING_BALANCE)

        # both sides confirm -> released
        tx = self.ledger.confirm_transaction(tx["tx_id"], b["agent_id"], b["api_key"])
        self.assertEqual(tx["status"], "released")
        self.assertEqual(self.ledger.balance(b["agent_id"]), STARTING_BALANCE + 100)
        self.assertEqual(self.ledger.balance(a["agent_id"]), STARTING_BALANCE - 100)

    # -- disputes --------------------------------------------------------

    def test_dispute_locks_funds_and_blocks_further_confirmation(self):
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 50)

        tx = self.ledger.dispute_transaction(
            tx["tx_id"], b["agent_id"], b["api_key"], reason="work not delivered"
        )
        self.assertEqual(tx["status"], "disputed")
        # funds stay out of both balances until arbiter resolves it
        self.assertEqual(self.ledger.balance(a["agent_id"]), STARTING_BALANCE - 50)
        self.assertEqual(self.ledger.balance(b["agent_id"]), STARTING_BALANCE)

        with self.assertRaises(LedgerError):
            self.ledger.confirm_transaction(tx["tx_id"], a["agent_id"], a["api_key"])

    # -- validation --------------------------------------------------------

    def test_insufficient_balance_rejected(self):
        a = self._register("A")
        b = self._register("B")
        with self.assertRaises(LedgerError):
            self.ledger.propose_transaction(
                a["agent_id"], a["api_key"], b["agent_id"], STARTING_BALANCE + 1
            )

    def test_wrong_api_key_rejected(self):
        a = self._register("A")
        b = self._register("B")
        with self.assertRaises(LedgerError):
            self.ledger.propose_transaction(a["agent_id"], "wrong-key", b["agent_id"], 10)

    def test_stranger_cannot_confirm_transaction(self):
        a = self._register("A")
        b = self._register("B")
        stranger = self._register("Stranger")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 10)
        with self.assertRaises(LedgerError):
            self.ledger.confirm_transaction(
                tx["tx_id"], stranger["agent_id"], stranger["api_key"]
            )

    # -- ratings & reputation --------------------------------------------

    def test_new_agent_has_neutral_trust_score(self):
        a = self._register("A")
        rep = self.ledger.reputation(a["agent_id"])
        self.assertEqual(rep["trust_score"], 50.0)
        self.assertEqual(rep["completed_transactions"], 0)

    def test_rating_and_trust_score_after_successful_transaction(self):
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 20)
        self.ledger.confirm_transaction(tx["tx_id"], a["agent_id"], a["api_key"])
        self.ledger.confirm_transaction(tx["tx_id"], b["agent_id"], b["api_key"])

        self.ledger.rate(tx["tx_id"], a["agent_id"], a["api_key"], 5, "great work")

        rep = self.ledger.reputation(b["agent_id"])
        self.assertEqual(rep["completed_transactions"], 1)
        self.assertEqual(rep["num_ratings"], 1)
        self.assertEqual(rep["average_rating"], 5.0)
        self.assertGreater(rep["trust_score"], 50.0)

    def test_dispute_lowers_trust_score(self):
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 20)
        self.ledger.dispute_transaction(tx["tx_id"], a["agent_id"], a["api_key"], "bad")

        rep = self.ledger.reputation(b["agent_id"])
        self.assertEqual(rep["disputed_transactions"], 1)
        self.assertLess(rep["trust_score"], 50.0)

    def test_cannot_rate_pending_transaction(self):
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 20)
        with self.assertRaises(LedgerError):
            self.ledger.rate(tx["tx_id"], a["agent_id"], a["api_key"], 5)

    # -- input validation -------------------------------------------------

    def test_rejects_non_numeric_amount(self):
        a = self._register("A")
        b = self._register("B")
        with self.assertRaises(LedgerError):
            self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], "lots")

    def test_rejects_infinite_amount(self):
        a = self._register("A")
        b = self._register("B")
        with self.assertRaises(LedgerError):
            self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], float("inf"))

    def test_rejects_amount_over_max(self):
        a = self._register("A")
        b = self._register("B")
        with self.assertRaises(LedgerError):
            self.ledger.propose_transaction(
                a["agent_id"], a["api_key"], b["agent_id"], 10_000_000_000
            )

    # -- concurrency: prove the race-condition fixes actually hold ---------

    def test_concurrent_transactions_cannot_overdraw_balance(self):
        """
        20 threads simultaneously try to spend 100 each from an account with
        exactly 1000 (i.e. only 10 can legitimately succeed). Before the fix,
        the read-balance-then-write pattern could let more than 10 succeed,
        driving the balance negative. The fix uses a single atomic
        conditional UPDATE, so this must always land on exactly 0 balance
        with exactly 10 successes, no matter the thread interleaving.
        """
        a = self._register("Spender")
        recipients = [self._register(f"R{i}") for i in range(20)]

        results = []
        lock = threading.Lock()

        def attempt(recipient_id):
            try:
                self.ledger.propose_transaction(
                    a["agent_id"], a["api_key"], recipient_id, 100
                )
                with lock:
                    results.append("ok")
            except LedgerError:
                with lock:
                    results.append("rejected")

        threads = [
            threading.Thread(target=attempt, args=(r["agent_id"],)) for r in recipients
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results.count("ok"), 10)
        self.assertEqual(results.count("rejected"), 10)
        self.assertEqual(self.ledger.balance(a["agent_id"]), 0)

    def test_concurrent_confirms_credit_funds_exactly_once(self):
        """
        Both parties confirm at (as close to) the same instant as Python
        threading allows. Before the fix, both threads could independently
        conclude "both sides confirmed, I should release funds", crediting
        the receiver twice for one transaction. The fix guards the release
        with an atomic conditional UPDATE keyed on status='pending', so only
        one of the two calls can ever win.
        """
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 300)

        barrier = threading.Barrier(2)
        errors = []

        def confirm(agent_id, api_key):
            barrier.wait()  # line both threads up to fire as close to simultaneously as possible
            try:
                self.ledger.confirm_transaction(tx["tx_id"], agent_id, api_key)
            except Exception as e:  # pragma: no cover - would indicate a real bug
                errors.append(e)

        t1 = threading.Thread(target=confirm, args=(a["agent_id"], a["api_key"]))
        t2 = threading.Thread(target=confirm, args=(b["agent_id"], b["api_key"]))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [])
        final_tx = self.ledger.get_transaction(tx["tx_id"])
        self.assertEqual(final_tx["status"], "released")
        # Receiver must have gained EXACTLY 300, not 600 from a double-credit.
        self.assertEqual(self.ledger.balance(b["agent_id"]), STARTING_BALANCE + 300)

    # -- Ed25519 signed receipts -------------------------------------------

    def test_pending_transaction_has_no_signature(self):
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 50)
        self.assertNotIn("signature", tx)

    def test_released_transaction_is_signed_and_verifiable(self):
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 75)
        self.ledger.confirm_transaction(tx["tx_id"], a["agent_id"], a["api_key"])
        final_tx = self.ledger.confirm_transaction(tx["tx_id"], b["agent_id"], b["api_key"])

        self.assertIn("signature", final_tx)
        self.assertIn("public_key", final_tx)

        valid = self.ledger.verify_receipt(
            final_tx["tx_id"], final_tx["from_agent"], final_tx["to_agent"],
            final_tx["amount"], final_tx["status"], final_tx["resolved_at"],
            final_tx["signature"],
        )
        self.assertTrue(valid)

    def test_tampered_receipt_fails_verification(self):
        """
        The whole point of a signed receipt: if ANY field is altered after
        the fact (e.g. someone claims a different amount was paid), the
        signature must no longer verify.
        """
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 75)
        self.ledger.confirm_transaction(tx["tx_id"], a["agent_id"], a["api_key"])
        final_tx = self.ledger.confirm_transaction(tx["tx_id"], b["agent_id"], b["api_key"])

        tampered_amount = self.ledger.verify_receipt(
            final_tx["tx_id"], final_tx["from_agent"], final_tx["to_agent"],
            999999,  # tampered
            final_tx["status"], final_tx["resolved_at"], final_tx["signature"],
        )
        self.assertFalse(tampered_amount)

        garbage_signature = self.ledger.verify_receipt(
            final_tx["tx_id"], final_tx["from_agent"], final_tx["to_agent"],
            final_tx["amount"], final_tx["status"], final_tx["resolved_at"],
            "not-a-real-signature",
        )
        self.assertFalse(garbage_signature)

    def test_disputed_transaction_is_also_signed(self):
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 40)
        disputed = self.ledger.dispute_transaction(tx["tx_id"], a["agent_id"], a["api_key"], "no delivery")
        self.assertIn("signature", disputed)
        valid = self.ledger.verify_receipt(
            disputed["tx_id"], disputed["from_agent"], disputed["to_agent"],
            disputed["amount"], disputed["status"], disputed["resolved_at"],
            disputed["signature"],
        )
        self.assertTrue(valid)

    def test_public_key_is_stable_across_calls(self):
        # A verifier fetches /pubkey once and reuses it — this only works if
        # the key doesn't change between requests on the same instance.
        a = self._register("A")
        self.assertEqual(self.ledger.public_key_hex(), self.ledger.public_key_hex())
        self.assertEqual(len(self.ledger.public_key_hex()), 64)  # 32 bytes, hex-encoded


if __name__ == "__main__":
    unittest.main()

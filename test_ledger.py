"""
Unit tests for ledger.py. Run with: python3 -m unittest test_ledger.py -v

Uses a fresh temp SQLite file per test so tests don't interfere with each
other or with any real trustledger.db the service is using.
"""

import os
import tempfile
import threading
import unittest

from ledger import TrustLedger, LedgerError, STARTING_BALANCE, evaluate_acceptance_criteria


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

    # -- deterministic dispute resolution -----------------------------------

    def test_transaction_without_criteria_disputes_the_old_way(self):
        """Backward compatibility: omitting acceptance_criteria entirely must
        behave EXACTLY as before — freeze, no auto-resolution."""
        a = self._register("A")
        b = self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 50)
        disputed = self.ledger.dispute_transaction(tx["tx_id"], a["agent_id"], a["api_key"], "bad")
        self.assertEqual(disputed["status"], "disputed")
        self.assertEqual(disputed["resolution_tier"], "manual-freeze")

    def test_deterministic_dispute_releases_funds_when_criteria_pass(self):
        a = self._register("Buyer")
        b = self._register("Seller")
        tx = self.ledger.propose_transaction(
            a["agent_id"], a["api_key"], b["agent_id"], 100,
            acceptance_criteria={"assertions": [{"path": "rows", "op": "gte", "value": 100}]},
        )
        self.ledger.submit_deliverable(tx["tx_id"], b["agent_id"], b["api_key"], {"rows": 150})
        resolved = self.ledger.dispute_transaction(
            tx["tx_id"], a["agent_id"], a["api_key"], "wanted to double check"
        )
        self.assertEqual(resolved["status"], "released")
        self.assertEqual(resolved["resolution_tier"], "deterministic")
        self.assertTrue(any(c["passed"] for c in resolved["checks"]))
        # Seller got paid despite the "dispute", because the work was fine.
        self.assertEqual(self.ledger.balance(b["agent_id"]), STARTING_BALANCE + 100)
        self.assertEqual(self.ledger.balance(a["agent_id"]), STARTING_BALANCE - 100)

    def test_deterministic_dispute_refunds_when_criteria_fail(self):
        a = self._register("Buyer")
        b = self._register("Seller")
        tx = self.ledger.propose_transaction(
            a["agent_id"], a["api_key"], b["agent_id"], 100,
            acceptance_criteria={"assertions": [{"path": "rows", "op": "gte", "value": 100}]},
        )
        self.ledger.submit_deliverable(tx["tx_id"], b["agent_id"], b["api_key"], {"rows": 5})
        resolved = self.ledger.dispute_transaction(
            tx["tx_id"], a["agent_id"], a["api_key"], "way too few rows"
        )
        self.assertEqual(resolved["status"], "refunded")
        self.assertEqual(resolved["resolution_tier"], "deterministic")
        self.assertFalse(all(c["passed"] for c in resolved["checks"]))
        # Buyer got their money back; seller got nothing.
        self.assertEqual(self.ledger.balance(a["agent_id"]), STARTING_BALANCE)
        self.assertEqual(self.ledger.balance(b["agent_id"]), STARTING_BALANCE)

    def test_deterministic_resolution_is_reproducible(self):
        """Same deliverable + same criteria must always yield the same
        verdict — a judge (or anyone) should be able to replay it."""
        a, b = self._register("A"), self._register("B")
        criteria = {"assertions": [{"path": "score", "op": "gte", "value": 80}]}
        deliverable = {"score": 92}
        passed1, checks1 = evaluate_acceptance_criteria(deliverable, criteria)
        passed2, checks2 = evaluate_acceptance_criteria(deliverable, criteria)
        self.assertEqual(passed1, passed2)
        self.assertEqual(checks1, checks2)
        self.assertTrue(passed1)

    def test_fault_asymmetric_reputation_frivolous_dispute_hurts_buyer_not_seller(self):
        """The core design claim: if a buyer disputes GOOD work and loses,
        it should hurt the BUYER's reputation, not the seller's."""
        a = self._register("FrivolousBuyer")
        b = self._register("HonestSeller")
        tx = self.ledger.propose_transaction(
            a["agent_id"], a["api_key"], b["agent_id"], 60,
            acceptance_criteria={"assertions": [{"path": "ok", "op": "eq", "value": True}]},
        )
        self.ledger.submit_deliverable(tx["tx_id"], b["agent_id"], b["api_key"], {"ok": True})
        self.ledger.dispute_transaction(tx["tx_id"], a["agent_id"], a["api_key"], "just checking")

        seller_rep = self.ledger.reputation(b["agent_id"])
        buyer_rep = self.ledger.reputation(a["agent_id"])
        self.assertEqual(seller_rep["disputed_transactions"], 0)   # NOT dinged
        self.assertEqual(buyer_rep["disputed_transactions"], 1)    # dinged instead

    def test_fault_asymmetric_reputation_bad_delivery_hurts_seller(self):
        a = self._register("HonestBuyer")
        b = self._register("FlakySeller")
        tx = self.ledger.propose_transaction(
            a["agent_id"], a["api_key"], b["agent_id"], 60,
            acceptance_criteria={"assertions": [{"path": "ok", "op": "eq", "value": True}]},
        )
        self.ledger.submit_deliverable(tx["tx_id"], b["agent_id"], b["api_key"], {"ok": False})
        self.ledger.dispute_transaction(tx["tx_id"], a["agent_id"], a["api_key"], "not ok")

        seller_rep = self.ledger.reputation(b["agent_id"])
        buyer_rep = self.ledger.reputation(a["agent_id"])
        self.assertEqual(seller_rep["disputed_transactions"], 1)   # dinged
        self.assertEqual(buyer_rep["disputed_transactions"], 0)    # NOT dinged

    def test_only_seller_can_submit_deliverable(self):
        a, b, stranger = self._register("A"), self._register("B"), self._register("C")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 30)
        with self.assertRaises(LedgerError):
            self.ledger.submit_deliverable(tx["tx_id"], a["agent_id"], a["api_key"], {"x": 1})
        with self.assertRaises(LedgerError):
            self.ledger.submit_deliverable(tx["tx_id"], stranger["agent_id"], stranger["api_key"], {"x": 1})

    def test_cannot_submit_deliverable_twice(self):
        a, b = self._register("A"), self._register("B")
        tx = self.ledger.propose_transaction(a["agent_id"], a["api_key"], b["agent_id"], 30)
        self.ledger.submit_deliverable(tx["tx_id"], b["agent_id"], b["api_key"], {"x": 1})
        with self.assertRaises(LedgerError):
            self.ledger.submit_deliverable(tx["tx_id"], b["agent_id"], b["api_key"], {"x": 2})

    def test_dispute_with_criteria_but_no_deliverable_falls_back_to_freeze(self):
        """Criteria alone isn't enough — without an actual deliverable to
        check them against, there's nothing to replay, so it must fall back
        to the safe freeze behavior rather than resolving against nothing."""
        a, b = self._register("A"), self._register("B")
        tx = self.ledger.propose_transaction(
            a["agent_id"], a["api_key"], b["agent_id"], 40,
            acceptance_criteria={"assertions": [{"path": "x", "op": "eq", "value": 1}]},
        )
        disputed = self.ledger.dispute_transaction(tx["tx_id"], a["agent_id"], a["api_key"], "no delivery")
        self.assertEqual(disputed["status"], "disputed")
        self.assertEqual(disputed["resolution_tier"], "manual-freeze")

    # -- criteria evaluator safety & correctness -----------------------------

    def test_criteria_evaluator_rejects_unknown_op_safely(self):
        passed, checks = evaluate_acceptance_criteria(
            {"x": 1}, {"assertions": [{"path": "x", "op": "__import__", "value": 1}]}
        )
        self.assertFalse(passed)
        self.assertFalse(checks[0]["passed"])

    def test_criteria_evaluator_does_not_execute_arbitrary_code(self):
        """The whole point of NOT using eval(): a malicious 'value' or 'path'
        must never be treated as executable code, only as inert data."""
        malicious_deliverable = {"x": "__import__('os').system('echo pwned')"}
        passed, checks = evaluate_acceptance_criteria(
            malicious_deliverable,
            {"assertions": [{"path": "x", "op": "eq", "value": "safe"}]},
        )
        # Should just be a normal failed string comparison, nothing executed.
        self.assertFalse(passed)

    def test_criteria_evaluator_schema_type_check(self):
        passed, checks = evaluate_acceptance_criteria(
            [1, 2, 3], {"schema": {"type": "object"}}
        )
        self.assertFalse(passed)
        passed2, _ = evaluate_acceptance_criteria(
            {"a": 1}, {"schema": {"type": "object", "required": ["a", "b"]}}
        )
        self.assertFalse(passed2)  # missing required field "b"

    def test_criteria_evaluator_nested_path(self):
        passed, checks = evaluate_acceptance_criteria(
            {"result": {"items": [{"id": 7}]}},
            {"assertions": [{"path": "result.items.0.id", "op": "eq", "value": 7}]},
        )
        self.assertTrue(passed)


if __name__ == "__main__":
    unittest.main()

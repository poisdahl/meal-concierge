"""Authenticated MENY receipts constrain owner decisions after local expiry."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_meny_changed_receipts as receipts
from core import HouseholdError


class LateMenyConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.case = receipts.ManagedMenyReceipts()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.shop = self.case.shop
        self.reconcile = self.case.request
        self.assertTrue(self.case.app.handle(self.reconcile)["retry_allowed"])
        self.shop.orders.append(receipts.changed_order(merchant_created_at="2026-09-01T10:01:00+00:00"))
        self.review = {**self.reconcile, "action": "review_meny_order", "order_id": "99990002"}

    def assert_bound_after_navigation(self):
        self.shop.confirmation_order_id = None
        self.case.restart()
        review = self.case.app.handle(self.review)
        self.assertEqual(review["allowed_relations"], ["this_purchase"])
        self.assertFalse(review["retry_allowed"])
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_first_late_confirmation_survives_interrupted_history_read(self):
        self.shop.confirmation_order_id = self.review["order_id"]
        with patch.object(self.shop, "call", side_effect=HouseholdError("history unavailable")):
            with self.assertRaisesRegex(HouseholdError, "history unavailable"):
                self.case.app.handle(self.reconcile)
        self.shop.confirmation_order_id = None
        self.case.restart()
        self.case.assert_held(self.case.app.handle(self.reconcile))
        self.assert_bound_after_navigation()

    def test_confirmation_after_prior_hold_invalidates_another_order_review(self):
        self.case.assert_held(self.case.app.handle(self.reconcile))
        prior = self.case.app.handle(self.review)
        self.assertIn("another_order", prior["allowed_relations"])
        decision = {**self.review, "action": "resolve_meny_order", "meny_order_relation": "another_order",
                    "owner_authorization": {"source": "explicit_owner_instruction", "reference": "fixture",
                                            "instruction": "Record that this is a different order."},
                    "expected_checkout_digest": prior["expected_checkout_digest"],
                    "retirement_review_digest": prior["retirement_review_digest"]}
        self.shop.confirmation_order_id = self.review["order_id"]
        self.case.assert_held(self.case.app.handle(self.reconcile))
        self.assertEqual(self.case.app.handle(self.review)["allowed_relations"], ["this_purchase"])
        self.assert_bound_after_navigation()
        with self.assertRaises(HouseholdError):
            self.case.app.handle(decision)
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_conflicting_receipt_cannot_disappear_into_single_candidate_review(self):
        self.case.assert_held(self.case.app.handle(self.reconcile))
        self.shop.confirmation_order_id = "99990003"
        try:
            result = self.case.app.handle(self.reconcile)
        except HouseholdError:
            pass
        else:
            self.assertFalse(result["retry_allowed"])
        self.shop.confirmation_order_id = None
        self.case.restart()
        with self.assertRaises(HouseholdError):
            self.case.app.handle(self.review)
        self.assertEqual(self.shop.checkout_clicks, 1)

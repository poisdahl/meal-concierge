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

    def another_order_decision(self):
        self.case.assert_held(self.case.app.handle(self.reconcile))
        prior = self.case.app.handle(self.review)
        self.assertIn("another_order", prior["allowed_relations"])
        return {**self.review, "action": "resolve_meny_order", "meny_order_relation": "another_order",
                "owner_authorization": {"source": "explicit_owner_instruction", "reference": "fixture",
                                        "instruction": "Record that this is a different order."},
                "expected_checkout_digest": prior["expected_checkout_digest"],
                "retirement_review_digest": prior["retirement_review_digest"]}

    def test_confirmation_after_prior_hold_invalidates_another_order_review(self):
        decision = self.another_order_decision()
        self.shop.confirmation_order_id = self.review["order_id"]
        self.case.assert_held(self.case.app.handle(self.reconcile))
        self.assertEqual(self.case.app.handle(self.review)["allowed_relations"], ["this_purchase"])
        self.assert_bound_after_navigation()
        with self.assertRaises(HouseholdError):
            self.case.app.handle(decision)
        self.assertEqual(self.shop.checkout_clicks, 1)

    def assert_preserved_before_navigation(self, request, *, navigation, listed=False):
        # The receipt is already open, but the history index may still be empty.
        # Opening the order list or checkout cart replaces the current page.
        original = self.shop.call
        self.shop.confirmation_order_id = self.review["order_id"]

        def navigate(tool, arguments, **kwargs):
            if tool == navigation:
                self.shop.confirmation_order_id = None
            if tool == "get_orders" and not listed:
                return {"orders": []}
            return original(tool, arguments, **kwargs)

        with patch.object(self.shop, "call", side_effect=navigate):
            try:
                result = self.case.app.handle(request)
            except HouseholdError:
                pass
            else:
                self.assertFalse(result.get("awaiting_user_payment"))
                self.assertFalse(result.get("confirmed"))
        self.shop.confirmation_order_id = None
        self.case.restart()
        self.assertEqual(self.shop.checkout_clicks, 1)
        token = self.reconcile["confirmation_id"]
        attempt = self.case.app.store.read()["protected_results"][token]["meny_attempt"]
        self.assertEqual(attempt.get("meny_confirmation_order_id"), self.review["order_id"])

    def test_prepare_retains_unlisted_receipt_before_reading_history(self):
        self.assert_preserved_before_navigation({"operation": "checkout", "action": "prepare"},
                                                navigation="get_orders")
        self.assert_bound_after_navigation()

    def test_order_lookup_preserves_open_receipt_before_navigation(self):
        self.assert_preserved_before_navigation({"operation": "orders", "action": "list"},
                                                navigation="get_orders")
        self.assert_bound_after_navigation()

    def test_status_does_not_probe_past_an_unreadable_receipt(self):
        self.case.restart()
        with patch.object(self.shop, "checkout_confirmation_order_id",
                          side_effect=HouseholdError("MENY login is required")), patch.object(self.shop, "probe") as probe:
            self.case.app.handle({"operation": "status"})
        probe.assert_not_called()
        self.assertEqual(self.case.app.integration["status"], "awaiting_login")

    def test_cart_read_retains_detail_as_a_candidate_only(self):
        with patch.object(self.shop, "checkout_order_detail_hint", return_value=self.review["order_id"], create=True):
            self.case.app.handle({"operation": "cart", "action": "get"})
        self.case.restart()
        review = self.case.app.handle(self.review)
        self.assertIn("another_order", review["allowed_relations"])
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_older_detail_does_not_strand_an_existing_hold(self):
        self.case.assert_held(self.case.app.handle(self.reconcile))
        self.shop.orders.append(receipts.changed_order(
            orderNumber="99990003", merchant_created_at="2026-08-20T10:00:00+00:00",
            deliverySlotDisplay="fredag 4. sep. kl. 09:00-12:00"))
        with patch.object(self.shop, "checkout_order_detail_hint", return_value="99990003", create=True):
            self.case.app.handle({"operation": "cart", "action": "get"})
        self.shop.orders.pop()
        self.case.restart()
        self.case.assert_held(self.case.app.handle(self.reconcile))
        review = self.case.app.handle(self.review)
        self.assertIn("another_order", review["allowed_relations"])
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_older_unlisted_detail_does_not_create_a_hold_after_navigation(self):
        self.shop.orders.clear()
        self.case.detail_only(merchant_created_at="2026-08-20T10:00:00+00:00")
        self.case.app.handle({"operation": "cart", "action": "get"})
        # The page is gone, but direct lookup still identifies the older order.
        del self.shop.checkout_order_detail_hint
        self.case.restart()
        result = self.case.app.handle(self.reconcile)
        self.assertTrue(result["fresh_review_required"])
        self.assertNotIn("possible_order_ids", result)
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_standing_submit_cannot_lose_unlisted_receipt_while_preparing(self):
        self.case.restart()
        self.case.app.confirmation_policy = "standing"
        self.assert_preserved_before_navigation(
            {"operation": "checkout", "action": "submit", "idempotency_key": "second-attempt"},
            navigation="get_orders")
        self.assert_bound_after_navigation()

    def test_receipt_appearing_after_prepare_is_retained_before_confirm_reads_cart(self):
        order = self.shop.orders.pop()
        fresh = self.case.app.handle({"operation": "checkout", "action": "prepare"})
        self.shop.orders.append(order)
        self.assert_preserved_before_navigation(
            {"operation": "checkout", "action": "confirm", "confirmation_id": fresh["confirmation_id"]},
            navigation="get_cart")
        self.assert_bound_after_navigation()

    def test_new_receipt_overrides_another_order_decision_even_after_retry_prompt(self):
        decision = self.another_order_decision()
        self.assertTrue(self.case.app.handle(decision)["resolved_locally"])
        fresh = self.case.app.handle({"operation": "checkout", "action": "prepare"})
        confirm = {"operation": "checkout", "action": "confirm", "confirmation_id": fresh["confirmation_id"]}
        self.assertTrue(self.case.app.handle(confirm)["confirmation_required"])
        self.assert_preserved_before_navigation({**confirm, "meny_retry_authorized": True},
                                                navigation="get_cart", listed=True)
        with self.assertRaises(HouseholdError):
            self.case.app.handle({**confirm, "meny_retry_authorized": True})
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

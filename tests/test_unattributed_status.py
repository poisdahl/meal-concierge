"""Offer a local review only when the last reconciliation supports it."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import sys
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_oda_checkout_identity as identity
from core import HouseholdError


class UnattributedStatusTests(unittest.TestCase):
    def setUp(self):
        self.flow = flow = identity.OdaCheckoutIdentityTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        flow.submit(None)
        flow.shop.tracking = "delivered"
        flow.browser.vipps_request_state = "unknown"
        self.restart()

    def restart(self):
        self.flow.restart()
        self.flow.app._now = lambda: identity.oda.ODA_FIXTURE_NOW + timedelta(days=3)

    def add_receipt(self, order_number, **changes):
        orders = self.flow.shop.orders
        orders.append({**deepcopy(orders[0]), "order_number": order_number, **changes})

    def unrelated(self):
        self.add_receipt("other-day", deliveryDate="2026-09-19",
                         deliverySlotDisplay="2026-09-19 09:00 - 12:00")

    def action(self):
        return self.flow.app.handle({"operation": "status"})["workflow"]["next_action"]

    def assert_held(self):
        flow = self.flow
        result = flow.checkout()
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["retry_allowed"])
        self.assertEqual(result.get("next_action", {}).get("action", "reconcile"), "reconcile")
        self.restart()
        self.assertEqual(self.action()["arguments"], {"action": "reconcile", "confirmation_id": flow.token})
        with self.assertRaises(HouseholdError):
            flow.checkout("review_unattributed_closure")
        self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))

    def test_one_match_among_several_new_orders_offers_neither_local_review(self):
        flow = self.flow
        self.unrelated()
        self.assert_held()
        self.assertNotIn("approve", self.action()["reason"].lower())
        self.assertEqual(flow.checkout("review_retirement")["reason"], "order_mismatch")
        # Positive approval and a unique exact match still reconcile normally.
        flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "sent", "terminal_status": "ACCEPTED"}
        self.assertTrue(flow.checkout()["confirmed"])
        self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))

    def test_single_new_order_keeps_existing_retirement_review(self):
        result = self.flow.checkout()
        self.assertEqual(result["next_action"]["action"], "review_retirement")
        self.assertTrue(self.flow.checkout("review_retirement")["retirement_available"])

    def test_unknown_gateway_cannot_offer_multiple_receipt_closure(self):
        self.add_receipt("second")
        self.assert_held()

    def test_missing_exclusion_withdraws_review_even_when_both_matching_orders_remain(self):
        flow = self.flow
        self.add_receipt("second")
        self.unrelated()
        flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "expired", "terminal_status": "TIMEOUT"}
        self.assertEqual(flow.checkout()["next_action"]["action"], "review_unattributed_closure")
        review = flow.checkout(**self.action()["arguments"])
        self.assertEqual((review["candidate_count"], review["excluded_count"]), (2, 1))
        flow.shop.orders.pop()
        self.assert_held()

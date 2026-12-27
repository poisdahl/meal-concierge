"""An owner's local closure review must survive a fresh check of every receipt."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_oda_checkout_identity as identity
from core import HouseholdError


class UnattributedHolds(unittest.TestCase):
    def setUp(self):
        self.flow = identity.OdaCheckoutIdentityTests()
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        self.flow.submit(None)
        self.shop, self.browser = self.flow.shop, self.flow.browser
        self.shop.tracking = "delivered"
        self.add_order("other")
        self.mobile = Mock(return_value={"status": "sent", "terminal_status": "ACCEPTED"})
        self.browser.checkout_vipps_request_state = self.mobile
        self.lookup = Mock(return_value=None)
        self.browser.checkout_vipps_order_id = self.lookup
        later = patch("service.now", return_value=identity.oda.ODA_FIXTURE_NOW + timedelta(days=4))
        later.start()
        self.addCleanup(later.stop)

    def add_order(self, number, *, unrelated=False):
        order = {**deepcopy(self.shop.orders[0]), "order_number": number}
        if unrelated:
            order.update(deliveryDate="2026-09-12", deliverySlotDisplay="Saturday 2026-09-12 09:00 - 12:00")
        self.shop.orders.append(order)
        return order

    def observe(self):
        self.assertFalse(self.flow.checkout()["confirmed"])
        self.flow.restart()

    def review(self, count=2, excluded=0):
        self.observe()
        result = self.flow.checkout("review_unattributed_closure")
        self.assertTrue(result["closure_available"])
        self.assertEqual(result["candidate_count"], count)
        self.assertEqual(result["excluded_count"], excluded)
        self.flow.restart()
        return {"expected_checkout_digest": result["expected_checkout_digest"],
                "closure_review_digest": result["closure_review_digest"],
                "owner_authorization": {"source": "explicit_owner_instruction", "reference": "synthetic",
                                        "instruction": "Close this attempt locally without assigning an order."}}

    def assert_held(self, approval=None):
        action = "close_unattributed" if approval else "review_unattributed_closure"
        try:
            result = self.flow.checkout(action, **(approval or {}))
        except HouseholdError:
            pass
        else:
            self.assertFalse(result.get("closed_unattributed"))
            self.assertFalse(result.get("confirmed"))
            self.assertFalse(result.get("retry_allowed"))
            if not approval:
                self.assertFalse(result["closure_available"])
        self.flow.restart()
        state = self.flow.app.store.read()
        self.assertEqual(state["pending_checkout"]["confirmation_id"], self.flow.token)
        self.assertNotIn(self.flow.token, state["protected_results"])
        self.assertEqual(self.browser.checkout_clicks, 1)
        self.assertEqual(self.flow.phone_requests, 1)

    def test_disappeared_candidate_cannot_leave_two_apparently_good_orders(self):
        self.add_order("third")
        self.observe()
        self.shop.orders.pop()
        self.assert_held()

    def test_separate_order_lookups_preserve_disappearing_competitors(self):
        for action in ("list", "get"):
            with self.subTest(action=action):
                self.add_order(action)
                args = {"order_id": action} if action == "get" else {}
                self.flow.app.handle({"operation": "orders", "action": action, **args})
                self.shop.orders.pop()
                self.flow.restart()
                history = self.flow.app.store.read()["pending_checkout"]["closure_history"]
                self.assertIn(action, history["seen"])
        self.observe()
        self.assert_held()

    def test_failed_retirement_review_preserves_an_extra_receipt(self):
        self.add_order("extra")
        result = self.flow.checkout("review_retirement")
        self.assertFalse(result["retirement_available"])
        self.shop.orders.pop()
        self.observe()
        self.assert_held()

    def test_rejected_recovery_target_can_still_reveal_a_competitor(self):
        self.mobile.return_value = {"status": "expired", "terminal_status": "TIMEOUT"}
        orders, self.shop.orders = self.shop.orders, []
        self.observe()
        self.shop.orders = [{**deepcopy(orders[0]), "order_number": "extra"}]
        with self.assertRaises(HouseholdError):
            self.flow.checkout("prepare", recovery=True, order_id="wrong", vipps_request_not_received=True)
        self.shop.orders = orders
        self.observe()
        self.assert_held()

    def test_conflicting_order_or_payment_aliases_block_review_from_the_start(self):
        for key, value in (("orderStatus", "cancelled"), ("paymentStatus", "unpaid_order"),
                           ("order_status", "picking"), ("payment_status", "pending")):
            with self.subTest(field=key):
                self.shop.orders[1][key] = value
                self.observe()
                self.assert_held()
                self.shop.orders[1].pop(key)

    def test_no_reconstruction_without_a_continuous_history(self):
        self.observe()
        with self.flow.app.store.locked() as state:
            state["pending_checkout"].pop("closure_history")
        self.observe()
        self.assert_held()

    def test_rejected_page_with_unnamed_receipt_permanently_blocks_closure(self):
        self.shop.orders.append({"id": "internal-only"})
        with self.assertRaises(HouseholdError):
            self.flow.checkout()
        self.shop.orders.pop()
        self.observe()
        self.assert_held()

    def test_newer_submission_during_lookup_cannot_borrow_previous_acceptance(self):
        approval = self.review()
        self.lookup.side_effect = lambda *args, on_status, **kw: on_status("SUBMITTED")
        self.assert_held(approval)

    def test_a_different_native_payment_cannot_supply_the_same_terminal_result(self):
        approval = self.review()
        self.browser.checkout_vipps_closure_state = Mock(return_value={
            "status": "sent", "terminal_status": "ACCEPTED", "native_payment_digest": "c" * 64})
        self.assert_held(approval)

    def test_unsupported_browser_cannot_close_from_a_generic_status(self):
        self.browser.checkout_vipps_closure_state = None
        self.observe()
        self.assert_held()

    def test_previously_excluded_receipt_must_still_be_visible_on_review(self):
        self.add_order("different-day", unrelated=True)
        self.observe()
        self.shop.orders.pop()
        self.assert_held()

    def test_disappeared_competitor_invalidates_closure_with_two_matches_left(self):
        self.add_order("third")
        approval = self.review(count=3)
        self.shop.orders.pop()
        self.assert_held(approval)

    def test_new_matching_receipt_invalidates_review(self):
        approval = self.review()
        self.add_order("late")
        self.assert_held(approval)
        # The failed close is the only observation of the third competitor.
        # A shrinking list must not make the original approval usable again.
        self.shop.orders.pop()
        self.assert_held(approval)
        self.assert_held()

    def test_unrelated_new_receipt_also_changes_the_review(self):
        approval = self.review()
        self.add_order("different-day", unrelated=True)
        self.assert_held(approval)

    def test_receipt_excluded_for_a_different_day_cannot_disappear(self):
        self.add_order("different-day", unrelated=True)
        approval = self.review(excluded=1)
        self.shop.orders.pop()
        self.assert_held(approval)

    def test_changed_excluded_receipt_matters_even_when_still_unrelated(self):
        other = self.add_order("different-day", unrelated=True)
        approval = self.review(excluded=1)
        other.update(deliveryDate="2026-09-19", deliverySlotDisplay="Saturday 2026-09-19 09:00 - 12:00")
        self.assert_held(approval)

    def test_previously_excluded_order_becomes_a_match(self):
        self.add_order("different-day", unrelated=True)
        approval = self.review(excluded=1)
        self.shop.orders.pop()
        self.add_order("different-day")
        self.assert_held(approval)

    def test_missing_quantities_are_not_evidence_of_an_unrelated_order(self):
        approval = self.review()
        del self.shop.orders[1]["products"][0]["quantity"]
        self.assert_held(approval)

    def test_one_changed_total_invalidates_all_receipts(self):
        approval = self.review()
        self.shop.orders[1]["grossAmount"] = 34
        self.assert_held(approval)

    def test_conflicting_order_number_alias_cannot_be_ignored(self):
        approval = self.review()
        self.shop.orders[1]["orderNumber"] = "conflicting"
        self.assert_held(approval)

    def test_wrong_account_cannot_close_a_matching_receipt(self):
        approval = self.review()
        self.browser.read_order_binding = Mock(side_effect=HouseholdError("original order account changed"))
        self.assert_held(approval)

    def test_active_or_unverifiable_mobile_request_is_not_a_terminal_result(self):
        self.observe()
        for status in ({"status": "sent"}, {"status": "prepared"}, {"status": "unknown"},
                       {"status": "expired"}, {"status": "sent", "terminal_status": "SUBMITTED"}):
            with self.subTest(status=status):
                self.mobile.return_value = status
                self.assert_held()

    def test_expiry_needs_fresh_mobile_evidence_even_after_review(self):
        self.mobile.return_value = {"status": "expired", "terminal_status": "TIMEOUT"}
        approval = self.review()
        self.mobile.return_value = {"status": "unknown"}
        self.assert_held(approval)

    def test_late_active_request_invalidates_terminal_review(self):
        approval = self.review()
        self.mobile.return_value = {"status": "sent", "terminal_status": "SUBMITTED"}
        self.assert_held(approval)

    def test_late_payment_identity_blocks_closure_even_for_a_known_candidate(self):
        approval = self.review()
        self.lookup.return_value = "other"
        self.assert_held(approval)
        self.lookup.return_value = None
        self.assert_held(approval)

    def test_stale_digests_do_not_release_the_pending_attempt(self):
        approval = self.review()
        for key in ("expected_checkout_digest", "closure_review_digest"):
            with self.subTest(digest=key):
                self.assert_held({**approval, key: "0" * 64})

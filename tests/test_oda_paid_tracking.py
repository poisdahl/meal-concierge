"""Paid tracking can disagree with Oda's exact order page during reconciliation."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_payment_recovery as recovery
from payment_attempts import OdaTrackingConflict, oda_page_bound_before_retry, oda_tracking_conflict


class OdaTrackingEvidenceTests(unittest.TestCase):
    def test_the_same_page_has_different_evidentiary_value_for_each_read(self):
        page = {"status": "retry_available", "payment_started_page": True}
        self.assertEqual(oda_tracking_conflict(page, require_started_page=True),
                         OdaTrackingConflict("retry_available", merchant_payable=False))
        self.assertEqual(oda_tracking_conflict(page, require_started_page=False),
                         OdaTrackingConflict("retry_available", merchant_payable=True))
        self.assertIsNone(oda_tracking_conflict({**page, "payment_started_page": 1}, require_started_page=True))
        self.assertIsNone(oda_tracking_conflict({"payment_started_page": True}, require_started_page=False))

    def bound(self, child, *, observation="unknown", owner=False):
        pending = {"unpaid_order_binding_source": "oda_retry_available_page",
                   "unpaid_order_id": "one", "confirmation_id": "parent", "recovery": child}
        before = deepcopy(pending)
        bound = oda_page_bound_before_retry(pending, vipps_observation=observation,
                                            owner_payment_completed=owner)
        self.assertEqual(pending, before)
        return bound

    def test_same_order_exception_requires_dispatch_and_both_order_bindings(self):
        child = {"status": "uncertain", "order_id": "one", "payment_action": "same_order_payment",
                 "browser_review": {"order_id": "one"}}
        self.assertFalse(self.bound(child))
        for change in ({"status": "awaiting_confirmation"}, {"order_id": "other"},
                       {"browser_review": {"order_id": "other"}}, {"payment_action": None}):
            with self.subTest(change=change):
                self.assertTrue(self.bound({**child, **change}))

    def test_owner_completed_and_exact_vipps_approval_have_distinct_evidence(self):
        child = {"status": "uncertain", "order_id": "one", "vipps_request_status": "sent",
                 "vipps_request_context": {"order_id": "one"}, "owner_vipps_approval_completed_at": "recorded"}
        self.assertFalse(self.bound(child))
        self.assertTrue(self.bound(child, observation="expired"))
        self.assertFalse(self.bound(child, observation="expired", owner=True))
        for change in ({"vipps_request_status": "prepared"}, {"owner_vipps_approval_completed_at": ""},
                       {"vipps_request_context": {"order_id": "other"}}, {"order_id": "other"}):
            with self.subTest(change=change):
                self.assertTrue(self.bound({**child, **change}))

    def test_paid_abort_must_match_the_active_payment(self):
        child = {"status": "uncertain", "confirmation_id": "child", "order_id": "one",
                 "authentication_context": {"payment_id": "card"},
                 "vipps_request_context": {"order_id": "one", "gateway_url_digest": "a" * 64}}
        for method, closure, mismatch in (
            ("saved_card", {"source": "oda_three_ds", "terminal_status": "checkout-payment-success",
                            "order_id": "one", "payment_id": "card"}, {"payment_id": "other"}),
            ("vipps", {"terminal_status": "ACCEPTED", "payment_id": "123",
                       "gateway_url_digest": "a" * 64}, {"gateway_url_digest": "b" * 64}),
        ):
            with self.subTest(method=method):
                paid = {"status": "paid", **closure}
                abort = {"confirmation_id": "child", "closure": paid}
                attempt = {**child, "browser_review": {"payment_choice": {"method": method}},
                           "payment_abort": abort}
                self.assertFalse(self.bound(attempt))
                self.assertTrue(self.bound({**attempt, "order_id": "other"}))
                self.assertTrue(self.bound({**attempt, "payment_abort": {**abort, "confirmation_id": "parent"}}))
                self.assertTrue(self.bound({**attempt, "payment_abort": {**abort, "closure": {**paid, **mismatch}}}))


class OdaTrackingReconciliationTests(unittest.TestCase):
    def reconcile(self, *pages, legacy=False, tracking="paid_and_modifiable", **fields):
        fixture = recovery.RecoveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        if legacy:
            with fixture.app.store.locked() as state:
                pending = state["pending_checkout"]
                pending["unpaid_order_binding_source"] = "oda_retry_available_page"
                for key in ("vipps_request_status", "vipps_request_context", "vipps_expiry_gateway_digest"):
                    pending.pop(key)
        before = fixture.app.store.read()["pending_checkout"]
        fixture.merchant.status = tracking
        fixture.browser.order_payment_state = Mock(side_effect=pages)
        result = fixture.call("reconcile", confirmation_id="original", **fields)
        self.assertEqual(fixture.merchant.calls, ["get_orders", "get_order", "order_tracking"])
        self.assertEqual([c.args for c in fixture.browser.order_payment_state.call_args_list],
                         [("order-1",)] * len(pages))
        self.assertEqual(fixture.browser.clicks, 0)
        self.assertFalse(result["retry_allowed"])
        state = fixture.app.store.read()
        if result["confirmed"]:
            self.assertIsNone(state["pending_checkout"])
            self.assertEqual(state["protected_results"]["original"]["result"]["order_id"], "order-1")
        else:
            status = "awaiting_user_payment" if legacy else "uncertain"
            self.assertEqual(state["pending_checkout"], {**before, "status": status})
            self.assertNotIn("original", state["protected_results"])
        return result, fixture.browser.binding_reads

    def test_legacy_started_heading_stops_after_one_read_without_offering_payment(self):
        for status in ("retry_available", "payment_started", "unknown"):
            with self.subTest(status=status):
                result, bindings = self.reconcile({"status": status, "payment_started_page": True}, legacy=True)
                self.assertFalse(result["confirmed"])
                self.assertEqual(result["tracking_conflict"]["order_page_status"], status)
                self.assertNotIn("recovery_preparation_available", result)
                self.assertEqual(bindings, 0)

    def test_only_the_second_observation_can_establish_general_payability(self):
        retry = {"status": "retry_available", "payment_started_page": False}
        unknown = {"status": "unknown"}
        result, bindings = self.reconcile(retry, unknown, legacy=True)
        self.assertFalse(result["confirmed"])
        self.assertNotIn("tracking_conflict", result)
        self.assertNotIn("recovery_preparation_available", result)
        self.assertEqual(bindings, 0)
        result, bindings = self.reconcile(unknown, retry, legacy=True)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["tracking_conflict"]["order_page_status"], "retry_available")
        self.assertTrue(result["recovery_preparation_available"])
        self.assertEqual(bindings, 0)

    def test_normal_paid_tracking_still_checks_receipt_and_respects_payable_page(self):
        for status in ("payment_started", "retry_available", "unknown"):
            with self.subTest(status=status):
                result, bindings = self.reconcile({"status": status}, tracking="paid_and_not_modifiable")
                self.assertEqual(result["confirmed"], status == "unknown")
                self.assertEqual("tracking_conflict" in result, status != "unknown")
                self.assertEqual(bindings, 1)

    def test_no_payment_page_probe_for_fulfillment_unpaid_or_current_owner_report(self):
        for status in ("picking", "shipped", "delivered", "unpaid_order"):
            with self.subTest(status=status):
                result, bindings = self.reconcile(legacy=True, tracking=status)
                self.assertEqual(result["confirmed"], status != "unpaid_order")
                self.assertEqual(bindings, int(status != "unpaid_order"))
        result, bindings = self.reconcile(legacy=True, owner_payment_completed=True)
        self.assertTrue(result["confirmed"])
        self.assertEqual(bindings, 1)

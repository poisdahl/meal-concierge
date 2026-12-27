"""A new Oda order number can constrain a checkout without proving payment."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_meal_concierge as oda
import test_payment_recovery as payment
from core import HouseholdError, StateStore
from service import Application


class OdaCheckoutIdentityTests(unittest.TestCase):
    def setUp(self):
        clock = patch("service.now", return_value=oda.ODA_FIXTURE_NOW)
        clock.start()
        self.addCleanup(clock.stop)
        case = oda.FlowTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.app, self.shop, self.browser = case.app, case.oda, case.browser
        self.app.handle({"operation": "setup", "action": "apply", "keep_current": False,
                         "changes": {"checkout_payment": {"method": "vipps"}}})
        review = self.browser.review_checkout
        self.browser.review_checkout = lambda *args, **kw: {
            **review(*args, **kw), "account_reference_digest": oda.FAKE_ACCOUNT_REFERENCE_DIGEST}
        self.phone_requests = 0

    def restart(self):
        store = self.app.store
        self.app = Application(StateStore(store.directory, store.config), self.shop, self.browser)

    def submit(self, captured="new-order", *, lose_ack=False):
        self.token = self.app.handle({"operation": "checkout", "action": "prepare"})["confirmation_id"]
        original = self.browser.submit_checkout

        def submit(*args, on_vipps_gateway, before_vipps_request, **kwargs):
            def gateway(context):
                if captured:
                    context["pay_response_order_id"] = captured
                on_vipps_gateway(context)

            def request(context):
                saved = self.app.store.read()
                pending = saved["pending_checkout"]
                self.assertEqual(pending["vipps_request_context"], context)
                self.assertNotIn("unpaid_order_id", pending)
                self.assertNotIn(self.token, saved["protected_results"])
                if captured:
                    self.assertEqual(saved["version"], 17)
                before_vipps_request(context)
                self.phone_requests += 1
                if lose_ack:
                    raise HouseholdError("lost synthetic mobile response")

            return original(*args, on_vipps_gateway=gateway, before_vipps_request=request, **kwargs)

        with patch.object(self.browser, "submit_checkout", side_effect=submit):
            result = self.app.handle({"operation": "checkout", "action": "confirm", "confirmation_id": self.token})
        self.assertTrue(result["payment_request_sent"])
        self.assertFalse(result["confirmed"])

    def checkout(self, action="reconcile", **kwargs):
        return self.app.handle({"operation": "checkout", "action": action, "confirmation_id": self.token, **kwargs})

    def test_order_before_phone_is_neither_payment_nor_an_unpaid_retry(self):
        with self.assertRaisesRegex(HouseholdError, "lost synthetic"):
            self.submit(lose_ack=True)
        self.restart()
        pending = self.app.store.read()["pending_checkout"]
        self.assertNotIn("unpaid_order_id", pending)
        self.assertEqual(pending["vipps_request_context"]["pay_response_order_id"], "new-order")
        self.shop.tracking = "unpaid_order"
        observed = self.checkout("prepare", recovery=True)
        self.assertFalse(observed.get("recovery"))
        self.assertNotIn("recovery", self.app.store.read()["pending_checkout"])
        self.assertFalse(observed["confirmed"])
        self.assertFalse(observed.get("recovery_preparation_available"))
        self.assertEqual(observed["unpaid_order_id"], "new-order")
        self.assertEqual(self.app.store.read()["pending_checkout"]["unpaid_order_binding_source"],
                         "oda_checkout_pay_response")
        self.assertEqual(self.phone_requests, 1)

    def test_preexisting_identity_stops_mobile_request_and_survives_failure(self):
        self.shop.orders.append({"order_number": "old-order"})
        with self.assertRaisesRegex(HouseholdError, "already known"):
            self.submit("old-order")
        self.restart()
        with self.assertRaises(HouseholdError):
            self.checkout()
        self.assertEqual(self.phone_requests, 0)
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_missing_bound_order_cannot_be_replaced_by_paid_lookalike(self):
        self.submit()
        original = self.shop.orders.pop()
        self.shop.orders.append({**deepcopy(original), "order_number": "other"})
        self.restart()
        self.assertFalse(self.checkout()["confirmed"])
        self.shop.orders.append(original)
        self.shop.tracking = "unpaid_order"
        result = self.checkout()
        self.assertEqual(result["unpaid_order_id"], "new-order")
        self.assertNotIn("candidate_binding_ambiguous", self.app.store.read()["pending_checkout"])
        self.shop.tracking = "paid_and_modifiable"
        self.assertFalse(self.checkout()["confirmed"])
        self.browser.vipps_request_state = "unknown"
        self.assertEqual(self.checkout()["order_id"], "new-order")
        self.assertTrue(self.checkout()["idempotent"])
        self.assertEqual(self.phone_requests, 1)

    def test_changed_delivered_goods_can_be_reviewed_after_restart_without_payment_authority(self):
        self.submit()
        self.shop.orders[-1]["products"][0]["product"]["id"] = 99
        self.shop.orders.append({**deepcopy(self.shop.orders[-1]), "order_number": "other"})
        self.shop.tracking = "delivered"
        self.restart()
        self.assertFalse(self.checkout()["confirmed"])
        before = self.app.store.read()
        review = self.checkout("review_retirement")
        self.assertTrue(review["retirement_available"])
        self.assertTrue(review["goods_changes"])
        self.assertEqual(self.app.store.read(), before)
        self.assertEqual(self.phone_requests, 1)

    def test_unbound_active_request_does_not_claim_paid_or_fulfilled_lookalike(self):
        self.submit(None)
        for tracking in ("paid_and_modifiable", "picking", "shipped", "delivered"):
            self.shop.tracking = tracking
            for status in ("sent", "prepared", "unknown"):
                with self.subTest(tracking=tracking, status=status):
                    self.restart()
                    self.browser.vipps_request_state = status
                    result = self.checkout()
                    self.assertFalse(result["confirmed"])
                    self.assertIn("unverified_target", result["checkout_recovery"]["receipt_gaps"])
                    self.assertFalse(result.get("recovery_preparation_available"))
                    self.assertEqual(self.app.store.read()["pending_checkout"]["confirmation_id"], self.token)
        self.assertEqual(result["next_action"]["action"], "review_retirement")
        self.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "sent", "terminal_status": "ACCEPTED"}
        self.assertTrue(self.checkout()["confirmed"])
        self.assertEqual(self.phone_requests, 1)

    def test_inferred_unpaid_order_does_not_identify_an_unbound_prepared_request(self):
        self.submit(None)
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            for key in ("payment_requested_at", "vipps_request_attempted_at"):
                pending.pop(key, None)
            pending["vipps_request_status"] = "prepared"
        self.browser.vipps_request_state = "prepared"
        self.shop.tracking = "unpaid_order"
        self.assertFalse(self.checkout()["confirmed"])
        self.assertEqual(self.app.store.read()["pending_checkout"]["unpaid_order_id"], "new-order")
        self.restart()
        self.shop.tracking = "shipped"
        self.assertFalse(self.checkout()["confirmed"])
        self.browser.vipps_request_state = "sent"
        self.shop.tracking = "paid_and_modifiable"
        self.assertFalse(self.checkout()["confirmed"])

    def test_payable_merchant_page_blocks_false_paid_tracking_even_with_captured_identity(self):
        self.submit()
        self.shop.tracking = "paid_and_not_modifiable"
        self.browser.order_payment_state = lambda *args, **kwargs: {"status": "retry_available"}
        result = self.checkout()
        self.assertFalse(result["confirmed"])
        self.assertFalse(result.get("recovery_preparation_available"))
        self.assertEqual(result["tracking_conflict"]["order_page_status"], "retry_available")
        self.assertEqual(self.phone_requests, 1)

    def test_lost_gateway_never_offers_or_dispatches_a_second_request(self):
        self.submit()
        self.browser.vipps_request_state = "unknown"
        self.shop.tracking = "unpaid_order"
        for _ in range(2):
            self.restart()
            self.assertFalse(self.checkout().get("recovery_preparation_available"))
            with self.assertRaisesRegex(HouseholdError, "positively closed"):
                self.checkout("prepare", recovery=True)
        self.assertEqual(self.phone_requests, 1)
        self.browser.vipps_request_state = "expired"
        self.assertTrue(self.checkout()["recovery_preparation_available"])

    def test_lost_recovery_gateway_cannot_send_another_mobile_request(self):
        case = payment.RecoveryTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        child = case.prepare_saved_card_to_vipps_recovery()
        case.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
        result = case.call("reconcile", confirmation_id=child["confirmation_id"])
        self.assertFalse(result.get("recovery_preparation_available"))
        with self.assertRaisesRegex(HouseholdError, "positively closed"):
            case.call("prepare", recovery=True, checkout_payment={"method": "vipps"})
        self.assertEqual(case.browser.clicks, 1)

    def test_lookup_resolves_ambiguous_history_once_without_payment_authority(self):
        self.submit(None)
        self.shop.orders.append({**deepcopy(self.shop.orders[0]), "order_number": "other"})
        self.shop.tracking = "paid_and_modifiable"
        self.assertFalse(self.checkout()["confirmed"])
        self.assertTrue(self.app.store.read()["pending_checkout"]["candidate_binding_ambiguous"])
        self.restart()
        with patch.object(self.browser, "checkout_vipps_order_id", create=True, return_value="new-order") as lookup:
            self.assertFalse(self.checkout()["confirmed"])
            saved = self.app.store.read()["pending_checkout"]
            self.assertNotIn("candidate_binding_ambiguous", saved)
            self.assertEqual(saved["vipps_request_context"]["pay_response_order_id"], "new-order")
            self.restart()
            self.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "sent", "terminal_status": "ACCEPTED"}
            self.assertEqual(self.checkout()["order_id"], "new-order")
            lookup.assert_called_once()
        self.assertEqual(self.phone_requests, 1)

    def test_fulfillment_clears_payment_wait_only_for_matching_receipt(self):
        self.submit()
        self.shop.tracking = "picking"
        self.assertTrue(self.checkout()["confirmed"])
        self.assertEqual(self.phone_requests, 1)

    def test_active_poll_during_order_lookup_stops_an_explicit_switch_even_if_lookup_fails(self):
        for status in ("ACCEPTED", "SUBMITTED"):
            for order_id in ("order-1", None):
                with self.subTest(status=status, lookup=order_id):
                    case = payment.RecoveryTests()
                    case.setUp()
                    self.addCleanup(case.doCleanups)
                    with case.app.store.locked() as state:
                        pending = state["pending_checkout"]
                        for key in ("vipps_expiry_gateway_digest", "unpaid_order_id", "unpaid_order_binding_source"):
                            pending.pop(key)
                        pending.update(vipps_request_attempted_at=case.now.isoformat(), vipps_request_status="sent")
                    case.browser.vipps_request_state = "unknown"

                    def lookup(context, *, deadline=None, on_status=None):
                        on_status(status)
                        if status == "ACCEPTED":
                            # A crash before the merchant GET returns cannot erase approval.
                            saved = case.app.store.read()["pending_checkout"]
                            self.assertEqual(saved.get("vipps_accepted_confirmation_id"), "original")
                        return order_id

                    request = {"confirmation_id": "original", "checkout_payment": {"method": "saved_card"}}
                    with patch.object(case.browser, "checkout_vipps_order_id", create=True, side_effect=lookup) as read:
                        blocked = case.call("switch_payment", **request)
                        read.assert_called_once()
                    self.assertTrue(blocked.get("payment_replacement_blocked"))
                    self.assertFalse(blocked.get("confirmed"))
                    self.assertNotIn("recovery", case.app.store.read()["pending_checkout"])
                    if status == "ACCEPTED":
                        case.app = Application(StateStore(case.temp.name, case.settings), case.merchant, case.browser)
                        case.app._now = lambda: case.now
                        self.assertTrue(case.call("switch_payment", **request)["payment_replacement_blocked"])
                    self.assertEqual(case.browser.clicks, 0)

    def test_explicit_switch_after_lost_tab_requires_fresh_review_and_rechecks_activity(self):
        case = payment.RecoveryTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with case.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_expiry_gateway_digest")
            pending.update(vipps_request_attempted_at=case.now.isoformat(), vipps_request_status="sent")
        with self.assertRaisesRegex(HouseholdError, "positively closed"):
            case.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        review = case.call("switch_payment", confirmation_id="original", checkout_payment={"method": "saved_card"})
        self.assertIn("may still be open", review["summary"]["payment_warning"])
        self.assertEqual(case.browser.clicks, 0)
        case.browser.vipps_request_state = "sent"
        with self.assertRaisesRegex(HouseholdError, "Vipps request active"):
            case.call("confirm", confirmation_id=review["confirmation_id"])
        self.assertEqual(case.browser.clicks, 0)

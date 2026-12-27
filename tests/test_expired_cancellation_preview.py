"""An expired Oda cancellation preview must not strand its original payment."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import HouseholdError, StateStore
from retail_order_evidence import prior_ids
from service import Application
import test_checkout_cancellation_boundaries as boundaries
import test_payment_abort as abort
import test_payment_recovery as recovery
import test_pending_order_cancellation as addition
import test_retail_checkout_attribution as attribution


class ExpiredCancellationPreviewTests(unittest.TestCase):
    def fixture(self, case=recovery.RecoveryTests):
        example = case()
        example.setUp()
        self.addCleanup(example.doCleanups)
        self.flow = getattr(example, "flow", example)
        self.app = self.flow.app
        self.shop = self.flow.merchant
        self.browser = self.flow.browser
        if case is recovery.RecoveryTests:
            self.browser.review_cancellation = lambda *args, **kwargs: {
                "available": True, "consequence": None, "binding": {
                    "account_reference_digest": "a" * 64, "receipt_address": "Example street 1"}}
        elif case is abort.PaymentAbortTests:
            example.abort()
            self.browser.checkout_payment_failure = Mock(return_value=None)
            self.browser.checkout_payment_authentication = Mock(return_value=None)
        self.browser.submit_cancellation = Mock(side_effect=AssertionError("unexpected cancellation"))
        self.preview = self.cancel("prepare")["confirmation_id"]
        self.initial = self.app.store.read()

    def cancel(self, action, **kwargs):
        return self.app.handle({"operation": "orders", "action": "cancel_" + action, "order_id": "order-1", **kwargs})

    def restart(self):
        self.app = self.flow.app = Application(StateStore(self.flow.temp.name, self.flow.settings), self.shop, self.browser)
        self.app._now = lambda: self.flow.now

    def test_reconcile_closes_only_the_preview_then_offers_read_only_receipt_review(self):
        self.fixture()
        with self.app.store.locked() as state:
            self.app._bind_protected_request(state, "cancellation", "original-intent", self.preview, target_id="order-1")
        self.flow.now += timedelta(days=5)
        self.shop.status = "delivered"
        self.shop.order["products"][0]["quantity"] = 2
        self.restart()
        before = self.app.store.read()
        with self.assertRaisesRegex(HouseholdError, "changed"):
            self.flow.call("review_retirement", confirmation_id="original")
        action = self.app.handle({"operation": "status"})["workflow"]["next_action"]
        self.assertEqual(action["arguments"], {"action": "reconcile", "confirmation_id": "original"})
        self.assertEqual(before, self.app.store.read())
        result = self.flow.call(**action["arguments"])
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["next_action"]["action"], "review_retirement")
        after = self.app.store.read()
        self.assertIsNone(after["pending_cancellation"])
        self.assertEqual(after["pending_checkout"], before["pending_checkout"])
        self.assertTrue(self.flow.call("review_retirement", confirmation_id="original")["retirement_available"])
        self.assertEqual(after, self.app.store.read())
        self.restart()
        self.app.confirmation_policy = "standing"
        with patch.object(self.shop, "call", side_effect=AssertionError("replay must stay local")):
            for action, args in (("confirm", {"confirmation_id": self.preview}),
                                 ("reconcile", {"confirmation_id": self.preview}),
                                 ("submit", {"idempotency_key": "original-intent"})):
                receipt = self.cancel(action, **args)
                self.assertEqual(receipt["status"], "not_dispatched")
                self.assertEqual(receipt["checkout_confirmation_id"], "original")
                self.assertFalse(receipt["cancelled"])
                self.assertFalse(receipt["retry_allowed"])
        self.assertEqual(self.browser.clicks, 0)

    def test_exact_recovery_child_and_expiry_boundary_survive_a_failed_read(self):
        self.fixture(abort.PaymentAbortTests)
        token = self.initial["pending_checkout"]["recovery"]["confirmation_id"]
        self.flow.now += timedelta(minutes=30)
        with self.assertRaises(HouseholdError):
            self.flow.call("reconcile", confirmation_id="original")
        self.assertEqual(self.initial, self.app.store.read())
        action = self.app.handle({"operation": "status"})["workflow"]["next_action"]
        self.assertEqual(action["arguments"], {"action": "reconcile", "confirmation_id": token})
        with patch.object(self.shop, "call", side_effect=HouseholdError("merchant unavailable")):
            with self.assertRaisesRegex(HouseholdError, "merchant unavailable"):
                self.flow.call(**action["arguments"])
        self.restart()
        self.assertEqual(self.app.store.read()["pending_checkout"], self.initial["pending_checkout"])
        receipt = self.cancel("confirm", confirmation_id=self.preview)
        self.assertEqual(receipt["checkout_confirmation_id"], token)
        self.assertFalse(self.flow.call(**action["arguments"])["confirmed"])
        self.assertEqual(self.browser.clicks, 0)

    def test_active_malformed_ambiguous_or_dispatched_preview_remains_locked(self):
        self.fixture()
        with self.assertRaises(HouseholdError):
            self.flow.call("reconcile", confirmation_id="original")
        self.assertEqual(self.app.store.read(), self.initial)
        self.flow.now += timedelta(hours=1)
        wrong_account = deepcopy(self.initial["pending_cancellation"]["browser"])
        wrong_account["binding"]["account_reference_digest"] = "b" * 64
        for change in ({"status": "clicking"}, {"status": "uncertain"}, {"attempted_at": "earlier"},
                       {"checkout_confirmation_id": "other"}, {"order_id": "other"}, {"checkout_digest": "a" * 64},
                       {"expires_at": "2026-09-01T09:00:00"}, {"expires_at": "invalid"},
                       {"before": {}}, {"browser": {"available": True}}, {"browser": wrong_account},
                       {"confirmation_id": "original"}):
            with self.subTest(change=change):
                with self.app.store.locked() as state:
                    state["pending_cancellation"] = {**self.initial["pending_cancellation"], **change}
                before = self.app.store.read()
                with self.assertRaises(HouseholdError):
                    self.flow.call("reconcile", confirmation_id="original")
                self.assertEqual(self.app.store.read(), before)
        with self.app.store.locked() as state:
            state["pending_cancellation"] = self.initial["pending_cancellation"]
            state["pending_checkout"]["candidate_binding_ambiguous"] = True
            state["pending_cancellation"]["checkout_digest"] = self.app._checkout_cancellation_digest(state["pending_checkout"])
        before = self.app.store.read()
        with self.assertRaises(HouseholdError):
            self.flow.call("reconcile", confirmation_id="original")
        self.assertEqual(self.app.store.read(), before)

    def test_conflicting_request_or_existing_result_cannot_be_overwritten(self):
        self.fixture()
        self.flow.now += timedelta(hours=1)
        for conflict in ("request", "receipt"):
            with self.subTest(conflict=conflict):
                with self.app.store.locked() as state:
                    if conflict == "request":
                        self.app._bind_protected_request(state, "cancellation", "other", self.preview, target_id="other")
                    else:
                        state["protected_requests"].clear()
                        self.app._store_protected_result(state, self.preview, "cancellation", {"cancelled": True},
                                                         target_id="order-1")
                before = self.app.store.read()
                with self.assertRaises(HouseholdError):
                    self.flow.call("reconcile", confirmation_id="original")
                self.assertEqual(self.app.store.read(), before)

    def test_addition_must_still_match_its_change_and_never_replays_it(self):
        self.fixture(addition.PendingAdditionCancellationTests)
        self.flow.now += timedelta(hours=1)
        with self.app.store.locked() as state:
            state["order_change"]["order_id"] = "other"
        before = self.app.store.read()
        with self.assertRaises(HouseholdError):
            self.flow.call("reconcile", confirmation_id="original")
        self.assertEqual(self.app.store.read(), before)
        with self.app.store.locked() as state:
            state["order_change"] = self.initial["order_change"]
        self.assertFalse(self.flow.call("reconcile", confirmation_id="original")["confirmed"])
        state = self.app.store.read()
        self.assertIsNone(state["pending_cancellation"])
        self.assertEqual(state["order_change"], self.initial["order_change"])
        self.assertEqual(state["pending_checkout"], self.initial["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_due_email_cannot_discard_a_bound_preview_or_its_standing_key(self):
        self.fixture(addition.PendingAdditionCancellationTests)
        self.flow.now += timedelta(hours=1)
        with self.app.store.locked() as state:
            self.app._bind_protected_request(state, "cancellation", "intent", self.preview, target_id="order-1")
            state["email_jobs"] = [{"status": "pending", "provider": "oda", "order_id": "order-1",
                                    "trigger": "after_purchase", "menu_snapshot": {"order_id": "order-1"},
                                    "recipient_snapshot": "synthetic@example.test"}]
        for change in ({}, {"checkout_digest": "invalid"}, {"attempted_at": "earlier"}):
            with self.subTest(change=change):
                with self.app.store.locked() as state:
                    state["pending_cancellation"] = {**self.initial["pending_cancellation"], **change}
                before = self.app.store.read()
                due = self.app.handle({"operation": "email", "action": "due", "order_id": "order-1"})
                self.assertEqual(due, {"send": False, "reason": "order cancellation is pending"})
                self.assertEqual(before, self.app.store.read())

    def test_due_email_keeps_an_expired_cancellation_without_a_token_or_order_evidence(self):
        example = boundaries.CheckoutCancellationBoundaries()
        example.setUp()
        self.addCleanup(example.doCleanups)
        with example.store.locked() as state:
            state["pending_cancellation"] = {"order_id": "old", "status": "awaiting_confirmation",
                                             "expires_at": "2000-01-01T00:00:00+00:00"}
            state["email_jobs"] = [{"status": "pending", "provider": "oda", "order_id": "old",
                                    "trigger": "after_purchase", "menu_snapshot": {"order_id": "old"},
                                    "recipient_snapshot": "synthetic@example.test"}]
        before = example.store.read()
        due = example.app.handle({"operation": "email", "action": "due", "order_id": "old"})
        self.assertEqual(due, {"send": False, "reason": "order cancellation is pending"})
        self.assertEqual(before, example.store.read())

    def test_checkout_prepare_retains_unbound_order_identity_and_replays_its_standing_key(self):
        example = boundaries.CheckoutCancellationBoundaries()
        example.setUp()
        self.addCleanup(example.doCleanups)
        token = example.cancel("prepare", order_id="old")["confirmation_id"]
        with example.store.locked() as state:
            example.app._bind_protected_request(state, "cancellation", "intent", token, target_id="old")
        example.clock.return_value += timedelta(hours=1)
        example.checkout("prepare")
        example.restart()
        state = example.store.read()
        self.assertIsNone(state["pending_cancellation"])
        self.assertIn("old", prior_ids(state, state["pending_checkout"]))
        example.app.confirmation_policy = "standing"
        with patch.object(example.oda, "call", side_effect=AssertionError("replay must stay local")):
            receipt = example.cancel("submit", order_id="old", idempotency_key="intent")
        self.assertEqual(receipt["status"], "not_dispatched")
        self.assertEqual(receipt["confirmation_id"], token)
        self.assertEqual(receipt["order_id"], "old")
        self.assertNotIn("checkout_confirmation_id", receipt)
        self.assertEqual((example.browser.checkout_clicks, example.browser.cancel_clicks), (0, 0))

    def test_reprepare_on_merchant_cancellation_archives_only_the_expired_preview(self):
        self.fixture()
        with self.app.store.locked() as state:
            self.app._bind_protected_request(state, "cancellation", "intent", self.preview, target_id="order-1")
        self.shop.status = "cancelled"
        started = self.flow.now
        for elapsed, change in ((0, {}), (60, {"checkout_digest": "other"}), (60, {"attempted_at": "earlier"})):
            with self.subTest(elapsed=elapsed, change=change):
                self.flow.now = started + timedelta(minutes=elapsed)
                with self.app.store.locked() as state:
                    state["pending_cancellation"] = {**self.initial["pending_cancellation"], **change}
                before = self.app.store.read()
                with self.assertRaises(HouseholdError):
                    self.cancel("prepare")
                self.assertEqual(before, self.app.store.read())
        with self.app.store.locked() as state:
            state["pending_cancellation"] = self.initial["pending_cancellation"]
        self.assertTrue(self.cancel("prepare")["cancelled"])
        self.restart()
        state = self.app.store.read()
        self.assertIsNone(state["pending_checkout"])
        self.assertIsNone(state["pending_cancellation"])
        self.assertTrue(state["protected_results"]["original"]["result"]["cancelled"])
        self.app.confirmation_policy = "standing"
        with patch.object(self.shop, "call", side_effect=AssertionError("replay must stay local")):
            receipt = self.cancel("submit", idempotency_key="intent")
        self.assertEqual(receipt["status"], "not_dispatched")
        self.assertEqual(receipt["checkout_confirmation_id"], "original")
        self.assertFalse(receipt["cancelled"])
        self.assertFalse(receipt["retry_allowed"])
        self.assertEqual(self.browser.clicks, 0)

    def test_replacing_an_unbound_review_cannot_turn_the_old_order_into_a_new_purchase(self):
        example = attribution.RetailCheckoutAttributionTests()
        for provider in example.providers:
            for expired in (False, True):
                with self.subTest(provider=provider, expired=expired), example.shopping(provider):
                    first = example.receipt["orderNumber"]
                    example.shop.orders.append(deepcopy(example.receipt))
                    request = {"operation": "orders", "action": "cancel_prepare", "order_id": first}
                    token = example.app.handle(request)["confirmation_id"]
                    if expired:
                        with example.app.store.locked() as state:
                            state["pending_cancellation"]["expires_at"] = "2000-01-01T00:00:00+00:00"
                    old = example.shop.orders.pop()
                    example.shop.orders.append({**deepcopy(old), "orderNumber": "123457"})
                    example.app.handle({**request, "order_id": "123457"})
                    example.restart()
                    before = example.app.store.read()
                    with self.assertRaisesRegex(HouseholdError, "does not match the prepared order"):
                        example.app.handle({**request, "action": "cancel_confirm", "confirmation_id": token})
                    self.assertEqual(before, example.app.store.read())
                    self.assertEqual(before["protected_results"][token]["result"]["status"], "not_dispatched")
                    example.dispatch()
                    example.shop.orders.append(old)
                    example.restart()
                    example.assert_held()
                    self.assertEqual(example.browser.cancel_clicks, 0)

    def test_renewing_an_expired_bound_review_preserves_the_original_intent(self):
        self.fixture()
        self.flow.now += timedelta(hours=1)
        with self.app.store.locked() as state:
            self.app._bind_protected_request(state, "cancellation", "intent", self.preview, target_id="order-1")
        new = self.cancel("prepare")["confirmation_id"]
        self.assertNotEqual(new, self.preview)
        self.restart()
        self.app.confirmation_policy = "standing"
        receipt = self.cancel("submit", idempotency_key="intent")
        self.assertEqual(receipt["status"], "not_dispatched")
        self.assertEqual(receipt["checkout_confirmation_id"], "original")
        self.assertEqual(receipt["original_confirmation_id"], "original")
        state = self.app.store.read()
        self.assertEqual(state["pending_cancellation"]["confirmation_id"], new)
        self.assertEqual(state["pending_checkout"], self.initial["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

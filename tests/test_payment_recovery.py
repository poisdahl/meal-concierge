"""Recover one merchant order through Application and a reopened on-disk journal."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import StateStore, HouseholdError, CheckoutPreconditionError, cart_summary
from service import Application
from oda_browser import RecoveryClickNotDispatchedError, _oda_checkout_amounts_minor

CART = {"items": [{"product_id": "67626", "name": "Wholegrain pasta", "quantity": 1, "price": 16.70}],
        "count": 1, "totalGrossAmount": 246.40,
        "deliverySlot": {"name": "Lør 12. september 07:00 - 13:00"}, "deliveryAddress": "Example street 1"}
AMOUNTS = {"product_subtotal": 16.70, "delivery_price": 19.0, "discounts": None,
           "deposits": None, "bags": 11.70, "other_fees": {"Tillegg for mindre bestilling": 199.0}, "provider_total": 246.40}


class Merchant:
    provider = "oda"

    def __init__(self):
        self.status = "unpaid_order"
        self.order = {"orderNumber": "order-1", "currency": "NOK", "grossAmount": 246.4,
                      "products": deepcopy(CART["items"]), "deliveryDate": "2026-09-12",
                      "deliverySlotDisplay": "Lør 12. september 07:00 - 13:00"}
        self.calls = []

    def probe(self, **kwargs):
        return {"server": {"name": "Synthetic merchant"}, "tool_count": 3}

    def call(self, name, arguments, **kwargs):
        self.calls.append(name)
        if name == "get_orders":
            return {"orders": [deepcopy(self.order)]}
        if name == "get_order":
            assert arguments["order_number"] == self.order["orderNumber"]
            return deepcopy(self.order)
        if name == "order_tracking":
            return {"orderNumber": self.order["orderNumber"], "status": self.status}
        if name == "product_search":
            return {"provider": "oda", "products": []}
        raise AssertionError("Recovery must not access or recreate the cart: " + name)


class MerchantBrowser:
    def __init__(self, merchant):
        self.merchant = merchant
        self.clicks = 0
        self.lost_response = False
        self.precondition_failure = False
        self.review_change = None
        self._payment_state = "unknown"
        self.payment_started_page = False
        self.vipps_request_state = "unknown"
        self.recovery_surface = "unknown"
        self.binding_reads = 0

    def review_payment_recovery(self, cart, order_id, *, payment, expected_binding, **kwargs):
        self.recovery_surface = "retry"
        review = {"order_id": order_id, "binding": deepcopy(expected_binding), "payment_choice": deepcopy(payment),
                  "payment_display": "Vipps" if payment["method"] == "vipps" else "•••• 1234", "amounts_minor": _oda_checkout_amounts_minor(AMOUNTS)}
        if self.review_change:
            self.review_change(review)
        return review

    def submit_payment_recovery(self, cart, review, before_click, **kwargs):
        if self.precondition_failure:
            raise CheckoutPreconditionError("merchant review changed")
        self.recovery_surface = "retry"
        before_click()
        if self.recovery_surface != "retry":
            raise CheckoutPreconditionError("recovery navigation changed before click")
        self.clicks += 1
        if self.lost_response:
            raise HouseholdError("response lost after dispatch")
        self.merchant.status = "paid_and_modifiable"

    def read_order_binding(self, order_id, order, *, expected_binding, **kwargs):
        self.binding_reads += 1
        self.recovery_surface = "order"
        return expected_binding

    def order_payment_state(self, order_id, **kwargs):
        self.recovery_surface = "order"
        return {"status": self.payment_state, "payment_started_page": self.payment_started_page}

    @property
    def payment_state(self):
        return self._payment_state

    @payment_state.setter
    def payment_state(self, status):
        self._payment_state = status
        # Most older fixtures model the original verified page. Tests for a
        # bare retry control explicitly set payment_started_page=False.
        self.payment_started_page = status in {"retry_available", "payment_started"}

    def checkout_vipps_request_state(self, context, **kwargs):
        self.recovery_surface = "vipps"
        return {"status": self.vipps_request_state}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.merchant = Merchant()
        self.browser = MerchantBrowser(self.merchant)
        self.settings = {"provider": "oda", "household": "Synthetic", "checkout_payment": {"method": "vipps"}}
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.now = datetime(2026, 9, 9, 20, tzinfo=timezone.utc)
        self.app._now = lambda: self.now
        with self.app.store.locked() as state:
            state["pending_checkout"] = {
                "confirmation_id": "original", "status": "uncertain",
                "expires_at": "2026-09-09T18:00:00+00:00", "cart": deepcopy(CART),
                "summary": {**cart_summary(CART), "payment_method": "vipps"}, "orders_before": {"orders": []},
                "browser_review": {"account_reference_digest": "a" * 64, "payment_display": "Vipps", "amounts": deepcopy(AMOUNTS)},
                "checkout_payment": deepcopy(state["checkout_payment"]), "order_change": None,
                "vipps_request_status": "expired",
                "vipps_request_context": {"tab_id": "original-vipps-tab", "order_id": None,
                                          "expected_total": 24640, "gateway_url_digest": "a" * 64},
                "vipps_expiry_gateway_digest": "a" * 64,
                "unpaid_order_id": "order-1",
                "unpaid_order_binding_source": "oda_checkout_pay_response",
            }
            state["pending_checkout"]["summary"]["delivery"]["slot"] = {
                "slot_ref": "oda:2026-09-12:70", "provider_slot_id": 70,
                "start_at": "2026-09-12T05:00:00Z", "end_at": "2026-09-12T11:00:00Z",
                "price_kind": "exact", "price_ore": 1900, "selected": True,
            }
        self.original = self.app.store.read()["pending_checkout"]

    def call(self, action, **kwargs):
        if action == "prepare" and kwargs.get("recovery") and kwargs.get("order_id"):
            kwargs.setdefault("confirmation_id", "original")
            kwargs.setdefault("vipps_request_not_received", True)
        return self.app.handle({"operation": "checkout", "action": action, **kwargs})

    def prepare(self):
        return self.call("prepare", recovery=True)

    def test_discard_unsubmitted_recovery_restores_original_once_across_restart(self):
        review = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        token = review["confirmation_id"]
        with self.assertRaises(HouseholdError):
            self.call("discard_review", confirmation_id="original")
        receipt = self.call("discard_review", confirmation_id=token)
        self.assertEqual(receipt["active_confirmation_id"], "original")
        self.assertEqual(self.app.store.read()["pending_checkout"]["status"], "uncertain")
        self.assertNotIn("recovery", self.app.store.read()["pending_checkout"])
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.assertEqual(self.call("discard_review", confirmation_id=token), {**receipt, "idempotent": True})
        self.assertEqual(self.call("confirm", confirmation_id=token), {**receipt, "idempotent": True})
        self.assertEqual(self.browser.clicks, 0)

    def prepare_saved_card_to_vipps_recovery(self):
        with self.app.store.locked() as state:
            state["checkout_payment"] = {"method": "saved_card"}
            pending = state["pending_checkout"]
            pending["checkout_payment"] = {"method": "saved_card"}
            pending["browser_review"]["payment_display"] = "•••• 1234"
            pending.pop("vipps_request_status", None)
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_binding_source", None)
        prepared = self.call("prepare", recovery=True, checkout_payment={"method": "vipps"})

        def submit(_cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            context = {
                "tab_id": "vipps-tab", "expected_total": 24640,
                "gateway_url_digest": "a" * 64, "order_id": review["order_id"],
            }
            kwargs["before_vipps_request"](context)
            return {"vipps_request_sent": True, "vipps_request_context": context}

        self.browser.submit_payment_recovery = submit
        self.browser.checkout_vipps_request_state = lambda *args, **kwargs: {"status": "sent"}
        waiting = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(waiting["payment_request_sent"])
        self.assertEqual(
            self.app.store.read()["pending_checkout"]["recovery"]["vipps_request_context"]["order_id"],
            "order-1",
        )
        return prepared

    def test_saved_card_to_vipps_recovery_confirms_the_response_bound_order(self):
        prepared = self.prepare_saved_card_to_vipps_recovery()
        self.merchant.status = "paid_and_modifiable"
        result = self.call("reconcile", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["order_id"], "order-1")

    def test_saved_card_to_vipps_recovery_accepts_positive_expiry(self):
        prepared = self.prepare_saved_card_to_vipps_recovery()
        self.browser.checkout_vipps_request_state = lambda *args, **kwargs: {"status": "expired"}
        result = self.call("reconcile", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["payment_request_expired"])
        self.assertTrue(result["payment_failed"])
        self.assertTrue(result["recovery_preparation_available"])

    def prepare_after_expired_exact_vipps_recovery(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"

        first = self.call("prepare", recovery=True, order_id="order-1")

        def submit(_cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            kwargs["before_vipps_request"]({
                "tab_id": "vipps-tab", "expected_total": 24640,
                "gateway_url_digest": "a" * 64, "order_id": review["order_id"],
            })
            return {"vipps_request_sent": True}

        self.browser.submit_payment_recovery = submit
        self.assertTrue(self.call(
            "confirm", confirmation_id=first["confirmation_id"],
        )["payment_request_sent"])

        self.browser.vipps_request_state = "expired"
        expired = self.call("reconcile", confirmation_id=first["confirmation_id"])
        self.assertTrue(expired["payment_request_expired"])
        self.assertTrue(expired["recovery_preparation_available"])

        return self.call("prepare", recovery=True)

    def test_expired_exact_vipps_recovery_survives_review_expiry(self):
        fresh = self.prepare_after_expired_exact_vipps_recovery()
        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["prior_vipps_request_status"], "expired")

        self.now += timedelta(minutes=21)
        with self.assertRaisesRegex(HouseholdError, "confirmation expired"):
            self.call("confirm", confirmation_id=fresh["confirmation_id"])

        successor = self.call("prepare", recovery=True)
        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["prior_vipps_request_status"], "expired")

        waiting = self.call("confirm", confirmation_id=successor["confirmation_id"])
        self.assertTrue(waiting["payment_request_sent"])
        self.assertEqual(self.browser.clicks, 2)

    def test_expired_exact_vipps_recovery_survives_dietary_reprepare(self):
        fresh = self.prepare_after_expired_exact_vipps_recovery()
        with self.app.store.locked() as state:
            state["profile"]["diet"]["allergies_or_sensitivities"] = ["mustard"]

        reprepared = self.call("confirm", confirmation_id=fresh["confirmation_id"])
        self.assertTrue(reprepared["reprepared"])
        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["prior_vipps_request_status"], "expired")
        self.assertEqual(self.browser.clicks, 1)

        findings = reprepared["summary"]["dietary_assessment"]["findings"]
        waiting = self.call(
            "confirm", confirmation_id=reprepared["confirmation_id"],
            dietary_review=[finding["finding_id"] for finding in findings],
        )
        self.assertTrue(waiting["payment_request_sent"])
        self.assertEqual(self.browser.clicks, 2)

    def test_same_order_recovery_and_both_confirmation_replays(self):
        prepared = self.prepare()
        self.assertEqual(prepared["order_id"], "order-1")
        self.assertNotEqual(prepared["confirmation_id"], "original")
        self.assertEqual(self.browser.clicks, 0)
        saved = self.app.store.read()["pending_checkout"]
        self.assertEqual({k: v for k, v in saved.items() if k != "recovery"}, self.original)
        self.assertFalse(self.call("confirm", confirmation_id="original")["confirmed"])
        self.assertEqual(self.browser.clicks, 0)
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["order_id"], "order-1")
        for key in ("original", prepared["confirmation_id"]):
            self.assertTrue(self.call("confirm", confirmation_id=key)["idempotent"])
            self.assertTrue(self.call("reconcile", confirmation_id=key)["confirmed"])
        self.assertEqual(self.browser.clicks, 1)
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        self.assertNotIn("get_cart", self.merchant.calls)

    def test_prefence_sent_error_remains_locked(self):
        prepared = self.prepare()

        def already_sent(_cart, _review, before_click, **_kwargs):
            before_click()
            self.browser.clicks += 1
            raise HouseholdError("request was already sent")

        self.browser.submit_payment_recovery = already_sent
        with self.assertRaisesRegex(HouseholdError, "already sent"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])

        reconciled = self.call("reconcile", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(reconciled["awaiting_user_payment"])
        self.assertEqual(reconciled["payment_request_state"], "unknown")
        self.assertFalse(reconciled["retry_allowed"])
        recovery = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertIsNone(recovery.get("vipps_request_status"))
        self.assertNotIn("payment_failure", recovery)
        self.assertEqual(self.browser.clicks, 1)

    def test_exact_owner_report_accepts_the_paid_tracking_conflict(self):
        for tracking_status in ("paid_and_modifiable", "paid_and_not_modifiable"):
            for page_state in ("retry_available", "payment_started"):
                with self.subTest(tracking_status=tracking_status, page_state=page_state):
                    with self.app.store.locked() as state:
                        state["pending_checkout"] = deepcopy(self.original)
                        pending = state["pending_checkout"]
                        pending["status"] = "awaiting_user_payment"
                        pending.pop("vipps_request_status")
                        pending.pop("vipps_request_context", None)
                        pending.pop("vipps_expiry_gateway_digest", None)
                        pending.pop("unpaid_order_id")
                        pending.pop("unpaid_order_binding_source")
                    self.merchant.status = tracking_status
                    self.browser.payment_state = page_state
                    self.browser.payment_started_page = True

                    prepared = self.call("prepare", recovery=True, order_id="order-1")

                    self.assertTrue(prepared["recovery"])
                    self.assertEqual(prepared["order_id"], "order-1")
                    self.assertEqual(self.browser.clicks, 0)

    def test_paid_tracking_without_the_exact_payment_started_page_stays_locked(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["status"] = "awaiting_user_payment"
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.merchant.status = "paid_and_not_modifiable"
        self.browser.payment_state = "retry_available"
        self.browser.payment_started_page = False

        with self.assertRaisesRegex(HouseholdError, "payment-started page"):
            self.call("prepare", recovery=True, order_id="order-1")

        self.assertEqual(self.browser.clicks, 0)
        pending = self.app.store.read()["pending_checkout"]
        self.assertNotIn("unpaid_order_id", pending)
        self.assertNotIn("unpaid_order_binding_source", pending)

    def test_exact_retry_order_recovers_after_tracking_converges_to_unpaid(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        self.browser.payment_started_page = True

        prepared = self.call("prepare", recovery=True, order_id="order-1")

        self.assertTrue(prepared["recovery"])
        self.assertEqual(prepared["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 0)

    def test_contextless_retry_control_without_payment_started_proof_cannot_prepare(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        self.browser.payment_started_page = False

        with self.assertRaisesRegex(HouseholdError, "payment-started page"):
            self.call("prepare", recovery=True, order_id="order-1")

        self.assertEqual(self.browser.clicks, 0)
        self.assertNotIn("recovery", self.app.store.read()["pending_checkout"])

    def test_payment_started_proof_is_rechecked_before_recovery_dispatch(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        self.browser.payment_started_page = True
        prepared = self.call("prepare", recovery=True, order_id="order-1")
        self.browser.payment_started_page = False

        with self.assertRaisesRegex(HouseholdError, "payment-started page"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])

        self.assertEqual(self.browser.clicks, 0)
        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["status"], "awaiting_confirmation")

    def test_paid_tracking_exception_is_rechecked_before_recovery_dispatch(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["status"] = "awaiting_user_payment"
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        prepared = self.call("prepare", recovery=True, order_id="order-1")
        self.merchant.status = "paid_and_not_modifiable"
        self.browser.payment_started_page = False

        with self.assertRaisesRegex(HouseholdError, "payment-started page"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])

        self.assertEqual(self.browser.clicks, 0)
        self.assertEqual(self.app.store.read()["pending_checkout"]["recovery"]["status"],
                         "awaiting_confirmation")

    def legacy_original(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["status"] = "awaiting_user_payment"
            for key in ("vipps_request_status", "vipps_request_context", "vipps_expiry_gateway_digest",
                        "unpaid_order_id", "unpaid_order_binding_source"):
                pending.pop(key, None)
        self.browser.payment_state = "retry_available"
        self.browser.payment_started_page = True

    def test_legacy_reconcile_exposes_non_submitting_recovery_then_same_order_card_review(self):
        self.legacy_original()
        before = deepcopy(self.app.store.read()["pending_checkout"])
        result = self.call("reconcile", confirmation_id="original")
        self.assertFalse(result["retry_allowed"])
        self.assertTrue(result["recovery_review_requires_owner_report"])
        self.assertEqual(result["payment_request_state"], "unknown")
        self.assertNotIn("payment_dispatched", result)
        self.assertNotIn("payment_failed", result)
        next_action = result["next_action"]
        self.assertEqual(next_action, {"operation": "checkout", "action": "prepare",
                         "recovery": True, "order_id": "order-1", "confirmation_id": "original"})
        # Only the observed identity survives. It confers no authority to pay.
        self.assertEqual(self.app.store.read()["pending_checkout"], {**before, "retail_candidate_ids": ["order-1"]})
        with self.assertRaises(HouseholdError):
            self.app.handle(next_action)
        prepared = self.app.handle({**next_action, "vipps_request_not_received": True,
                                   "checkout_payment": {"method": "saved_card"}})
        self.assertTrue(prepared["recovery"])
        self.assertEqual(prepared["order_id"], "order-1")
        self.assertEqual(prepared["summary"]["payment_method"], "saved_card")
        self.assertEqual(self.browser.clicks, 0)
        self.assertNotEqual(prepared["confirmation_id"], "original")

    def test_legacy_recovery_hint_does_not_override_request_or_replacement_evidence(self):
        self.legacy_original()
        original = deepcopy(self.app.store.read()["pending_checkout"])
        variants = [{"vipps_request_status": status} for status in
                    ("prepared", "unknown", "dispatching", "sent", "expired", "not_sent")]
        variants += [{key: value} for key, value in (
            ("vipps_request_context", {"tab_id": "retained"}),
            ("vipps_request_attempted_at", self.now.isoformat()),
            ("payment_requested_at", self.now.isoformat()),
            ("owner_vipps_approval_completed_at", self.now.isoformat()),
            ("automatic_checkout", True),
            ("payment_failure", {"payment_failed": True}),
            ("payment_switch", {"status": "unknown"}),
            ("unpaid_order_binding_source", "oda_checkout_pay_response"),
        )]
        for patch in variants:
            with self.subTest(patch=patch):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = {**deepcopy(original), **patch}
                result = self.call("reconcile", confirmation_id="original")
                self.assertNotIn("recovery_review_requires_owner_report", result)
        with self.app.store.locked() as state:
            state["pending_checkout"] = deepcopy(original)
        prepared = self.call("prepare", recovery=True, order_id="order-1")
        result = self.call("reconcile", confirmation_id=prepared["confirmation_id"])
        self.assertNotIn("recovery_review_requires_owner_report", result)
        self.assertEqual(self.browser.clicks, 0)

    def test_manual_payment_report_suppresses_legacy_recovery_hint(self):
        self.legacy_original()
        with self.app.store.locked() as state:
            state["pending_checkout"]["unpaid_order_id"] = "order-1"
            state["pending_checkout"]["unpaid_order_binding_source"] = "oda_retry_available_page"
        result = self.call("reconcile", confirmation_id="original", owner_payment_completed=True)
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["retry_allowed"])
        self.assertNotIn("recovery_review_requires_owner_report", result)
        self.assertNotIn("next_action", result)
        self.assertEqual(self.browser.clicks, 0)

    def test_legacy_recovery_hint_requires_matching_unpaid_order(self):
        self.legacy_original()
        for patch in ({"grossAmount": 247.4}, {"products": []}):
            before = deepcopy(self.merchant.order)
            self.merchant.order.update(patch)
            result = self.call("reconcile", confirmation_id="original")
            self.assertNotIn("recovery_review_requires_owner_report", result)
            self.merchant.order = before
        self.assertEqual(self.browser.clicks, 0)

    def test_exact_retry_requires_owner_no_request_report_and_original_confirmation(self):
        request = {
            "operation": "checkout", "action": "prepare", "recovery": True,
            "order_id": "order-1",
        }
        for changes in ({}, {"vipps_request_not_received": True}, {
                "vipps_request_not_received": True, "confirmation_id": "other"}):
            with self.subTest(changes=changes), self.assertRaises(HouseholdError):
                self.app.handle({**request, **changes})

        self.assertEqual(self.browser.clicks, 0)

    def test_order_id_is_rejected_outside_exact_recovery_or_terminal_replay(self):
        requests = (
            {"action": "confirm", "confirmation_id": "original"},
            {"action": "reconcile", "confirmation_id": "original"},
            {"action": "submit", "idempotency_key": "new-intent"},
        )
        for request in requests:
            with self.subTest(action=request["action"]), self.assertRaisesRegex(
                    HouseholdError, "only for exact-order recovery"):
                self.call(order_id="order-1", **request)

    def test_exact_retry_records_owner_report_on_the_fresh_confirmation(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"

        prepared = self.call("prepare", recovery=True, order_id="order-1")

        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["confirmation_id"], prepared["confirmation_id"])
        self.assertTrue(child["owner_reported_no_vipps_request"])
        self.assertEqual(child["original_confirmation_id"], "original")

    def test_exact_retry_dietary_drift_requires_fresh_owner_evidence(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        prepared = self.call("prepare", recovery=True, order_id="order-1")
        with self.app.store.locked() as state:
            state["profile"]["diet"]["allergies_or_sensitivities"] = ["mustard"]

        with self.assertRaisesRegex(HouseholdError, "prepare exact recovery again"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])

        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["confirmation_id"], prepared["confirmation_id"])
        self.assertTrue(child["owner_reported_no_vipps_request"])
        self.assertEqual(child["original_confirmation_id"], "original")
        self.assertEqual(self.browser.clicks, 0)

    def test_exact_retry_page_recovery_can_use_saved_card_after_no_request(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"

        prepared = self.call("prepare", recovery=True, order_id="order-1",
                             checkout_payment={"method": "saved_card"})
        self.assertEqual(prepared["summary"]["payment_method"], "saved_card")
        self.assertEqual(prepared["order_id"], "order-1")
        self.assertEqual(self.app.store.read()["checkout_payment"]["method"], "vipps")
        self.assertEqual(self.browser.clicks, 0)
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(self.browser.clicks, 1)
        self.assertFalse(result["confirmed"])
        # The retailer previously used a misleading paid status; retain that
        # distinction until the owner reports completing the actual payment.
        result = self.call("reconcile", confirmation_id=prepared["confirmation_id"],
                           owner_payment_completed=True)
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["owner_payment_completed"])
        self.assertEqual(self.browser.clicks, 1)

    def test_manual_payment_completion_reconciles_original_without_vipps_claim(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["unpaid_order_binding_source"] = "oda_retry_available_page"
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
        self.merchant.status = "paid_and_modifiable"
        self.assertFalse(self.call("reconcile", confirmation_id="original")["confirmed"])
        result = self.call("reconcile", confirmation_id="original", owner_payment_completed=True)
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["owner_payment_completed"])
        self.assertNotIn("vipps_approval_completed", result)
        self.assertEqual(result["payment"]["charge"], "unknown")
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        replay = self.call("reconcile", confirmation_id="original")
        self.assertTrue(replay["confirmed"])
        self.assertTrue(replay["owner_payment_completed"])
        self.assertEqual(replay["order_id"], result["order_id"])
        self.assertEqual(self.browser.clicks, 0)

    def test_manual_payment_report_never_overrides_unpaid_or_changed_order(self):
        for change in (
            lambda: None,
            lambda: (setattr(self.merchant, "status", "paid_and_modifiable"), self.merchant.order.update(grossAmount=247)),
            lambda: (setattr(self.merchant, "status", "paid_and_modifiable"), self.merchant.order["products"][0].update(quantity=2)),
            lambda: (setattr(self.merchant, "status", "paid_and_modifiable"), self.merchant.order.update(deliveryAddress="Different address")),
        ):
            with self.subTest(change=change):
                self.merchant.status = "unpaid_order"
                self.merchant.order = Merchant().order
                change()
                result = self.call("reconcile", confirmation_id="original", owner_payment_completed=True)
                self.assertFalse(result["confirmed"])
                self.assertIsNotNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_manual_payment_report_requires_exact_current_confirmation(self):
        for arguments in ({}, {"confirmation_id": "different"}):
            with self.subTest(arguments=arguments), self.assertRaises(HouseholdError):
                self.call("reconcile", owner_payment_completed=True, **arguments)
        prepared = self.prepare()
        with self.app.store.locked() as state:
            state["pending_checkout"]["recovery"]["status"] = "uncertain"
        with self.assertRaisesRegex(HouseholdError, "current confirmation"):
            self.call("reconcile", confirmation_id="original", owner_payment_completed=True)
        self.assertEqual(self.browser.clicks, 0)

    def test_manual_payment_completion_requires_matching_original_account(self):
        self.merchant.status = "paid_and_modifiable"
        self.browser.read_order_binding = lambda *a, **kw: {
            **kw["expected_binding"], "account_reference_digest": "b" * 64,
        }
        result = self.call("reconcile", confirmation_id="original", owner_payment_completed=True)
        self.assertFalse(result["confirmed"])
        self.assertIsNotNone(self.app.store.read()["pending_checkout"])
        with self.app.store.locked() as state:
            state["pending_checkout"]["browser_review"].pop("account_reference_digest")
        with self.assertRaisesRegex(HouseholdError, "original account binding"):
            self.call("reconcile", confirmation_id="original", owner_payment_completed=True)
        self.assertEqual(self.browser.clicks, 0)

    def test_same_order_card_review_can_follow_unknown_vipps_without_erasing_it(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["unpaid_order_binding_source"] = "oda_retry_available_page"
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {"order_id": "order-1"}
        self.browser.vipps_request_state = "sent"
        with self.assertRaisesRegex(HouseholdError, "Vipps request active"):
            self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertNotIn("recovery", self.app.store.read()["pending_checkout"])
        self.browser.vipps_request_state = "unknown"
        result = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertTrue(result["recovery"])
        self.assertEqual(result["order_id"], "order-1")
        self.assertEqual(result["summary"]["payment_method"], "saved_card")
        self.assertEqual(self.app.store.read()["pending_checkout"]["vipps_request_status"], "sent")
        self.assertEqual(self.browser.clicks, 0)
        self.assertTrue(self.call("confirm", confirmation_id=result["confirmation_id"])["confirmed"])
        self.assertEqual(self.browser.clicks, 1)

    def test_vipps_becoming_active_after_review_blocks_both_payment_methods(self):
        for method in ("saved_card", "vipps"):
            with self.subTest(method=method):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = deepcopy(self.original)
                    state["pending_checkout"]["vipps_request_status"] = "sent"
                self.browser.vipps_request_state = "unknown"
                review = self.call("prepare", recovery=True, checkout_payment={"method": method})
                self.browser.vipps_request_state = "sent"
                with self.assertRaisesRegex(HouseholdError, "Vipps request active"):
                    self.call("confirm", confirmation_id=review["confirmation_id"])
                self.assertEqual(self.browser.clicks, 0)
                self.assertEqual(self.app.store.read()["pending_checkout"]["recovery"]["status"],
                                 "awaiting_confirmation")

    def test_vipps_accepted_survives_lost_tab_and_restart_until_order_matches(self):
        with self.app.store.locked() as state:
            state["pending_checkout"]["vipps_request_status"] = "sent"
        self.browser.checkout_vipps_request_state = lambda *args, **kwargs: {
            "status": "sent", "terminal_status": "ACCEPTED"}
        result = self.call("reconcile", confirmation_id="original")
        self.assertTrue(result["payment_replacement_blocked"])
        self.assertFalse(result["awaiting_user_payment"])
        self.assertFalse(result["confirmed"])
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        self.browser.checkout_vipps_request_state = lambda *args, **kwargs: {"status": "unknown"}
        with self.assertRaisesRegex(HouseholdError, "Payment approval recorded"):
            self.prepare()
        self.assertTrue(self.call("switch_payment", confirmation_id="original",
                                 checkout_payment={"method": "saved_card"})["payment_replacement_blocked"])
        self.merchant.status = "paid_and_modifiable"
        self.assertTrue(self.call("reconcile", confirmation_id="original")["confirmed"])
        self.assertEqual(self.browser.clicks, 0)

    def test_reconcile_observes_vipps_behind_an_unused_replacement_review(self):
        prior = self.prepare_saved_card_to_vipps_recovery()
        self.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
        with self.assertRaisesRegex(HouseholdError, "positively closed"):
            self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        replacement = self.call("switch_payment", confirmation_id=prior["confirmation_id"],
                                checkout_payment={"method": "saved_card"})
        held = self.call("reconcile", confirmation_id=replacement["confirmation_id"])
        self.assertFalse(held.get("recovery_preparation_available"))
        self.assertFalse(held["retry_allowed"])
        self.browser.checkout_vipps_request_state = lambda context, **kw: {
            "status": "sent", "terminal_status": "ACCEPTED"} if context["tab_id"] == "vipps-tab" else {"status": "unknown"}
        result = self.call("reconcile", confirmation_id=replacement["confirmation_id"])
        self.assertTrue(result["payment_replacement_blocked"])
        self.assertEqual(self.app.store.read()["pending_checkout"]["vipps_accepted_confirmation_id"],
                         prior["confirmation_id"])
        self.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
        with self.assertRaisesRegex(HouseholdError, "not positively closed"):
            self.call("confirm", confirmation_id=replacement["confirmation_id"])
        self.assertEqual(self.browser.clicks, 1)

    def test_vipps_acceptance_after_intermediate_card_stop_or_lost_reply_still_blocks(self):
        for failure in ("precondition_failure", "lost_response"):
            with self.subTest(failure=failure):
                flow = RecoveryTests()
                self.addCleanup(flow.doCleanups)
                flow.setUp()
                submit = flow.browser.submit_payment_recovery
                prior = flow.prepare_saved_card_to_vipps_recovery()
                flow.browser.submit_payment_recovery = submit
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
                with self.assertRaisesRegex(HouseholdError, "positively closed"):
                    flow.prepare()
                review = flow.call("switch_payment", confirmation_id=prior["confirmation_id"],
                                   checkout_payment={"method": "saved_card"})
                setattr(flow.browser, failure, True)
                with self.assertRaises(HouseholdError):
                    flow.call("confirm", confirmation_id=review["confirmation_id"])
                setattr(flow.browser, failure, False)
                flow.app = Application(StateStore(flow.temp.name, flow.settings), flow.merchant, flow.browser)
                flow.app._now = lambda: flow.now
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {
                    "status": "sent", "terminal_status": "ACCEPTED"}
                with self.assertRaisesRegex(HouseholdError, "Vipps request active"):
                    flow.prepare()
                retained = flow.app.store.read()["pending_checkout"]
                self.assertEqual(retained["vipps_accepted_confirmation_id"], prior["confirmation_id"])
                self.assertEqual(flow.browser.clicks, 1 + int(failure == "lost_response"))

    def test_unresolved_archived_vipps_request_cannot_repeat_after_card_switch_failure(self):
        for failure in ("precondition_failure", "lost_response"):
            with self.subTest(failure=failure):
                flow = RecoveryTests()
                self.addCleanup(flow.doCleanups)
                flow.setUp()
                submit_card = flow.browser.submit_payment_recovery
                prior = flow.prepare_saved_card_to_vipps_recovery()
                submit_vipps = flow.browser.submit_payment_recovery
                flow.browser.submit_payment_recovery = submit_card
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
                review = flow.call("switch_payment", confirmation_id=prior["confirmation_id"],
                                   checkout_payment={"method": "saved_card"})
                setattr(flow.browser, failure, True)
                with self.assertRaises(HouseholdError):
                    flow.call("confirm", confirmation_id=review["confirmation_id"])
                setattr(flow.browser, failure, False)
                flow.browser.submit_payment_recovery = submit_vipps
                expected_clicks = 1 + int(failure == "lost_response")
                archived = flow.app.store.read()["protected_results"][prior["confirmation_id"]]
                self.assertEqual(archived["failed_attempt"]["vipps_request_status"], "sent")
                for restart in (False, True):
                    if restart:
                        flow.app = Application(StateStore(flow.temp.name, flow.settings), flow.merchant, flow.browser)
                        flow.app._now = lambda: flow.now
                    try:
                        retry = flow.call("prepare", recovery=True, checkout_payment={"method": "vipps"})
                        if retry.get("recovery"):
                            flow.call("confirm", confirmation_id=retry["confirmation_id"])
                    except HouseholdError as error:
                        self.assertIn("positively closed", str(error))
                    else:
                        self.assertFalse(retry.get("recovery"))
                    self.assertEqual(flow.browser.clicks, expected_clicks)
                    self.assertEqual(flow.app.store.read()["protected_results"][prior["confirmation_id"]], archived)

    def test_archived_vipps_approval_requires_an_exact_original_checkout(self):
        self.prepare_saved_card_to_vipps_recovery()
        flow = self.app.store.read()["pending_checkout"]
        with self.app.store.locked() as state:
            attempt = state["pending_checkout"].pop("recovery")
            token = attempt["confirmation_id"]
            state["protected_results"][token] = {
                "kind": "checkout", "target_id": flow["unpaid_order_id"], "failed_attempt": attempt,
                "result": {"confirmation_id": token, "order_id": flow["unpaid_order_id"],
                           "original_confirmation_id": "different-checkout"}}
        self.browser.checkout_vipps_request_state = lambda *a, **kw: self.fail("unrelated payment read")
        self.assertTrue(self.prepare()["recovery"])
        with self.app.store.locked() as state:
            record = state["protected_results"][token]
            record["result"]["original_confirmation_id"] = flow["confirmation_id"]
            record["failed_attempt"]["owner_vipps_approval_completed_at"] = self.now.isoformat()
        self.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
        result = self.call("reconcile", confirmation_id=flow["confirmation_id"])
        self.assertTrue(result["payment_replacement_blocked"])
        self.assertFalse(result["confirmed"])
        with self.assertRaisesRegex(HouseholdError, "Payment approval recorded"):
            self.prepare()
        self.assertEqual(self.browser.clicks, 1)

    def test_owner_completion_report_blocks_replacement_while_merchant_lags(self):
        with self.app.store.locked() as state:
            state["pending_checkout"]["vipps_request_status"] = "sent"
        result = self.call("reconcile", confirmation_id="original", owner_payment_completed=True)
        self.assertFalse(result["confirmed"])
        self.assertNotIn("recovery_preparation_available", result)
        self.assertNotIn("next_action", result)
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        with self.assertRaisesRegex(HouseholdError, "Payment approval recorded"):
            self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertFalse(self.call("reconcile", confirmation_id="original")["confirmed"])
        self.assertEqual(self.browser.clicks, 0)

    def test_same_order_vipps_retry_uses_new_review_and_retains_old_request(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {
                "tab_id": "old-vipps", "expected_total": 24640,
                "gateway_url_digest": "a" * 64, "order_id": "order-1",
            }
            pending["payment_abort"] = {"confirmation_id": "original", "order_id": "order-1",
                                        "method": "vipps", "status": "unknown",
                                        "cancel_attempted": False,
                                        "closure": {"status": "unknown"}}
        self.browser.vipps_request_state = "unknown"
        reconciled = self.call("reconcile", confirmation_id="original")
        self.assertTrue(reconciled["recovery_preparation_available"])
        self.assertEqual(reconciled["available_actions"], ["inspect_same_order_payment"])
        prepared = self.call("prepare", recovery=True)
        self.assertEqual(prepared["order_id"], "order-1")
        self.assertEqual(prepared["summary"]["payment_method"], "vipps")
        self.assertEqual(self.browser.clicks, 0)

        def send(_cart, review, before_click, **kwargs):
            self.assertEqual(review["order_id"], "order-1")
            before_click()
            self.browser.clicks += 1
            context = {"tab_id": "new-vipps", "expected_total": 24640,
                       "gateway_url_digest": "b" * 64, "order_id": "order-1"}
            kwargs["on_vipps_gateway"](context)
            kwargs["before_vipps_request"](context)
            return {"vipps_request_sent": True}

        self.browser.submit_payment_recovery = send
        sent = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(sent["payment_request_sent"])
        retained = self.app.store.read()["pending_checkout"]
        self.assertEqual(retained["vipps_request_context"]["tab_id"], "old-vipps")
        self.assertEqual(retained["recovery"]["vipps_request_context"]["tab_id"], "new-vipps")
        self.assertEqual(self.browser.clicks, 1)
        self.assertEqual(self.merchant.status, "unpaid_order")

    def test_fresh_payable_page_outweighs_coarse_paid_tracking_for_same_order(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {
                "tab_id": "old-vipps", "expected_total": 24640,
                "gateway_url_digest": "a" * 64, "order_id": "order-1",
            }
        self.merchant.status = "paid_and_modifiable"
        self.browser.payment_state = "payment_started"
        observed = self.call("reconcile", confirmation_id="original")
        self.assertFalse(observed["confirmed"])
        self.assertTrue(observed["recovery_preparation_available"])
        reviewed = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertEqual(reviewed["order_id"], "order-1")
        self.assertEqual(reviewed["summary"]["payment_method"], "saved_card")
        self.assertEqual(self.browser.clicks, 0)

    def test_original_no_request_report_unlocks_same_order_card_review(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["unpaid_order_binding_source"] = "oda_retry_available_page"
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
        self.browser.payment_state = "payment_started"
        self.merchant.status = "paid_and_modifiable"  # Oda's known conflicting state.
        result = self.call("reconcile", confirmation_id="original", vipps_request_not_received=True)
        self.assertFalse(result["confirmed"])
        self.assertTrue(result["recovery_preparation_available"])
        self.assertEqual(result["payment_request_state"], "not_sent")
        replay = self.call("reconcile", confirmation_id="original", vipps_request_not_received=True)
        self.assertTrue(replay["recovery_preparation_available"])
        prepared = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertEqual(prepared["summary"]["payment_method"], "saved_card")
        self.assertEqual(prepared["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 0)

    def test_original_no_request_report_cannot_erase_dispatch_fence(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["unpaid_order_binding_source"] = "oda_retry_available_page"
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending["vipps_request_attempted_at"] = self.now.isoformat()
        self.browser.payment_state = "payment_started"
        with self.assertRaisesRegex(HouseholdError, "before request dispatch"):
            self.call("reconcile", confirmation_id="original", vipps_request_not_received=True)
        self.assertEqual(self.browser.clicks, 0)

    def test_exact_order_recovery_requires_the_payment_started_page(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "unknown"

        with self.assertRaisesRegex(HouseholdError, "payable retry control"):
            self.call("prepare", recovery=True, order_id="order-1")

        self.assertEqual(self.browser.clicks, 0)
        self.assertNotIn("unpaid_order_id", self.app.store.read()["pending_checkout"])

    def test_exact_order_recovery_rejects_an_order_present_before_checkout(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["orders_before"] = {"orders": [{"orderNumber": "order-1"}]}
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"

        with self.assertRaisesRegex(HouseholdError, "exactly one new merchant order"):
            self.call("prepare", recovery=True, order_id="order-1")

        self.assertEqual(self.browser.clicks, 0)

    def test_exact_payment_started_recovery_rechecks_the_page_before_dispatch(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        prepared = self.call("prepare", recovery=True, order_id="order-1")

        def changed_retry_surface(_cart, _review, before_click, **_kwargs):
            before_click()
            raise CheckoutPreconditionError("recovery retry surface changed")

        self.browser.submit_payment_recovery = changed_retry_surface

        with self.assertRaisesRegex(CheckoutPreconditionError, "retry surface changed"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])

        self.assertEqual(self.browser.clicks, 0)

    def test_exact_payment_started_recovery_dispatches_one_bound_vipps_request(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        prepared = self.call("prepare", recovery=True, order_id="order-1")

        def submit(_cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            context = {
                "tab_id": "vipps-tab", "expected_total": 24640,
                "gateway_url_digest": "a" * 64, "order_id": review["order_id"],
            }
            kwargs["before_vipps_request"](context)
            return {"vipps_request_sent": True}

        self.browser.submit_payment_recovery = submit
        waiting = self.call("confirm", confirmation_id=prepared["confirmation_id"])

        self.assertTrue(waiting["payment_request_sent"])
        self.assertEqual(waiting["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 1)
        pending = self.app.store.read()["pending_checkout"]
        self.assertEqual(pending["recovery"]["vipps_request_status"], "sent")
        self.assertEqual(pending["recovery"]["vipps_request_context"]["order_id"], "order-1")
        self.merchant.status = "paid_and_modifiable"
        self.browser.vipps_request_state = "sent"
        self.browser.payment_state = "unknown"
        self.assertTrue(self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_approval_completed=True,
        )["confirmed"])
        self.assertEqual(self.browser.clicks, 1)

    def test_recovery_provider_and_dietary_preflights_finish_before_final_submit(self):
        prepared = self.prepare()
        events = []
        original_dietary = self.app._checkout_dietary
        original_target = self.app._checkout_recovery_target

        def dietary(*args, **kwargs):
            events.append("dietary")
            return original_dietary(*args, **kwargs)

        def target(*args, **kwargs):
            events.append("provider")
            return original_target(*args, **kwargs)

        def submit(_cart, _review, before_click, **_kwargs):
            events.append("submit")
            before_click()
            events.append("claimed")
            raise HouseholdError("lost after click-capable dispatch")

        self.app._checkout_dietary = dietary
        self.app._checkout_recovery_target = target
        self.browser.submit_payment_recovery = submit
        with self.assertRaisesRegex(HouseholdError, "lost after"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(events, ["dietary", "provider", "submit", "claimed"])
        self.assertEqual(
            self.app.store.read()["pending_checkout"]["recovery"]["status"],
            "clicking",
        )

    def test_concurrent_recovery_confirms_claim_and_dispatch_at_most_once(self):
        import threading

        prepared = self.prepare()
        claimed = threading.Event()
        release = threading.Event()
        outcomes = []
        submit_calls = 0

        def submit(_cart, _review, before_click, **_kwargs):
            nonlocal submit_calls
            submit_calls += 1
            before_click()
            self.browser.clicks += 1
            claimed.set()
            self.assertTrue(release.wait(5))
            raise HouseholdError("lost after the only dispatch")

        def confirm():
            try:
                outcomes.append(self.call(
                    "confirm", confirmation_id=prepared["confirmation_id"],
                ))
            except HouseholdError as exc:
                outcomes.append(exc)

        self.browser.submit_payment_recovery = submit
        first = threading.Thread(target=confirm)
        second = threading.Thread(target=confirm)
        first.start()
        self.assertTrue(claimed.wait(5))
        second.start()
        release.set()
        first.join(5)
        second.join(5)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(submit_calls, 1)
        self.assertEqual(self.browser.clicks, 1)
        self.assertEqual(
            self.app.store.read()["pending_checkout"]["recovery"]["status"],
            "clicking",
        )
        self.assertEqual(len(outcomes), 2)

    def test_recovery_callback_rechecks_all_cheap_dispatch_bindings(self):
        baseline = deepcopy(self.app.store.read())
        baseline_order = deepcopy(self.merchant.order)

        def restore():
            with self.app.store.locked() as state:
                state.clear()
                state.update(deepcopy(baseline))
            self.merchant.status = "unpaid_order"
            self.merchant.order = deepcopy(baseline_order)
            self.browser.clicks = 0
            return self.prepare()

        def parent_status(state, _prepared, _request):
            state["pending_checkout"]["status"] = "awaiting_user_payment"

        def child_status(state, _prepared, _request):
            state["pending_checkout"]["recovery"]["status"] = "uncertain"

        def protected(state, prepared, _request):
            state.setdefault("protected_results", {})[prepared["confirmation_id"]] = {
                "kind": "checkout", "target_id": "order-1",
                "intent_signature": None, "completed_at": self.now.isoformat(),
                "result": {"confirmed": False},
            }

        def payment(state, _prepared, _request):
            state["checkout_payment"] = {"method": "saved_card"}

        def payment_choice(state, _prepared, _request):
            state["pending_checkout"]["recovery"]["browser_review"]["payment_choice"] = {
                "method": "saved_card", "card_last4": None,
            }

        def profile(state, _prepared, _request):
            state["profile"]["diet"]["allergies_or_sensitivities"] = ["mustard"]

        def dietary_request(_state, _prepared, request):
            request["dietary_review"] = ["changed-after-gate"]

        def expiry(state, _prepared, _request):
            state["pending_checkout"]["recovery"]["expires_at"] = self.now.isoformat()

        def old_request(state, _prepared, _request):
            state["pending_checkout"]["vipps_request_status"] = "sent"

        cases = {
            "parent_status": parent_status,
            "child_status": child_status,
            "protected_result": protected,
            "payment_preference": payment,
            "payment_choice": payment_choice,
            "dietary_profile": profile,
            "dietary_request": dietary_request,
            "confirmation_expiry": expiry,
            "old_request": old_request,
        }
        for name, mutate in cases.items():
            with self.subTest(race=name):
                prepared = restore()
                request = {
                    "operation": "checkout", "action": "confirm",
                    "confirmation_id": prepared["confirmation_id"],
                    "dietary_review": [],
                }

                def submit(_cart, _review, before_click, **_kwargs):
                    with self.app.store.locked() as state:
                        mutate(state, prepared, request)
                    before_click()
                    self.browser.clicks += 1

                self.browser.submit_payment_recovery = submit
                with self.assertRaises(CheckoutPreconditionError):
                    self.app.handle(request)
                self.assertEqual(self.browser.clicks, 0)
                retained = self.app.store.read().get("pending_checkout")
                if retained and retained.get("recovery"):
                    self.assertNotEqual(
                        retained["recovery"].get("status"), "clicking",
                        name,
                    )

    def test_recovery_scheduler_and_request_deadline_are_rechecked_without_io(self):
        prepared = self.prepare()
        pending = self.app.store.read()["pending_checkout"]
        child = pending["recovery"]
        request = {"dietary_review": []}
        request_digest = self.app._recovery_dietary_request_digest(request)
        with self.app.store.locked() as state:
            with self.assertRaisesRegex(CheckoutPreconditionError, "request expired"):
                self.app._recovery_dispatch_state_guard(
                    state, pending, child, request, request_digest, 0, claim=False,
                )
        with self.app.store.locked() as state:
            state["pending_checkout"]["automatic_checkout"] = True
            state["pending_checkout"]["scheduler_context"] = {
                "occurrence": "2026-09-09", "attempt_id": "attempt-1", "manual": True,
            }
            state.setdefault("occurrences", {})["2026-09-09"] = {
                "attempt_id": "attempt-2",
            }
            current = deepcopy(state["pending_checkout"])
            current_child = current["recovery"]
            with self.assertRaisesRegex(CheckoutPreconditionError, "stale"):
                self.app._recovery_dispatch_state_guard(
                    state, current, current_child, request,
                    request_digest, None, claim=False,
                )

    def test_only_validated_false_cleans_claim_and_post_dispatch_errors_keep_fence(self):
        prepared = self.prepare()

        def arbitrary_post_claim_cpe(_cart, _review, before_click, **_kwargs):
            before_click()
            raise CheckoutPreconditionError("unproven post-claim failure")

        self.browser.submit_payment_recovery = arbitrary_post_claim_cpe
        with self.assertRaisesRegex(CheckoutPreconditionError, "unproven"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(
            self.app.store.read()["pending_checkout"]["recovery"]["status"],
            "clicking",
        )

        with self.app.store.locked() as state:
            state["pending_checkout"] = deepcopy(self.original)
        prepared = self.prepare()

        def validated_false(_cart, _review, before_click, **_kwargs):
            before_click()
            raise RecoveryClickNotDispatchedError("validated explicit clicked:false")

        self.browser.submit_payment_recovery = validated_false
        with self.assertRaisesRegex(RecoveryClickNotDispatchedError, "clicked:false"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(self.app.store.read()["pending_checkout"], self.original)

        prepared = self.prepare()
        context = {
            "tab_id": "vipps-tab", "expected_total": 24640,
            "gateway_url_digest": "a" * 64, "order_id": "order-1",
        }

        def lost_after_vipps(_cart, _review, before_click, **kwargs):
            before_click()
            kwargs["before_vipps_request"](context)
            raise HouseholdError("lost after Vipps handoff")

        self.browser.submit_payment_recovery = lost_after_vipps
        with self.assertRaisesRegex(HouseholdError, "lost after Vipps"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["status"], "clicking")
        self.assertEqual(child["vipps_request_status"], "dispatching")
        self.assertEqual(child["vipps_request_context"], context)

    def contextless_exact_retry_attempt(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        self.browser.payment_started_page = True
        prepared = self.call("prepare", recovery=True, order_id="order-1")
        with self.app.store.locked() as state:
            state["pending_checkout"]["recovery"]["status"] = "clicking"
        return prepared

    def test_owner_no_request_report_reopens_a_contextless_exact_retry(self):
        prepared = self.contextless_exact_retry_attempt()

        result = self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )

        self.assertFalse(result["confirmed"])
        self.assertTrue(result["payment_failed"])
        self.assertEqual(result["payment_request_state"], "not_sent")
        self.assertTrue(result["recovery_preparation_available"])
        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["vipps_request_status"], "not_sent")
        self.assertEqual(child["payment_failure"]["order_id"], "order-1")
        self.assertIn("owner_reported_no_vipps_request_after_attempt_at", child)

        recorded_at = child["owner_reported_no_vipps_request_after_attempt_at"]
        replayed = self.app.handle({
            "operation": "checkout", "action": "reconcile",
            "confirmation_id": prepared["confirmation_id"],
            "vipps_request_not_received": True,
        })
        self.assertTrue(replayed["recovery_preparation_available"])
        self.assertEqual(
            self.app.store.read()["pending_checkout"]["recovery"]
            ["owner_reported_no_vipps_request_after_attempt_at"],
            recorded_at,
        )

        fresh = self.app.handle({
            "operation": "checkout", "action": "prepare", "recovery": True,
        })
        self.assertNotEqual(fresh["confirmation_id"], prepared["confirmation_id"])
        self.assertEqual(fresh["order_id"], "order-1")
        fresh_child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertTrue(fresh_child["owner_reported_no_vipps_request"])
        self.assertEqual(fresh_child["original_confirmation_id"], "original")
        self.assertEqual(self.browser.clicks, 0)

        def submit(_cart, _review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            kwargs["before_vipps_request"]({
                "tab_id": "vipps-tab", "expected_total": 24640,
                "gateway_url_digest": "a" * 64, "order_id": "order-1",
            })
            return {"vipps_request_sent": True}

        self.browser.submit_payment_recovery = submit
        waiting = self.app.handle({
            "operation": "checkout", "action": "confirm",
            "confirmation_id": fresh["confirmation_id"], "dietary_review": [],
        })
        self.assertTrue(waiting["payment_request_sent"])
        self.assertEqual(self.browser.clicks, 1)

    def _card_closed_then_vipps_switch(self):
        self.browser.payment_state = "retry_available"
        self.browser.payment_started_page = True
        with self.app.store.locked() as state:
            state["pending_checkout"]["unpaid_order_binding_source"] = "oda_retry_available_page"
            state["pending_checkout"].pop("vipps_request_status", None)
            state["pending_checkout"].pop("vipps_request_context", None)
            state["pending_checkout"].pop("vipps_expiry_gateway_digest", None)
        card = self.call("prepare", recovery=True, order_id="order-1",
                         checkout_payment={"method": "saved_card"})
        with self.app.store.locked() as state:
            child = state["pending_checkout"]["recovery"]
            child["status"] = "awaiting_user_payment"
            child["authentication_context"] = {"tab_id": "card-tab", "payment_id": "payment-1"}
        self.browser.abort_card_payment = lambda context, before_abort, **kwargs: {
            "status": "closed", "order_id": "order-1", "payment_id": "payment-1",
            "terminal_status": "checkout-payment-retry", "source": "oda_three_ds",
            "cancel_attempted": False}
        closed = self.call("abort_payment", confirmation_id=card["confirmation_id"])
        self.assertEqual(closed["payment_abort_status"], "closed")
        vipps = self.call("switch_payment", confirmation_id=card["confirmation_id"],
                          checkout_payment={"method": "vipps"})
        self.assertEqual(vipps["summary"]["payment_method"], "vipps")
        return card, vipps

    def _card_closed_then_vipps_pre_next_failure(self):
        card, vipps = self._card_closed_then_vipps_switch()

        def fail_before_gateway(_cart, _review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            self.assertNotIn("vipps_request_attempted_at", self.app.store.read()["pending_checkout"]["recovery"])
            raise HouseholdError("synthetic pre-Next browser loss")

        self.browser.submit_payment_recovery = fail_before_gateway
        with self.assertRaisesRegex(HouseholdError, "pre-Next browser loss"):
            self.call("confirm", confirmation_id=vipps["confirmation_id"])
        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertNotIn("vipps_request_context", child)
        self.assertNotIn("vipps_request_attempted_at", child)
        self.assertNotIn("payment_requested_at", child)
        return card, vipps

    def test_prepared_inherited_switch_keeps_its_reviewed_method(self):
        _, vipps = self._card_closed_then_vipps_switch()
        card = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertEqual(card["summary"]["payment_method"], "saved_card")
        self.assertNotEqual(card["confirmation_id"], vipps["confirmation_id"])
        self.assertEqual(self.browser.clicks, 0)

    def test_pre_next_no_request_report_allows_explicit_card_recovery(self):
        _, vipps = self._card_closed_then_vipps_pre_next_failure()
        reported = self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                             vipps_request_not_received=True)
        self.assertEqual(reported["payment_request_state"], "not_sent")
        self.assertEqual(self.app.store.read()["pending_checkout"]["recovery"]["vipps_request_status"], "not_sent")
        card = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertEqual(card["summary"]["payment_method"], "saved_card")
        self.assertEqual(card["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 1)

    def _adopted_pre_next_request(self):
        _, vipps = self._card_closed_then_vipps_pre_next_failure()
        self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                  vipps_request_not_received=True)
        context = {"tab_id": "vipps-tab", "order_id": "order-1", "expected_total": 24640,
                   "gateway_url_digest": "a" * 64}
        self.browser.adopt_vipps_request = lambda *args, **kwargs: deepcopy(context)
        self.browser.close_vipps_request = lambda *args, **kwargs: {"status": "unknown"}
        adopted = self.call("abort_payment", confirmation_id=vipps["confirmation_id"])
        self.assertEqual(adopted["payment_abort_status"], "unknown")
        child = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["vipps_request_context"], context)
        self.assertEqual(child["vipps_request_status"], "unknown")
        self.assertEqual(self.app.store.read()["pending_checkout"]["unpaid_order_binding_source"],
                         "oda_reconciled_exact_order")
        self.assertNotIn("vipps_request_attempted_at", child)
        self.assertNotIn("payment_requested_at", child)
        self.assertIn("owner_reported_no_vipps_request_after_attempt_at", child)
        return vipps

    def test_adopted_pre_next_request_can_be_reported_unsent_and_switched_to_card(self):
        vipps = self._adopted_pre_next_request()
        self.browser.vipps_request_state = "unknown"
        fresh_merchant_calls = len(self.merchant.calls)
        observed_contexts = []
        payment_pages = []
        native_state = self.browser.checkout_vipps_request_state
        payment_state = self.browser.order_payment_state
        def observe_context(context, **kwargs):
            observed_contexts.append(deepcopy(context))
            return native_state(context, **kwargs)
        def observe_payment_page(order_id, **kwargs):
            payment_pages.append(order_id)
            return payment_state(order_id, **kwargs)
        self.browser.checkout_vipps_request_state = observe_context
        self.browser.order_payment_state = observe_payment_page
        observed = self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                             vipps_request_not_received=True)
        self.assertEqual(observed["payment_request_state"], "not_sent")
        self.assertEqual(self.app.store.read()["pending_checkout"]["recovery"]["vipps_request_status"], "not_sent")
        self.assertTrue(observed_contexts)
        self.assertEqual(observed_contexts[0], self.app.store.read()["pending_checkout"]["recovery"]["vipps_request_context"])
        self.assertIn("get_order", self.merchant.calls[fresh_merchant_calls:])
        self.assertIn("order_tracking", self.merchant.calls[fresh_merchant_calls:])
        self.assertEqual(payment_pages, ["order-1"])
        card = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertEqual(card["summary"]["payment_method"], "saved_card")
        self.assertEqual(card["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 1)

    def _historically_expired_adoption(self):
        vipps = self._adopted_pre_next_request()
        with self.app.store.locked() as state:
            child = state["pending_checkout"]["recovery"]
            child["vipps_request_status"] = "expired"
            child["payment_failure"] = {"payment_failed": True, "order_id": "order-1",
                                        "reason": "vipps_request_expired"}
        return vipps

    def test_historical_expired_label_without_native_proof_preserves_pre_next_report(self):
        vipps = self._historically_expired_adoption()
        self.browser.vipps_request_state = "unknown"
        observed = self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                             vipps_request_not_received=True)
        self.assertEqual(observed["payment_request_state"], "not_sent")
        self.assertEqual(self.browser.clicks, 1)

    def test_historical_expiry_still_requires_fresh_same_order_payment_review(self):
        vipps = self._historically_expired_adoption()
        self.browser.vipps_request_state = "unknown"
        self.browser.payment_state = "unknown"
        with self.assertRaises(HouseholdError):
            self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                      vipps_request_not_received=True)
        self.assertNotEqual(self.app.store.read()["pending_checkout"]["recovery"]["vipps_request_status"],
                            "not_sent")
        self.browser.payment_state = "retry_available"
        self.browser.payment_started_page = False
        with self.assertRaises(HouseholdError):
            self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                      vipps_request_not_received=True)
        result = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertTrue(result["recovery"])
        self.assertEqual(result["summary"]["payment_method"], "saved_card")
        self.assertEqual(self.app.store.read()["pending_checkout"]["recovery"]["payment_action"],
                         "same_order_payment")
        self.assertEqual(self.browser.clicks, 1)

    def test_exact_current_child_confirmation_and_order_prepare_card_after_report(self):
        vipps = self._adopted_pre_next_request()
        self.browser.vipps_request_state = "unknown"
        self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                  vipps_request_not_received=True)
        before = self.app.store.read()["pending_checkout"]
        for confirmation_id, order_id in (("wrong-child", "order-1"),
                                          (vipps["confirmation_id"], "other-order")):
            with self.subTest(confirmation_id=confirmation_id, order_id=order_id):
                with self.assertRaises(HouseholdError):
                    self.call("prepare", recovery=True, order_id=order_id,
                              confirmation_id=confirmation_id,
                              vipps_request_not_received=True,
                              checkout_payment={"method": "saved_card"})
                self.assertEqual(self.app.store.read()["pending_checkout"], before)
        card = self.call("prepare", recovery=True, order_id="order-1",
                         confirmation_id=vipps["confirmation_id"],
                         vipps_request_not_received=True,
                         checkout_payment={"method": "saved_card"})
        self.assertEqual(card["summary"]["payment_method"], "saved_card")
        self.assertEqual(card["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 1)

    def test_adopted_pre_next_owner_report_cannot_override_native_active_request(self):
        vipps = self._adopted_pre_next_request()
        self.browser.vipps_request_state = "sent"
        with self.assertRaisesRegex(HouseholdError, "before request dispatch"):
            self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                      vipps_request_not_received=True)
        self.assertNotEqual(self.app.store.read()["pending_checkout"]["recovery"]["vipps_request_status"],
                            "not_sent")
        self.assertEqual(self.browser.clicks, 1)

    def test_adoption_alone_cannot_create_pre_next_owner_proof(self):
        _, vipps = self._card_closed_then_vipps_pre_next_failure()
        context = {"tab_id": "vipps-tab", "order_id": "order-1", "expected_total": 24640,
                   "gateway_url_digest": "a" * 64}
        self.browser.adopt_vipps_request = lambda *args, **kwargs: deepcopy(context)
        self.browser.close_vipps_request = lambda *args, **kwargs: {"status": "unknown"}
        self.assertEqual(self.call("abort_payment", confirmation_id=vipps["confirmation_id"])
                         ["payment_abort_status"], "unknown")
        self.assertNotIn("owner_reported_no_vipps_request_after_attempt_at",
                         self.app.store.read()["pending_checkout"]["recovery"])
        self.browser.vipps_request_state = "unknown"
        with self.assertRaisesRegex(HouseholdError, "before request dispatch"):
            self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                      vipps_request_not_received=True)
        self.assertEqual(self.browser.clicks, 1)

    def test_prepared_child_cannot_promote_unproven_parent_expiry(self):
        prepared = self.prepare()
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_expiry_gateway_digest", None)
            pending["recovery"]["closed_source"].pop("vipps_expiry_gateway_digest", None)
        self.browser.vipps_request_state = "unknown"
        observed_contexts = []
        native_state = self.browser.checkout_vipps_request_state
        def observe(context, **kwargs):
            observed_contexts.append(deepcopy(context))
            return native_state(context, **kwargs)
        self.browser.checkout_vipps_request_state = observe
        result = self.call("reconcile", confirmation_id=prepared["confirmation_id"])
        self.assertFalse(result.get("confirmed"))
        self.assertTrue(observed_contexts)
        pending = self.app.store.read()["pending_checkout"]
        self.assertEqual(pending["vipps_request_status"], "unknown")
        self.assertNotIn("vipps_expiry_gateway_digest", pending)
        self.assertNotIn("vipps_expiry_gateway_digest", pending["recovery"]["closed_source"])
        self.assertEqual(pending["recovery"]["status"], "awaiting_confirmation")
        self.assertEqual(self.browser.clicks, 0)

    def test_current_native_expiry_replaces_old_card_closure_before_card_confirm(self):
        vipps = self._adopted_pre_next_request()
        self.browser.vipps_request_state = "expired"  # Fixture models exact native terminal proof.
        expired = self.call("reconcile", confirmation_id=vipps["confirmation_id"])
        self.assertTrue(expired["payment_request_expired"])
        current = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(current["vipps_expiry_gateway_digest"],
                         current["vipps_request_context"]["gateway_url_digest"])
        card = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        successor = self.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(successor["closed_source"]["confirmation_id"], vipps["confirmation_id"])
        self.assertEqual(successor["closed_source"]["vipps_expiry_gateway_digest"],
                         current["vipps_expiry_gateway_digest"])
        self.assertEqual(successor["closed_source"]["vipps_request_context"],
                         current["vipps_request_context"])
        self.assertEqual(card["summary"]["payment_method"], "saved_card")
        def paid_card(*args, **kwargs):
            result = MerchantBrowser.submit_payment_recovery(self.browser, *args, **kwargs)
            self.browser.payment_state = "unknown"  # Merchant no longer offers payment after acceptance.
            return result
        self.browser.submit_payment_recovery = paid_card
        confirmed = self.call("confirm", confirmation_id=card["confirmation_id"])
        self.assertTrue(confirmed["confirmed"])
        self.assertEqual(self.browser.clicks, 2)

    def test_adopted_pre_next_owner_report_cannot_override_next_fence(self):
        vipps = self._adopted_pre_next_request()
        with self.app.store.locked() as state:
            state["pending_checkout"]["recovery"]["vipps_request_attempted_at"] = self.now.isoformat()
        self.browser.vipps_request_state = "unknown"
        with self.assertRaisesRegex(HouseholdError, "before request dispatch"):
            self.call("reconcile", confirmation_id=vipps["confirmation_id"],
                      vipps_request_not_received=True)
        self.assertNotEqual(self.app.store.read()["pending_checkout"]["recovery"]["vipps_request_status"],
                            "not_sent")
        self.assertEqual(self.browser.clicks, 1)

    def test_owner_can_abandon_one_exact_unsent_unpaid_order_when_retry_is_stuck(self):
        prepared = self.contextless_exact_retry_attempt()
        self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )
        self.browser.payment_state = "payment_started"

        result = self.call(
            "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
            order_id="order-1", vipps_request_not_received=True,
        )

        self.assertTrue(result["abandoned_unpaid"])
        self.assertTrue(result["new_checkout_allowed"])
        self.assertFalse(result["payment_dispatched"])
        self.assertFalse(result["retry_allowed"])
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)
        for confirmation_id in ("original", prepared["confirmation_id"]):
            replayed = self.app.handle({
                "operation": "checkout", "action": "abandon_unpaid",
                "confirmation_id": confirmation_id, "order_id": "order-1",
                "vipps_request_not_received": True,
            })
            self.assertTrue(replayed["abandoned_unpaid"])
            self.assertTrue(replayed["idempotent"])
        self.assertNotIn("get_cart", self.merchant.calls)

    def test_abandon_unpaid_keeps_a_working_exact_retry(self):
        prepared = self.contextless_exact_retry_attempt()
        self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )
        self.browser.payment_state = "retry_available"

        with self.assertRaisesRegex(HouseholdError, "non-actionable payment-started"):
            self.call(
                "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
                order_id="order-1", vipps_request_not_received=True,
            )

        self.assertIsNotNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_abandon_unpaid_cannot_override_dispatch_evidence(self):
        prepared = self.contextless_exact_retry_attempt()
        self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )
        with self.app.store.locked() as state:
            child = state["pending_checkout"]["recovery"]
            child["vipps_request_status"] = "dispatching"
            child["vipps_request_attempted_at"] = self.now.isoformat()

        with self.assertRaisesRegex(HouseholdError, "not positively proven unsent"):
            self.call(
                "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
                order_id="order-1", vipps_request_not_received=True,
            )

        self.assertIsNotNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_abandon_unpaid_cannot_override_original_dispatch_evidence(self):
        for field in ("vipps_request_attempted_at", "payment_requested_at"):
            with self.subTest(field=field):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = deepcopy(self.original)
                prepared = self.contextless_exact_retry_attempt()
                self.call(
                    "reconcile", confirmation_id=prepared["confirmation_id"],
                    vipps_request_not_received=True,
                )
                with self.app.store.locked() as state:
                    original = state["pending_checkout"]
                    original["status"] = "awaiting_user_payment"
                    original[field] = self.now.isoformat()
                self.browser.payment_state = "payment_started"

                with self.assertRaisesRegex(HouseholdError, "not positively proven unsent"):
                    self.call(
                        "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
                        order_id="order-1", vipps_request_not_received=True,
                    )

                self.assertIsNotNone(self.app.store.read()["pending_checkout"])
                self.assertEqual(self.browser.clicks, 0)

    def test_abandon_unpaid_accepts_same_order_original_predispatch_context(self):
        prepared = self.contextless_exact_retry_attempt()
        self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )
        with self.app.store.locked() as state:
            original = state["pending_checkout"]
            original["vipps_request_status"] = "verifying"
            original["vipps_request_context"] = {
                "order_id": "order-1", "tab_id": "original-payment",
            }
        self.browser.payment_state = "payment_started"

        result = self.call(
            "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
            order_id="order-1", vipps_request_not_received=True,
        )

        self.assertTrue(result["abandoned_unpaid"])
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_abandon_unpaid_records_the_exact_paid_tracking_conflict(self):
        prepared = self.contextless_exact_retry_attempt()
        self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )
        self.merchant.status = "paid_and_not_modifiable"
        self.browser.payment_state = "payment_started"

        result = self.call(
            "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
            order_id="order-1", vipps_request_not_received=True,
        )

        self.assertTrue(result["abandoned_unpaid"])
        self.assertEqual(result["tracking_status"], "paid_and_not_modifiable")
        self.assertEqual(result["tracking_conflict"], {
            "provider_tracking_status": "paid_and_not_modifiable",
            "order_page_status": "payment_started",
        })
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_abandon_unpaid_rejects_a_fulfillment_tracking_state(self):
        prepared = self.contextless_exact_retry_attempt()
        self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )
        self.merchant.status = "picking"
        self.browser.payment_state = "payment_started"

        with self.assertRaisesRegex(HouseholdError, "no longer unpaid"):
            self.call(
                "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
                order_id="order-1", vipps_request_not_received=True,
            )

        self.assertIsNotNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_abandoned_order_cannot_be_rebound_after_restart_and_list_churn(self):
        prepared = self.contextless_exact_retry_attempt()
        self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )
        self.browser.payment_state = "payment_started"
        self.call(
            "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
            order_id="order-1", vipps_request_not_received=True,
        )
        with self.app.store.locked() as state:
            later = deepcopy(self.original)
            later["confirmation_id"] = "later-checkout"
            later["status"] = "uncertain"
            later["orders_before"] = {"orders": []}
            later.pop("unpaid_order_id", None)
            later.pop("unpaid_order_binding_source", None)
            later.pop("vipps_request_status", None)
            later.pop("vipps_request_context", None)
            later.pop("vipps_expiry_gateway_digest", None)
            state["pending_checkout"] = later
        self.browser.payment_state = "retry_available"

        with self.assertRaisesRegex(HouseholdError, "explicitly abandoned"):
            self.app.handle({
                "operation": "checkout", "action": "prepare", "recovery": True,
                "order_id": "order-1", "confirmation_id": "later-checkout",
                "vipps_request_not_received": True,
            })

        self.assertEqual(
            self.app.store.read()["pending_checkout"]["confirmation_id"],
            "later-checkout",
        )
        self.assertEqual(self.browser.clicks, 0)

    def test_abandoned_order_does_not_make_a_later_exact_order_ambiguous(self):
        prepared = self.contextless_exact_retry_attempt()
        self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )
        self.browser.payment_state = "payment_started"
        self.call(
            "abandon_unpaid", confirmation_id=prepared["confirmation_id"],
            order_id="order-1", vipps_request_not_received=True,
        )
        with self.app.store.locked() as state:
            later = deepcopy(self.original)
            later["confirmation_id"] = "later-checkout"
            later["status"] = "uncertain"
            later["orders_before"] = {"orders": []}
            later.pop("unpaid_order_id", None)
            later.pop("unpaid_order_binding_source", None)
            later.pop("vipps_request_status", None)
            later.pop("vipps_request_context", None)
            later.pop("vipps_expiry_gateway_digest", None)
            state["pending_checkout"] = later
        old_order = deepcopy(self.merchant.order)
        new_order = {**deepcopy(old_order), "orderNumber": "order-2"}
        original_call = self.merchant.call

        def two_orders(name, arguments, **kwargs):
            if name == "get_orders":
                return {"orders": [deepcopy(old_order), deepcopy(new_order)]}
            if name == "get_order" and arguments.get("order_number") == "order-2":
                return deepcopy(new_order)
            if name == "order_tracking" and arguments.get("order_number") == "order-2":
                return {"orderNumber": "order-2", "status": "unpaid_order"}
            return original_call(name, arguments, **kwargs)

        self.merchant.call = two_orders
        self.browser.payment_state = "retry_available"

        recovered = self.app.handle({
            "operation": "checkout", "action": "prepare", "recovery": True,
            "order_id": "order-2", "confirmation_id": "later-checkout",
            "vipps_request_not_received": True,
        })

        self.assertTrue(recovered["recovery"])
        self.assertEqual(recovered["order_id"], "order-2")
        self.assertEqual(self.browser.clicks, 0)

    def test_owner_no_request_report_cannot_override_dispatch_evidence(self):
        prepared = self.contextless_exact_retry_attempt()
        with self.app.store.locked() as state:
            child = state["pending_checkout"]["recovery"]
            child["vipps_request_status"] = "dispatching"
            child["vipps_request_attempted_at"] = self.now.isoformat()
            child["vipps_request_context"] = {
                "tab_id": "vipps-tab", "expected_total": 24640,
                "gateway_url_digest": "a" * 64, "order_id": "order-1",
            }

        with self.assertRaisesRegex(HouseholdError, "before request dispatch"):
            self.call(
                "reconcile", confirmation_id=prepared["confirmation_id"],
                vipps_request_not_received=True,
            )

        self.assertEqual(
            self.app.store.read()["pending_checkout"]["recovery"]["vipps_request_status"],
            "dispatching",
        )
        self.assertEqual(self.browser.clicks, 0)

    def test_owner_no_request_report_accepts_exact_paid_tracking_conflict(self):
        prepared = self.contextless_exact_retry_attempt()
        self.merchant.status = "paid_and_not_modifiable"
        self.browser.payment_state = "payment_started"

        result = self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )

        self.assertFalse(result["confirmed"])
        self.assertTrue(result["payment_failed"])
        self.assertTrue(result["recovery_preparation_available"])
        self.assertEqual(result["recovery_order_id"], "order-1")
        self.assertEqual(result["tracking_conflict"], {
            "provider_tracking_status": "paid_and_not_modifiable",
            "order_page_status": "payment_started",
        })
        fresh = self.app.handle({
            "operation": "checkout", "action": "prepare", "recovery": True,
        })
        self.assertTrue(fresh["recovery"])
        self.assertEqual(fresh["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 0)

    def test_paid_tracking_conflict_requires_the_complete_retry_review(self):
        prepared = self.contextless_exact_retry_attempt()
        self.merchant.status = "paid_and_not_modifiable"
        self.browser.payment_state = "payment_started"
        self.browser.review_change = lambda review: review["amounts_minor"].update(
            provider_total=review["amounts_minor"]["provider_total"] + 1
        )

        result = self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_request_not_received=True,
        )

        self.assertFalse(result["confirmed"])
        self.assertTrue(result["payment_failed"])
        self.assertNotIn("recovery_preparation_available", result)
        self.assertEqual(result["tracking_conflict"], {
            "provider_tracking_status": "paid_and_not_modifiable",
            "order_page_status": "payment_started",
        })
        self.assertEqual(self.browser.clicks, 0)

    def test_owner_no_request_report_requires_current_unpaid_retry_surface(self):
        for tracking, page in (("paid_and_not_modifiable", "unknown"),
                               ("unpaid_order", "unknown")):
            with self.subTest(tracking=tracking, page=page):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = deepcopy(self.original)
                self.merchant.status = "unpaid_order"
                prepared = self.contextless_exact_retry_attempt()
                self.merchant.status = tracking
                self.browser.payment_state = page

                with self.assertRaisesRegex(HouseholdError, "no longer unpaid" if tracking != "unpaid_order" else "payable retry control"):
                    self.call(
                        "reconcile", confirmation_id=prepared["confirmation_id"],
                        vipps_request_not_received=True,
                    )

                child = self.app.store.read()["pending_checkout"]["recovery"]
                self.assertIsNone(child.get("vipps_request_status"))
                self.assertNotIn("payment_failure", child)
                self.assertEqual(self.browser.clicks, 0)

    def test_exact_retry_paid_tracking_stays_locked_without_owner_approval(self):
        for observed in ("sent", "expired", "unknown"):
            with self.subTest(observed=observed):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = deepcopy(self.original)
                    pending = state["pending_checkout"]
                    pending.pop("vipps_request_status")
                    pending.pop("vipps_request_context", None)
                    pending.pop("vipps_expiry_gateway_digest", None)
                    pending.pop("unpaid_order_id")
                    pending.pop("unpaid_order_binding_source")
                self.merchant.status = "unpaid_order"
                self.browser.payment_state = "retry_available"
                prepared = self.call("prepare", recovery=True, order_id="order-1")

                def submit(_cart, review, before_click, **kwargs):
                    before_click()
                    self.browser.clicks += 1
                    context = {
                        "tab_id": "vipps-tab", "expected_total": 24640,
                        "gateway_url_digest": "a" * 64, "order_id": review["order_id"],
                    }
                    kwargs["before_vipps_request"](context)
                    return {"vipps_request_sent": True}

                self.browser.submit_payment_recovery = submit
                self.call("confirm", confirmation_id=prepared["confirmation_id"])
                self.merchant.status = "paid_and_not_modifiable"
                self.browser.vipps_request_state = observed
                binding_reads = self.browser.binding_reads

                result = self.call("reconcile", confirmation_id=prepared["confirmation_id"])

                self.assertFalse(result["confirmed"])
                self.assertIsNotNone(self.app.store.read()["pending_checkout"])
                self.assertEqual(self.browser.binding_reads, binding_reads)
                self.assertEqual(self.browser.recovery_surface, "order")

    def test_exact_retry_expired_page_blocks_owner_approval_claim(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        prepared = self.call("prepare", recovery=True, order_id="order-1")

        def submit(_cart, review, before_click, **kwargs):
            before_click()
            context = {
                "tab_id": "vipps-tab", "expected_total": 24640,
                "gateway_url_digest": "a" * 64, "order_id": review["order_id"],
            }
            kwargs["before_vipps_request"](context)
            return {"vipps_request_sent": True}

        self.browser.submit_payment_recovery = submit
        self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.merchant.status = "paid_and_not_modifiable"
        self.browser.vipps_request_state = "expired"

        result = self.call(
            "reconcile", confirmation_id=prepared["confirmation_id"],
            vipps_approval_completed=True,
        )

        self.assertFalse(result["confirmed"])
        self.assertIsNotNone(self.app.store.read()["pending_checkout"])

    def test_owner_vipps_approval_requires_the_exact_dispatched_recovery(self):
        with self.assertRaisesRegex(HouseholdError, "exact dispatched Oda recovery"):
            self.call(
                "reconcile", confirmation_id="original",
                vipps_approval_completed=True,
            )

    def test_exact_retry_preclick_provider_check_keeps_the_retry_surface_current(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        self.browser.payment_state = "retry_available"
        prepared = self.call("prepare", recovery=True, order_id="order-1")

        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])

        self.assertFalse(result["confirmed"])
        self.assertEqual(self.browser.clicks, 1)

    def test_exact_retry_page_reports_the_tracking_conflict_without_rewriting_it(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["unpaid_order_binding_source"] = "oda_retry_available_page"
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("vipps_request_context", None)
        self.merchant.status = "paid_and_not_modifiable"
        self.browser.payment_state = "retry_available"

        result = self.call("reconcile", confirmation_id="original")

        self.assertFalse(result["confirmed"])
        self.assertEqual(result["payment"]["provider_status"], "paid_and_not_modifiable")
        self.assertEqual(result["tracking_conflict"], {
            "provider_tracking_status": "paid_and_not_modifiable",
            "order_page_status": "retry_available",
        })
        self.assertNotIn("recovery_preparation_available", result)
        self.assertIsNotNone(self.app.store.read()["pending_checkout"])

    def test_unknown_exact_retry_page_never_confirms_a_prepared_recovery(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["unpaid_order_binding_source"] = "oda_retry_available_page"
        self.merchant.status = "paid_and_not_modifiable"

        result = self.call("reconcile", confirmation_id="original")

        self.assertFalse(result["confirmed"])
        self.assertNotIn("tracking_conflict", result)
        self.assertIsNotNone(self.app.store.read()["pending_checkout"])

    def test_unbound_original_vipps_request_needs_exact_merchant_order_review(self):
        for request_status, observed in (("sent", "sent"), ("dispatching", "unknown")):
            with self.subTest(request_status=request_status, observed=observed):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = deepcopy(self.original)
                    pending = state["pending_checkout"]
                    pending.pop("unpaid_order_id")
                    pending.pop("unpaid_order_binding_source")
                    pending["vipps_request_status"] = request_status
                    pending["vipps_request_context"] = {
                        "tab_id": "original-tab", "expected_total": 24640,
                        "gateway_url_digest": "b" * 64, "order_id": None,
                    }
                self.browser.vipps_request_state = observed
                self.browser.payment_state = "retry_available"

                result = self.call("prepare", recovery=True, order_id="order-1")
                self.assertFalse(result["confirmed"])
                self.assertFalse(result["retry_allowed"])
                self.assertIsNone(self.app.store.read()["pending_checkout"].get("recovery"))
                self.assertEqual(self.browser.clicks, 0)

    def test_unbound_vipps_dispatch_keeps_multiple_new_orders_ambiguous_after_restart(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
            pending["status"] = "awaiting_user_payment"
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {
                "tab_id": "original-tab", "expected_total": 24640,
                "gateway_url_digest": "b" * 64, "order_id": None,
            }
        second = {**deepcopy(self.merchant.order), "orderNumber": "order-2"}
        visible = [deepcopy(self.merchant.order), second]
        original_call = self.merchant.call

        def call(name, arguments, **kwargs):
            if name == "get_orders":
                return {"orders": deepcopy(visible)}
            if arguments.get("order_number") == "order-2":
                if name == "get_order":
                    return deepcopy(second)
                if name == "order_tracking":
                    return {"orderNumber": "order-2", "status": "unpaid_order"}
            return original_call(name, arguments, **kwargs)

        self.merchant.call = call
        self.browser.vipps_request_state = "sent"

        first = self.call("reconcile", confirmation_id="original")

        self.assertFalse(first["confirmed"])
        self.assertTrue(self.app.store.read()["pending_checkout"]["candidate_binding_ambiguous"])
        self.assertEqual(self.browser.clicks, 0)

        visible[:] = [deepcopy(self.merchant.order)]
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        second_attempt = self.call("reconcile", confirmation_id="original")

        self.assertFalse(second_attempt["confirmed"])
        self.assertTrue(self.app.store.read()["pending_checkout"]["candidate_binding_ambiguous"])
        self.assertEqual(self.browser.clicks, 0)

    def test_unbound_vipps_dispatch_ignores_an_unrelated_new_order(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
            pending["status"] = "awaiting_user_payment"
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {
                "tab_id": "original-tab", "expected_total": 24640,
                "gateway_url_digest": "b" * 64, "order_id": None,
            }
        unrelated = {
            **deepcopy(self.merchant.order),
            "orderNumber": "order-2",
            "grossAmount": 99.0,
            "products": [{"product_id": "other", "name": "Other", "quantity": 1, "price": 99.0}],
        }
        original_call = self.merchant.call

        def call(name, arguments, **kwargs):
            if name == "get_orders":
                return {"orders": [deepcopy(self.merchant.order), deepcopy(unrelated)]}
            if arguments.get("order_number") == "order-2":
                if name == "get_order":
                    return deepcopy(unrelated)
                if name == "order_tracking":
                    return {"orderNumber": "order-2", "status": "unpaid_order"}
            return original_call(name, arguments, **kwargs)

        self.merchant.call = call
        self.browser.vipps_request_state = "sent"

        result = self.call("reconcile", confirmation_id="original")

        self.assertFalse(result["confirmed"])
        self.assertEqual(result["unpaid_order_id"], "order-1")
        retained = self.app.store.read()["pending_checkout"]
        self.assertEqual(retained["unpaid_order_id"], "order-1")
        self.assertEqual(retained["unpaid_order_binding_source"], "oda_reconciled_exact_order")
        self.assertNotIn("candidate_binding_ambiguous", retained)
        self.assertEqual(self.browser.clicks, 0)

    def test_unbound_vipps_dispatch_does_not_bind_while_another_candidate_is_unreadable(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
            pending["status"] = "awaiting_user_payment"
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {
                "tab_id": "original-tab", "expected_total": 24640,
                "gateway_url_digest": "b" * 64, "order_id": None,
            }
        unrelated = {
            **deepcopy(self.merchant.order),
            "orderNumber": "order-2",
            "grossAmount": 99.0,
            "products": [{"product_id": "other", "name": "Other", "quantity": 1, "price": 99.0}],
        }
        unreadable = True
        original_call = self.merchant.call

        def call(name, arguments, **kwargs):
            if name == "get_orders":
                return {"orders": [deepcopy(self.merchant.order), deepcopy(unrelated)]}
            if arguments.get("order_number") == "order-2":
                if name == "get_order":
                    if unreadable:
                        raise HouseholdError("temporary detail failure")
                    return deepcopy(unrelated)
                if name == "order_tracking":
                    return {"orderNumber": "order-2", "status": "unpaid_order"}
            return original_call(name, arguments, **kwargs)

        self.merchant.call = call
        self.browser.vipps_request_state = "sent"

        unresolved = self.call("reconcile", confirmation_id="original")

        self.assertFalse(unresolved["confirmed"])
        retained = self.app.store.read()["pending_checkout"]
        self.assertNotIn("unpaid_order_id", retained)
        self.assertNotIn("unpaid_order_binding_source", retained)
        self.assertNotIn("candidate_binding_ambiguous", retained)

        unreadable = False
        resolved = self.call("reconcile", confirmation_id="original")

        self.assertFalse(resolved["confirmed"])
        self.assertEqual(resolved["unpaid_order_id"], "order-1")
        retained = self.app.store.read()["pending_checkout"]
        self.assertEqual(retained["unpaid_order_id"], "order-1")
        self.assertEqual(retained["unpaid_order_binding_source"], "oda_reconciled_exact_order")
        self.assertEqual(self.browser.clicks, 0)

    def test_expired_unbound_vipps_dispatch_binds_one_matching_order_for_recovery(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
            pending["status"] = "awaiting_user_payment"
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {
                "tab_id": "original-tab", "expected_total": 24640,
                "gateway_url_digest": "b" * 64, "order_id": None,
            }
        self.browser.vipps_request_state = "expired"

        expired = self.call("reconcile", confirmation_id="original")

        self.assertFalse(expired["confirmed"])
        self.assertTrue(expired["recovery_preparation_available"])
        retained = self.app.store.read()["pending_checkout"]
        self.assertEqual(retained["unpaid_order_id"], "order-1")
        self.assertEqual(
            retained["unpaid_order_binding_source"], "oda_reconciled_exact_order",
        )

        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        prepared = self.call("prepare", recovery=True)

        self.assertTrue(prepared["recovery"])
        self.assertEqual(prepared["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 0)

    def test_inferred_unpaid_order_cannot_confirm_after_losing_the_open_vipps_request(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
            pending.pop("vipps_expiry_gateway_digest")
            pending.update(vipps_request_status="sent", vipps_request_attempted_at=self.now.isoformat())
        self.browser.vipps_request_state = "sent"
        self.assertFalse(self.call("reconcile", confirmation_id="original")["confirmed"])
        pending = self.app.store.read()["pending_checkout"]
        self.assertEqual(pending["unpaid_order_id"], "order-1")
        self.assertEqual(pending["unpaid_order_binding_source"], "oda_reconciled_exact_order")

        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        self.merchant.status = "paid_and_modifiable"
        self.browser.vipps_request_state = "unknown"
        held = self.call("reconcile", confirmation_id="original")
        self.assertFalse(held["confirmed"])
        self.assertFalse(held["retry_allowed"])
        self.assertFalse(held.get("recovery_preparation_available"))
        self.assertEqual(self.app.store.read()["pending_checkout"]["vipps_request_status"], "sent")

        self.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "sent", "terminal_status": "ACCEPTED"}
        self.assertTrue(self.call("reconcile", confirmation_id="original")["confirmed"])
        self.assertTrue(self.call("reconcile", confirmation_id="original")["idempotent"])
        self.assertEqual(self.browser.clicks, 0)

    def test_retry_page_does_not_override_a_recorded_active_vipps_request(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["unpaid_order_binding_source"] = "oda_retry_available_page"
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {
                "tab_id": "original-tab", "expected_total": 24640,
                "gateway_url_digest": "b" * 64, "order_id": "order-1",
            }
        self.merchant.status = "paid_and_not_modifiable"
        self.browser.payment_state = "retry_available"
        self.browser.vipps_request_state = "sent"

        result = self.call("reconcile", confirmation_id="original")

        self.assertFalse(result["confirmed"])
        self.assertTrue(result["awaiting_user_payment"])
        self.assertNotIn("recovery_preparation_available", result)
        self.assertNotIn("next_action", result)
        self.assertEqual(self.browser.clicks, 0)
        self.assertEqual(self.browser.recovery_surface, "order")

    def test_original_vipps_request_becoming_active_after_review_blocks_dispatch(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
        self.browser.payment_state = "retry_available"
        prepared = self.call("prepare", recovery=True, order_id="order-1")
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["vipps_request_status"] = "sent"
            pending["vipps_request_context"] = {
                "tab_id": "original-tab", "expected_total": 24640,
                "gateway_url_digest": "b" * 64, "order_id": "order-1",
            }

        with self.assertRaisesRegex(HouseholdError, "not positively closed"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])

        self.assertEqual(self.browser.clicks, 0)

    def test_exact_retry_rejects_non_payment_tracking_states(self):
        for tracking_status in ("picking", "delivered", "cancelled", "nonsense", ""):
            with self.subTest(tracking_status=tracking_status):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = deepcopy(self.original)
                    pending = state["pending_checkout"]
                    pending.pop("unpaid_order_id")
                    pending.pop("unpaid_order_binding_source")
                    pending.pop("vipps_request_status")
                    pending.pop("vipps_request_context", None)
                    pending.pop("vipps_expiry_gateway_digest", None)
                self.merchant.status = tracking_status
                self.browser.payment_state = "retry_available"

                with self.assertRaisesRegex(HouseholdError, "no longer unpaid"):
                    self.call("prepare", recovery=True, order_id="order-1")

                self.assertEqual(self.browser.clicks, 0)

    def test_exact_retry_rejects_concurrent_post_checkout_orders(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
        original_call = self.merchant.call

        def call(name, arguments, **kwargs):
            if name == "get_orders":
                return {"orders": [deepcopy(self.merchant.order), {"orderNumber": "order-2"}]}
            return original_call(name, arguments, **kwargs)

        self.merchant.call = call
        self.browser.payment_state = "retry_available"

        with self.assertRaisesRegex(HouseholdError, "exactly one new merchant order"):
            self.call("prepare", recovery=True, order_id="order-1")

        self.assertEqual(self.browser.clicks, 0)

    def test_clicking_without_exact_vipps_request_never_confirms_stale_paid_tracking(self):
        for payment_state in ("retry_available", "unknown"):
            with self.subTest(payment_state=payment_state):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = deepcopy(self.original)
                    pending = state["pending_checkout"]
                    pending.pop("vipps_request_status")
                    pending.pop("vipps_request_context", None)
                    pending.pop("vipps_expiry_gateway_digest", None)
                    pending.pop("unpaid_order_id")
                    pending.pop("unpaid_order_binding_source")
                self.merchant.status = "unpaid_order"
                self.browser.payment_state = "retry_available"
                prepared = self.call("prepare", recovery=True, order_id="order-1")
                with self.app.store.locked() as state:
                    state["pending_checkout"]["recovery"]["status"] = "clicking"
                self.merchant.status = "paid_and_not_modifiable"
                self.browser.payment_state = payment_state

                result = self.call("reconcile", confirmation_id=prepared["confirmation_id"])

                self.assertFalse(result["confirmed"])
                self.assertIsNotNone(self.app.store.read()["pending_checkout"])
                self.assertEqual(self.browser.clicks, 0)

    def test_bank_challenge_recovery_survives_restart_and_lost_browser_without_repayment(self):
        prepared = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        context = {"tab_id": "owned", "payment_id": "123456"}
        def submit(cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            return {"authentication_context": context}
        self.browser.submit_payment_recovery = submit
        self.browser.checkout_payment_authentication = lambda actual, **kwargs: {"active": True, "challenge": True}
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["authentication_required"])
        self.assertEqual(result["summary"], prepared["summary"])
        self.assertEqual(result["payment_method"], "saved_card")
        self.assertEqual(result["confirmation_id"], prepared["confirmation_id"])
        self.assertEqual(result["original_confirmation_id"], "original")
        self.assertEqual(self.app.store.read()["pending_checkout"]["recovery"]["authentication_context"], context)
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now + timedelta(days=1)
        for observed, status in [({"active": True, "challenge": True}, "challenge"),
                                 ({"active": True, "challenge": False}, "awaiting_outcome"), (None, "unavailable")]:
            self.browser.checkout_payment_authentication = lambda actual, **kw: observed
            for action, args in [("reconcile", {"confirmation_id": prepared["confirmation_id"]}),
                                 ("confirm", {"confirmation_id": prepared["confirmation_id"]})]:
                result = self.call(action, **args)
                self.assertEqual(result["authentication_status"], status)
                self.assertFalse(result["recovery_preparation_available"])
                self.assertFalse(result["retry_allowed"])
                self.assertNotIn("authentication_context", result)
        fresh = self.call("prepare", recovery=True)
        self.assertTrue(fresh["recovery"])
        self.assertNotEqual(fresh["confirmation_id"], prepared["confirmation_id"])
        self.assertEqual(self.browser.clicks, 1)
        self.merchant.status = "paid_and_modifiable"
        self.assertTrue(self.call("reconcile", confirmation_id=fresh["confirmation_id"])["confirmed"])
        self.assertEqual(self.browser.clicks, 1)

    def test_recovery_keeps_unresolved_marker_after_unbound_capture_and_restart(self):
        prepared = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        def submit(cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            return {"payment_failed": True, "order_id": "order-1"}
        self.browser.submit_payment_recovery = submit
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(result["authentication_status"], "unavailable")
        self.assertTrue(self.app.store.read()["pending_checkout"]["recovery"]["authentication_unresolved"])
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        for action in ("reconcile", "confirm", "authenticate"):
            result = self.call(action, confirmation_id=prepared["confirmation_id"])
            self.assertFalse(result["retry_allowed"])
            self.assertTrue(result["payment_followup_required"])
        self.assertEqual(self.browser.clicks, 1)
        self.merchant.status = "paid_and_modifiable"
        self.assertTrue(self.call("reconcile", confirmation_id=prepared["confirmation_id"])["confirmed"])

    def test_original_bank_context_can_inspect_same_order_review_when_observation_is_unavailable(self):
        with self.app.store.locked() as state:
            state["pending_checkout"]["authentication_context"] = {"tab_id": "owned", "payment_id": "123456"}
        self.browser.checkout_payment_authentication = lambda *a, **kw: None
        result = self.prepare()
        self.assertTrue(result["recovery"])
        self.assertEqual(result["order_id"], "order-1")
        self.assertEqual(self.app.store.read()["pending_checkout"]["authentication_context"],
                         {"tab_id": "owned", "payment_id": "123456"})
        self.assertEqual(self.browser.clicks, 0)

    def test_bank_app_selection_is_once_even_after_lost_response_and_restart(self):
        context = {"tab_id": "owned", "payment_id": "123456"}
        with self.app.store.locked() as state:
            state["pending_checkout"]["authentication_context"] = context
        self.browser.checkout_payment_authentication = lambda *a, **kw: {"active": True, "challenge": True}
        choices = []
        def choose(actual, before_choice, **kwargs):
            self.assertEqual(actual, context)
            self.assertFalse(self.app.store.read()["pending_checkout"].get("bank_app_choice_attempted"))
            before_choice()
            self.assertTrue(self.app.store.read()["pending_checkout"]["bank_app_choice_attempted"])
            choices.append(True)
            raise HouseholdError("lost method-selection response")
        self.browser.choose_checkout_bank_app = choose
        with self.assertRaisesRegex(HouseholdError, "lost method"):
            self.call("authenticate", confirmation_id="original")
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        for _ in range(2):
            result = self.call("authenticate", confirmation_id="original")
            self.assertTrue(result["bank_app_choice_attempted"])
            self.assertTrue(result["authentication_required"])
        self.assertEqual(choices, [True])
        self.assertEqual(self.browser.clicks, 0)
        self.merchant.status = "paid_and_modifiable"
        held = self.call("authenticate", confirmation_id="original")
        self.assertFalse(held["confirmed"])
        self.assertTrue(held["authentication_required"])
        self.assertEqual(choices, [True])
        self.browser.checkout_payment_authentication = lambda *a, **kw: None
        self.assertTrue(self.call("authenticate", confirmation_id="original")["confirmed"])
        self.assertEqual(choices, [True])
        self.assertEqual(self.browser.clicks, 0)

    def test_bank_app_missing_chooser_and_changed_journal_do_not_claim_selection(self):
        with self.app.store.locked() as state:
            state["pending_checkout"]["authentication_context"] = {"tab_id": "owned", "payment_id": "123456"}
        self.browser.checkout_payment_authentication = lambda *a, **kw: {"active": True, "challenge": True}
        self.browser.choose_checkout_bank_app = lambda *a, **kw: {"chosen": False}
        result = self.call("authenticate", confirmation_id="original")
        self.assertFalse(result["bank_app_method_chosen"])
        self.assertFalse(result["bank_app_choice_attempted"])
        def changed(actual, before_choice, **kwargs):
            with self.app.store.locked() as state:
                state["pending_checkout"]["authentication_context"]["payment_id"] = "987654"
            before_choice()
            self.fail("must stop before bank method selection")
        self.browser.choose_checkout_bank_app = changed
        with self.assertRaisesRegex(HouseholdError, "pending payment changed"):
            self.call("authenticate", confirmation_id="original")
        self.assertNotIn("bank_app_choice_attempted", self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_bank_app_selection_uses_dispatched_recovery_context_and_confirmation(self):
        prepared = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        context = {"tab_id": "recovery", "payment_id": "987654"}
        def submit(cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            return {"authentication_context": context}
        self.browser.submit_payment_recovery = submit
        self.browser.checkout_payment_authentication = lambda *a, **kw: {"active": True, "challenge": True}
        self.call("confirm", confirmation_id=prepared["confirmation_id"])
        def choose(actual, before_choice, **kwargs):
            self.assertEqual(actual, context)
            before_choice()
            pending = self.app.store.read()["pending_checkout"]
            self.assertTrue(pending["recovery"]["bank_app_choice_attempted"])
            self.assertNotIn("bank_app_choice_attempted", pending)
            return {"chosen": True}
        self.browser.choose_checkout_bank_app = choose
        with self.assertRaisesRegex(HouseholdError, "current payment"):
            self.call("authenticate", confirmation_id="original")
        result = self.call("authenticate", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["bank_app_method_chosen"])
        self.assertTrue(result["bank_app_choice_attempted"])
        self.assertEqual(self.browser.clicks, 1)

    def test_late_mathem_failure_persists_and_recovers_only_the_original_order(self):
        from unittest import mock
        self.settings.update(provider="mathem", checkout_payment={"method": "saved_card"})
        root = str(Path(self.temp.name) / "mathem")
        self.app = Application(StateStore(root, self.settings), self.merchant, self.browser)
        self.merchant.order["currency"] = "SEK"
        amounts = deepcopy(AMOUNTS)
        amounts["other_fees"] = {"Avgift för liten varukorg": 199.0}
        breakdown = {"product_discount": None, "delivery_discount": None}
        original_review = self.browser.review_payment_recovery
        def review(*args, **kwargs):
            return {**original_review(*args, **kwargs), "amounts_minor": {
                **_oda_checkout_amounts_minor(amounts, provider="mathem"), "discount_breakdown": breakdown}}
        self.browser.review_payment_recovery = review
        with self.app.store.locked() as state:
            state["pending_checkout"] = deepcopy(self.original)
            pending = state["pending_checkout"]
            pending["authentication_context"] = {"tab_id": "owned", "payment_id": "123456"}
            pending["checkout_payment"] = deepcopy(state["checkout_payment"])
            pending["browser_review"]["payment_display"] = "•••• 1234"
            pending["browser_review"]["amounts"] = amounts
            pending["browser_review"]["discount_breakdown"] = breakdown
            pending["summary"]["payment_method"] = "saved_card"
            pending["summary"]["delivery"]["slot"]["slot_ref"] = "mathem:2026-09-12:70"
        before = self.app.store.read()["pending_checkout"]
        failure = {"payment_failed": True, "order_id": "order-1"}
        self.browser.checkout_payment_authentication = mock.Mock(return_value=None)
        self.browser.checkout_payment_failure = mock.Mock(return_value=failure)
        result = self.call("reconcile", confirmation_id="original")
        self.assertTrue(result["payment_failed"])
        self.assertTrue(result["recovery_preparation_available"])
        self.assertEqual(self.app.store.read()["pending_checkout"], {**before, "payment_failure": failure})
        self.app = Application(StateStore(root, self.settings), self.merchant, self.browser)
        self.browser.checkout_payment_failure.reset_mock()
        self.assertTrue(self.call("authenticate", confirmation_id="original")["payment_failed"])
        original_call = self.merchant.call
        unrelated = {**deepcopy(self.merchant.order), "orderNumber": "order-2"}
        def exact_failure_outside_order_page(name, arguments, **kwargs):
            if name == "get_orders":
                return {"orders": [deepcopy(unrelated)]}
            return original_call(name, arguments, **kwargs)
        self.merchant.call = exact_failure_outside_order_page
        prepared = self.prepare()
        self.assertEqual(prepared["order_id"], "order-1")
        self.browser.checkout_payment_failure.assert_not_called()
        self.assertEqual(self.browser.clicks, 0)
        context = {"tab_id": "recovery-tab", "payment_id": "234567"}
        self.browser.checkout_payment_authentication.return_value = {"active": True, "challenge": True}
        def challenged(cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            return {"authentication_context": context}
        self.browser.submit_payment_recovery = challenged
        cid = prepared["confirmation_id"]
        self.assertTrue(self.call("confirm", confirmation_id=cid)["authentication_required"])
        pending = self.app.store.read()["pending_checkout"]
        self.browser.checkout_payment_authentication.return_value = None
        self.browser.checkout_payment_failure.return_value = None
        unknown = self.call("reconcile", confirmation_id=cid)
        self.assertEqual(unknown["authentication_status"], "unavailable")
        self.assertFalse(unknown["recovery_preparation_available"])
        self.assertEqual(self.app.store.read()["pending_checkout"], pending)
        self.browser.checkout_payment_failure.return_value = {**failure, "order_id": "another"}
        with self.assertRaisesRegex(HouseholdError, "another merchant change"):
            self.call("reconcile", confirmation_id=cid)
        self.assertEqual(self.app.store.read()["pending_checkout"], pending)
        self.browser.checkout_payment_failure.return_value = failure
        self.browser.checkout_payment_failure.reset_mock()
        failed = self.call("reconcile", confirmation_id=cid)
        self.assertTrue(failed["payment_failed"])
        self.assertTrue(failed["recovery_preparation_available"])
        self.assertNotIn("recovery_payment_unconfirmed", failed)
        self.browser.checkout_payment_failure.assert_called_once_with(context, deadline=mock.ANY)
        retained = self.app.store.read()["pending_checkout"]
        self.assertEqual({k: v for k, v in retained.items() if k != "recovery"}, {**before, "payment_failure": failure})
        self.assertEqual(retained["recovery"], {**pending["recovery"], "payment_failure": failure})
        self.app = Application(StateStore(root, self.settings), self.merchant, self.browser)
        fresh = self.prepare()
        self.assertNotEqual(fresh["confirmation_id"], cid)
        archived = deepcopy(self.app.store.read()["protected_results"][cid])
        self.assertEqual(archived["failed_attempt"], retained["recovery"])
        for action in ("confirm", "reconcile", "authenticate"):
            self.assertTrue(self.call(action, confirmation_id=cid)["payment_failed"])
        self.assertEqual(self.browser.clicks, 1)
        self.browser.submit_payment_recovery = MerchantBrowser.submit_payment_recovery.__get__(self.browser)
        self.assertTrue(self.call("confirm", confirmation_id=fresh["confirmation_id"])["confirmed"])
        self.assertTrue(self.call("reconcile", confirmation_id="original")["confirmed"])
        self.assertFalse(self.call("reconcile", confirmation_id=cid)["confirmed"])
        self.assertEqual(self.app.store.read()["protected_results"][cid], archived)
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 2)

    def test_late_mathem_failure_rejects_other_order_and_concurrent_change(self):
        self.app.provider = "mathem"
        self.merchant.order["currency"] = "SEK"
        with self.app.store.locked() as state:
            state["pending_checkout"]["authentication_context"] = {"tab_id": "owned", "payment_id": "123456"}
            state["pending_checkout"]["summary"]["delivery"]["slot"]["slot_ref"] = "mathem:2026-09-12:70"
        self.browser.checkout_payment_authentication = lambda *a, **kw: None
        before = self.app.store.read()["pending_checkout"]
        self.browser.checkout_payment_failure = lambda *a, **kw: {"payment_failed": True, "order_id": "another"}
        with self.assertRaisesRegex(HouseholdError, "another merchant order"):
            self.call("reconcile", confirmation_id="original")
        self.assertEqual(self.app.store.read()["pending_checkout"], before)
        def changed(*a, **kw):
            with self.app.store.locked() as state:
                state["pending_checkout"]["authentication_context"]["payment_id"] = "987654"
            return {"payment_failed": True, "order_id": "order-1"}
        self.browser.checkout_payment_failure = changed
        with self.assertRaisesRegex(HouseholdError, "changed while resolving"):
            self.call("reconcile", confirmation_id="original")
        self.assertNotIn("payment_failure", self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_mathem_retry_can_omit_only_the_cancelled_delivery_and_credit_rows(self):
        settings = {"provider": "mathem", "household": "Synthetic", "checkout_payment": {"method": "saved_card"}}
        self.app = Application(StateStore(Path(self.temp.name) / "mathem", settings), self.merchant, self.browser)
        self.merchant.order.update(currency="SEK", grossAmount=227.40)
        pending = deepcopy(self.original)
        pending["cart"]["totalGrossAmount"] = 227.40
        pending["summary"] = cart_summary(pending["cart"])
        pending["summary"]["delivery"]["slot"] = {
            "slot_ref": "mathem:2026-09-12:70", "provider_slot_id": 70,
            "start_at": "2026-09-12T05:00:00Z", "end_at": "2026-09-12T11:00:00Z",
            "price_kind": "exact", "price_ore": 0, "selected": True,
        }
        pending["checkout_payment"] = deepcopy(self.app.store.read()["checkout_payment"])
        amounts = {**AMOUNTS, "delivery_price": 79.0, "discounts": -79.0,
                   "other_fees": {"Avgift för liten varukorg": 199.0}, "provider_total": 227.40}
        pending["browser_review"].update(amounts=amounts, payment_display="•••• 1234",
            discount_breakdown={"product_discount": None, "delivery_discount": -79.0})
        current = {**_oda_checkout_amounts_minor(amounts, provider="mathem"), "delivery_price": None,
                   "discounts": None, "discount_breakdown": {"product_discount": None, "delivery_discount": None}}
        def review(cart, order_id, *, expected_binding, payment, **kwargs):
            return {"order_id": order_id, "binding": expected_binding, "payment_choice": payment,
                    "payment_display": "•••• 1234", "amounts_minor": deepcopy(current)}
        self.browser.review_payment_recovery = review
        with self.app.store.locked() as state:
            state["pending_checkout"] = deepcopy(pending)
        prepared = self.prepare()
        self.assertEqual(prepared["summary"]["total"], 227.40)
        self.assertIsNone(prepared["summary"]["amounts"]["delivery_price"])
        self.assertIsNone(prepared["summary"]["amounts"]["discounts"])
        self.assertEqual(prepared["summary"]["discount_breakdown"], current["discount_breakdown"])
        self.assertEqual(prepared["summary"]["delivery"]["slot"]["price_ore"], 0)
        self.assertEqual({k: v for k, v in self.app.store.read()["pending_checkout"].items() if k != "recovery"}, pending)
        omitted = deepcopy(current)
        current.update(delivery_price=7900, discounts=-7900,
                       discount_breakdown={"product_discount": None, "delivery_discount": -7900})
        with self.app.store.locked() as state:
            state["pending_checkout"] = deepcopy(pending)
        retained = self.prepare()
        self.assertEqual(retained["summary"]["discount_breakdown"]["delivery_discount"], -79.0)
        current = omitted
        for changed_slot, changed_breakdown, changed_current in [
                ({"price_kind": "exact", "price_ore": 1}, None, {}),
                ({"price_kind": "from", "price_ore": 0}, None, {}),
                ({}, None, {}),
                (None, {"product_discount": -1.0, "delivery_discount": -78.0}, {}),
                (None, None, {"delivery_price": 7900}),
                (None, None, {"discounts": -7900}),
                (None, None, {"delivery_price": 0, "discounts": 0}),
                (None, None, {"bags": 1171}),
                (None, None, {"provider_total": 22741})]:
            with self.subTest(slot=changed_slot, original_discount=changed_breakdown, retry=changed_current):
                bad = deepcopy(pending)
                if changed_slot is not None:
                    bad["summary"]["delivery"]["slot"] = changed_slot
                if changed_breakdown is not None:
                    bad["browser_review"]["discount_breakdown"] = changed_breakdown
                with self.app.store.locked() as state:
                    state["pending_checkout"] = bad
                saved_current = deepcopy(current)
                current.update(changed_current)
                with self.assertRaises(HouseholdError):
                    self.prepare()
                self.assertEqual(self.app.store.read()["pending_checkout"], bad)
                current = saved_current
        self.assertEqual(self.browser.clicks, 0)

    def test_oda_addition_challenge_reports_saved_card_with_global_vipps_preference(self):
        with self.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending["order_change"] = {"order_id": "order-1", "status": "editing",
                "before": {"order": deepcopy(self.merchant.order)},
                "binding": {"account_reference_digest": "a" * 64, "receipt_address": "Example street 1"}}
            pending["cart"] = {"items": deepcopy(CART["items"]), "totalGrossAmount": 16.70}
            pending["summary"] = {**cart_summary(pending["cart"]), "payment": "•••• 1234"}
            pending["authentication_context"] = {"tab_id": "owned", "payment_id": "123456"}
        before = self.app.store.read()["pending_checkout"]
        self.browser.checkout_payment_authentication = lambda *a, **kw: {"active": True, "challenge": True}
        result = self.prepare()
        self.assertTrue(result["authentication_required"])
        self.assertEqual(result["payment_method"], "saved_card")
        self.assertEqual(result["summary"], before["summary"])
        self.assertEqual(result["confirmation_id"], "original")
        self.assertFalse(result["recovery_preparation_available"])
        self.assertEqual(self.app.store.read()["pending_checkout"], before)
        self.assertEqual(self.app.store.read()["checkout_payment"]["method"], "vipps")
        self.assertEqual(self.merchant.calls, [])
        self.assertEqual(self.browser.clicks, 0)

    def test_lost_response_restart_and_expiry_never_repeat_dispatch(self):
        prepared = self.prepare()
        self.browser.lost_response = True
        with self.assertRaisesRegex(HouseholdError, "response lost"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(self.app.store.read()["pending_checkout"]["recovery"]["status"], "clicking")
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.now += timedelta(days=1)
        self.app._now = lambda: self.now
        for key in ("original", prepared["confirmation_id"]):
            self.assertFalse(self.call("confirm", confirmation_id=key)["confirmed"])
        with self.assertRaisesRegex(HouseholdError, "payment-started page"):
            self.prepare()  # The synthetic lost click has no current payable-page proof.
        self.assertEqual(self.browser.clicks, 1)
        self.merchant.status = "paid_and_modifiable"
        self.assertTrue(self.call("reconcile", confirmation_id=prepared["confirmation_id"])["confirmed"])
        self.assertTrue(self.call("confirm", confirmation_id="original")["confirmed"])
        self.assertEqual(self.browser.clicks, 1)

    def test_expired_review_and_preclick_drift_preserve_original(self):
        prepared = self.prepare()
        self.now += timedelta(minutes=21)
        with self.assertRaisesRegex(HouseholdError, "expired"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        again = self.prepare()
        self.assertNotEqual(again["confirmation_id"], prepared["confirmation_id"])
        self.browser.precondition_failure = True
        with self.assertRaises(CheckoutPreconditionError):
            self.call("confirm", confirmation_id=again["confirmation_id"])
        self.assertEqual(self.app.store.read()["pending_checkout"], self.original)
        self.assertEqual(self.browser.clicks, 0)

    def test_wrong_goods_amount_delivery_or_cancelled_order_never_prepare(self):
        changes = [lambda: self.merchant.order.update(grossAmount=247),
                   lambda: self.merchant.order["products"][0].update(quantity=2),
                   lambda: self.merchant.order.update(deliverySlotDisplay="Lør 12. september 09:00 - 13:00"),
                   lambda: self.merchant.order.update(deliveryAddress="Another address"),
                   lambda: setattr(self.merchant, "status", "cancelled")]
        original_order = deepcopy(self.merchant.order)
        for change in changes:
            with self.subTest(change=change):
                self.merchant.order = deepcopy(original_order)
                self.merchant.status = "unpaid_order"
                change()
                with self.assertRaises(HouseholdError):
                    self.prepare()
                self.assertEqual(self.app.store.read()["pending_checkout"], self.original)
        self.assertEqual(self.browser.clicks, 0)

    def test_changed_fee_split_or_payment_requires_another_review(self):
        for mutation in (lambda r: r.update(payment_display="•••• 1234"),
                         lambda r: r["amounts_minor"].update(bags=1200)):
            self.browser.review_change = mutation
            with self.assertRaises(HouseholdError):
                self.prepare()
        self.assertEqual(self.browser.clicks, 0)

    def test_oda_new_order_recovery_normalizes_only_omitted_zero_fees(self):
        from unittest import mock

        self.browser.submit_payment_recovery = mock.Mock(
            side_effect=AssertionError("prepare must not submit recovery"),
        )
        original_amounts = {
            "product_subtotal": 2457.30,
            "delivery_price": 0.0,
            "discounts": -93.0,
            "deposits": None,
            "bags": 30.17,
            "other_fees": None,
            "provider_total": 2394.47,
        }
        retry_amounts = _oda_checkout_amounts_minor(original_amounts)

        def seed(delivery_price):
            pending = deepcopy(self.original)
            pending["cart"]["totalGrossAmount"] = 2394.47
            pending["summary"] = {
                **cart_summary(pending["cart"]),
                "payment_method": "vipps",
            }
            pending["summary"]["delivery"]["slot"] = {
                "slot_ref": "oda:2026-09-12:70",
                "provider_slot_id": 70,
                "start_at": "2026-09-12T05:00:00Z",
                "end_at": "2026-09-12T11:00:00Z",
                "price_kind": "exact",
                "price_ore": 0,
                "selected": True,
            }
            pending["browser_review"]["amounts"] = {
                **original_amounts,
                "delivery_price": delivery_price,
            }
            with self.app.store.locked() as state:
                state["pending_checkout"] = pending
            self.merchant.order["grossAmount"] = 2394.47
            self.merchant.calls.clear()
            return pending

        for original_delivery, retry_delivery in ((0.0, None), (None, 0)):
            with self.subTest(original=original_delivery, retry=retry_delivery):
                pending = seed(original_delivery)
                self.browser.review_change = lambda review, value=retry_delivery: review[
                    "amounts_minor"
                ].update({**retry_amounts, "delivery_price": value})
                prepared = self.prepare()
                self.assertEqual(prepared["summary"]["total"], 2394.47)
                retained = self.app.store.read()["pending_checkout"]
                review = retained["recovery"]["browser_review"]["amounts_minor"]
                self.assertEqual(review, {
                    **retry_amounts,
                    "delivery_price": retry_delivery,
                })
                self.assertEqual(
                    {key: value for key, value in retained.items() if key != "recovery"},
                    pending,
                )
                self.assertEqual(retained["recovery"]["status"], "awaiting_confirmation")
                self.assertNotIn("payment_requested_at", retained["recovery"])
                self.assertEqual(self.browser.clicks, 0)
                self.browser.submit_payment_recovery.assert_not_called()

        for changed in (
            {"delivery_price": 1},
            {"delivery_price": True},
            {"delivery_price": 0.0},
            {"delivery_price": "0"},
            {"deposits": 1},
            {"bags": 3018},
            {"discounts": -9299},
            {"other_fees": {"Ukjent": 0}},
            {"provider_total": 239448},
            {"product_subtotal": 245730.0},
            {"discounts": False},
            {"provider_total": 239447.0},
        ):
            with self.subTest(changed=changed):
                pending = seed(0.0)
                self.browser.review_change = lambda review, value=changed: review[
                    "amounts_minor"
                ].update({**retry_amounts, "delivery_price": None, **value})
                with self.assertRaisesRegex(HouseholdError, "Recovery fees differ"):
                    self.prepare()
                self.assertEqual(self.app.store.read()["pending_checkout"], pending)
                self.assertEqual(self.browser.clicks, 0)
                self.browser.submit_payment_recovery.assert_not_called()

        for malformed in ("missing", "extra", "nested_float"):
            with self.subTest(malformed=malformed):
                pending = seed(0.0)
                def change(review, kind=malformed):
                    review["amounts_minor"].update({**retry_amounts, "delivery_price": None})
                    if kind == "missing":
                        review["amounts_minor"].pop("deposits")
                    elif kind == "extra":
                        review["amounts_minor"]["unexpected"] = 0
                    else:
                        review["amounts_minor"]["other_fees"] = {
                            "Tillegg for mindre bestilling": 0.0,
                        }
                self.browser.review_change = change
                with self.assertRaisesRegex(HouseholdError, "Recovery fees differ"):
                    self.prepare()
                self.assertEqual(self.app.store.read()["pending_checkout"], pending)
                self.assertEqual(self.browser.clicks, 0)
                self.browser.submit_payment_recovery.assert_not_called()

        for changed in ("order", "binding"):
            with self.subTest(changed_review_identity=changed):
                pending = seed(0.0)
                def change(review, field=changed):
                    review["amounts_minor"].update({**retry_amounts, "delivery_price": None})
                    if field == "order":
                        review["order_id"] = "order-2"
                    else:
                        review["binding"] = {
                            **review["binding"],
                            "account_reference_digest": "b" * 64,
                        }
                self.browser.review_change = change
                with self.assertRaisesRegex(HouseholdError, "exact order binding"):
                    self.prepare()
                self.assertEqual(self.app.store.read()["pending_checkout"], pending)
                self.assertEqual(self.browser.clicks, 0)
                self.browser.submit_payment_recovery.assert_not_called()

        pending = seed(0.0)
        pending.pop("vipps_request_status")
        pending.pop("vipps_request_context", None)
        pending.pop("vipps_expiry_gateway_digest", None)
        pending.pop("unpaid_order_id")
        pending.pop("unpaid_order_binding_source")
        with self.app.store.locked() as state:
            state["pending_checkout"] = deepcopy(pending)
        self.browser.payment_state = "retry_available"
        self.browser.review_change = lambda review: review["amounts_minor"].update(
            {**retry_amounts, "delivery_price": None, "bags": 3018},
        )
        with self.assertRaisesRegex(HouseholdError, "Recovery fees differ"):
            self.call("prepare", recovery=True, order_id="order-1")
        self.assertEqual(self.app.store.read()["pending_checkout"], pending)
        self.assertEqual(self.browser.clicks, 0)
        self.browser.submit_payment_recovery.assert_not_called()

    def test_paid_race_before_click_preserves_original_without_payment(self):
        prepared = self.prepare()
        self.merchant.status = "paid_and_modifiable"
        with self.assertRaisesRegex(HouseholdError, "no longer unpaid"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(self.browser.clicks, 0)
        self.assertTrue(self.call("reconcile", confirmation_id="original")["confirmed"])


    def test_explicit_saved_card_recovery_preserves_original_and_global_choice(self):
        prepared = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertEqual(prepared["summary"]["payment_method"], "saved_card")
        pending = self.app.store.read()["pending_checkout"]
        self.assertEqual(pending["recovery"]["browser_review"]["payment_choice"], {"method": "saved_card", "card_last4": None})
        self.assertEqual({k: v for k, v in pending.items() if k != "recovery"}, self.original)
        self.assertEqual(self.app.store.read()["checkout_payment"], self.original["checkout_payment"])
        with self.app.store.locked() as state:
            state["profile"]["diet"]["allergies_or_sensitivities"] = ["mustard"]
        revised = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(revised["reprepared"])
        self.assertEqual(revised["summary"]["payment"], "•••• 1234")
        self.assertEqual(revised["summary"]["payment_method"], "saved_card")
        findings = revised["summary"]["dietary_assessment"]["findings"]
        self.assertTrue(findings)
        held = self.call("confirm", confirmation_id=revised["confirmation_id"])
        self.assertTrue(held["dietary_review_required"])
        self.assertEqual(held["summary"]["payment_method"], "saved_card")
        self.assertEqual(held["summary"]["payment"], "•••• 1234")
        result = self.call("confirm", confirmation_id=revised["confirmation_id"],
                           dietary_review=[row["finding_id"] for row in findings])
        self.assertTrue(result["confirmed"])
        self.assertEqual(self.browser.clicks, 1)
        self.assertEqual(self.app.store.read()["checkout_payment"], self.original["checkout_payment"])
        self.assertTrue(self.call("confirm", confirmation_id="original")["confirmed"])
        self.assertEqual(self.browser.clicks, 1)

    def test_recovery_standing_notice_uses_effective_payment_summary(self):
        self.app.confirmation_policy = "standing"
        with self.app.store.locked() as state:
            state["profile"]["diet"]["allergies_or_sensitivities"] = ["mustard"]
        prepared = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        findings = prepared["summary"]["dietary_assessment"]["findings"]
        with self.app.store.locked() as state:
            state["profile"]["diet"]["uncertainty_permissions"] = [
                {**{key: finding[key] for key in ("kind", "term", "product_ref", "condition")},
                 "accepted": True, "notify": True} for finding in findings]
        prepared = self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        held = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(held["notification_required"])
        summary = held["notice"]["payload"]["summary"]
        self.assertEqual(summary["payment_method"], "saved_card")
        self.assertEqual(summary["payment"], "•••• 1234")
        self.assertEqual(self.browser.clicks, 0)
        self.assertEqual(self.app.store.read()["pending_checkout"]["summary"]["payment_method"], "vipps")

    def test_waiting_second_confirm_reloads_dispatch_state_before_browser_access(self):
        from contextlib import contextmanager
        prepared = self.prepare()
        original_lock = self.app._browser_operation
        @contextmanager
        def another_confirm_won(deadline):
            with original_lock(deadline):
                with self.app.store.locked() as state:
                    state["pending_checkout"]["recovery"]["status"] = "clicking"
                yield
        self.app._browser_operation = another_confirm_won
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertFalse(result["confirmed"])
        self.assertTrue(result["awaiting_user_payment"])
        self.assertEqual(result["payment_request_state"], "unknown")
        self.assertTrue(result["recovery_preparation_available"])
        self.assertEqual(self.browser.clicks, 0)
        self.assertEqual(self.app.store.read()["pending_checkout"]["recovery"]["status"], "clicking")

    def test_original_required_result_notice_survives_both_recovery_outcomes(self):
        for dispatch_recovery in (False, True):
            with self.subTest(dispatch_recovery=dispatch_recovery):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = deepcopy(self.original)
                    state["protected_results"] = {}
                    state["checkout_notices"] = {"original-before": {
                        "confirmation_id": "original", "phase": "before_dispatch", "status": "sent",
                        "delivered": True, "notice_token": "original-before", "payload": {"findings": []}}}
                self.merchant.status = "unpaid_order"
                prepared = self.prepare()
                if dispatch_recovery:
                    result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
                else:
                    self.merchant.status = "paid_and_modifiable"
                    result = self.call("reconcile", confirmation_id="original")
                self.assertTrue(result["confirmed"])
                self.assertIn("notice", result)
                self.assertTrue(result["notice"]["dispatch"])
                replay = self.call("confirm", confirmation_id=prepared["confirmation_id"])
                self.assertEqual(replay["notice"]["notice_token"], result["notice"]["notice_token"])
                self.assertFalse(replay["notice"]["dispatch"])


class MathemAdditionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.merchant = Merchant()
        self.merchant.provider = "mathem"
        self.merchant.status = "unpaid_order_change"
        self.merchant.order = {"orderNumber": "order-1", "currency": "SEK", "grossAmount": 124.50,
            "products": [{"product_id": "4904", "quantity": 1}], "deliveryDate": "2026-09-13",
            "deliverySlotDisplay": "Sön 13. sep 14:00 - 16:00"}
        self.before = deepcopy(self.merchant.order)
        self.browser = MerchantBrowser(self.merchant)
        self.browser.order_followup = lambda *a, **kw: {}
        self.amounts = {key: None for key in AMOUNTS}
        self.amounts.update(product_subtotal=18.50, provider_total=18.50)
        self.settings = {"provider": "mathem", "household": "Synthetic", "checkout_payment": {"method": "saved_card"}}
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.now = datetime(2026, 9, 10, 7, tzinfo=timezone.utc)
        self.app._now = lambda: self.now
        self.binding = {"account_reference_digest": "a" * 64, "receipt_address": "Example street 1"}
        cart = {"items": [{"product_id": "4904", "name": "Wholegrain pasta", "quantity": 1, "price": 18.50}],
                "count": 1, "totalGrossAmount": 18.50, "deliverySlot": {"name": "Sön 13. sep 14:00 - 16:00"},
                "deliveryAddress": "Example street 1"}
        change = {"order_id": "order-1", "binding": self.binding,
                  "before": {"order": deepcopy(self.before), "tracking": {"status": "paid_and_modifiable"}}}
        with self.app.store.locked() as state:
            state["order_change"] = deepcopy(change)
            state["pending_checkout"] = {"confirmation_id": "original", "status": "uncertain",
                "expires_at": "2026-09-09T22:00:00+00:00", "cart": cart, "summary": cart_summary(cart),
                "orders_before": {"orders": [deepcopy(self.before)]}, "order_change": change,
                "browser_review": {"binding": self.binding, "payment_display": "•••• 1234", "amounts": self.amounts},
                "checkout_payment": deepcopy(state["checkout_payment"]),
                "payment_failure": {"payment_failed": True, "order_id": "order-1", "order_change_id": "change-1"}}
        self.original = self.app.store.read()["pending_checkout"]
        self.review_change = None
        self.options_seen = []
        def review(cart, order_id, *, payment, expected_binding, addition, **kwargs):
            self.options_seen.append(deepcopy(addition))
            assert order_id == "order-1" and expected_binding == self.binding
            assert addition["order_change_id"] == "change-1" and addition["before"]["order"] == self.before
            amounts = _oda_checkout_amounts_minor(self.amounts, provider="mathem")
            amounts.update(provider_total=1851, discount_breakdown={"product_discount": None, "delivery_discount": None})
            result = {"order_id": order_id, "binding": deepcopy(expected_binding), "payment_choice": deepcopy(payment),
                      "payment_display": "•••• 1234", "amounts_minor": amounts}
            if self.review_change:
                self.review_change(result)
            return result
        self.browser.review_payment_recovery = review
        def submit(cart, review, before_click, *, addition, **kwargs):
            assert addition["order_change_id"] == "change-1"
            before_click()
            self.browser.clicks += 1
            if self.browser.lost_response:
                raise HouseholdError("lost response after recovery click")
            self.accept()
        self.browser.submit_payment_recovery = submit

    def accept(self):
        self.merchant.status = "paid_and_modifiable"
        self.merchant.order.update(grossAmount=143.00, products=[{"product_id": "4904", "quantity": 2}])

    def call(self, action, **kwargs):
        return self.app.handle({"operation": "checkout", "action": action, **kwargs})

    def prepare(self):
        return self.call("prepare", recovery=True)

    def test_delayed_previous_result_notice_preserves_current_payment_page(self):
        self.merchant.status = "paid_and_modifiable"
        self.app._checkout_notice("previous", "before_dispatch", {"findings": []})
        self.browser.order_followup = lambda *a, **kw: self.fail("must not navigate away from the pending payment")
        result = self.app._checkout_result_notice({"confirmed": True, "confirmation_id": "previous",
                                                  "order_id": "order-1", "tracking_status": "paid_and_modifiable"})
        self.assertEqual(result["notice"]["phase"], "after_reconciliation")
        self.assertEqual(self.app.store.read()["pending_checkout"], self.original)

    def test_late_original_addition_failure_preserves_history_then_recovers_once(self):
        from unittest import mock
        context = {"tab_id": "owned", "payment_id": "123456"}
        failure = deepcopy(self.original["payment_failure"])
        with self.app.store.locked() as state:
            state["pending_checkout"].pop("payment_failure")
            state["pending_checkout"].update(authentication_context=context, bank_app_choice_attempted=True)
        pending = self.app.store.read()["pending_checkout"]
        self.browser.checkout_payment_authentication = mock.Mock(return_value=None)
        self.browser.checkout_payment_failure = mock.Mock(return_value=failure)
        result = self.call("reconcile", confirmation_id="original")
        self.assertTrue(result["payment_failed"])
        self.assertTrue(result["recovery_preparation_available"])
        self.browser.checkout_payment_failure.assert_called_once_with(context, deadline=mock.ANY, expected_order_id="order-1")
        self.assertEqual(self.app.store.read()["pending_checkout"], {**pending, "payment_failure": failure})
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        self.browser.checkout_payment_failure.reset_mock()
        prepared = self.prepare()
        self.assertEqual(prepared["summary"]["items"], pending["summary"]["items"])
        self.assertEqual(prepared["summary"]["total"], 18.50)
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["changed_existing_order"])
        self.assertTrue(self.call("reconcile", confirmation_id="original")["confirmed"])
        self.assertEqual(self.browser.clicks, 1)
        self.browser.checkout_payment_failure.assert_not_called()

    def test_late_addition_failure_rejects_target_base_and_concurrent_changes(self):
        from unittest import mock
        failure = deepcopy(self.original["payment_failure"])
        with self.app.store.locked() as state:
            state["pending_checkout"].pop("payment_failure")
            state["pending_checkout"]["authentication_context"] = {"tab_id": "owned", "payment_id": "123456"}
        pending = self.app.store.read()["pending_checkout"]
        self.browser.checkout_payment_authentication = mock.Mock(return_value=None)
        self.browser.checkout_payment_failure = mock.Mock(return_value=failure)
        for result in ({**failure, "order_id": "another"}, {"payment_failed": True, "order_id": "order-1"}):
            self.browser.checkout_payment_failure.return_value = result
            with self.assertRaisesRegex(HouseholdError, "must be bound"):
                self.call("reconcile", confirmation_id="original")
            self.assertEqual(self.app.store.read()["pending_checkout"], pending)
        self.browser.checkout_payment_failure.return_value = failure
        for drift in ({"grossAmount": 125.00}, {"products": [{"product_id": "4904", "quantity": 2}]},
                      {"deliverySlotDisplay": "Sön 13. sep 16:00 - 18:00"}, {"currency": "NOK"}):
            self.merchant.order = {**deepcopy(self.before), **drift}
            with self.assertRaisesRegex(HouseholdError, "paid order changed"):
                self.call("reconcile", confirmation_id="original")
            self.assertEqual(self.app.store.read()["pending_checkout"], pending)
        self.merchant.order = deepcopy(self.before)
        self.merchant.status = "paid_and_modifiable"
        with self.assertRaisesRegex(HouseholdError, "no longer unpaid"):
            self.call("reconcile", confirmation_id="original")
        self.merchant.status = "unpaid_order_change"
        def concurrent(*args, **kwargs):
            with self.app.store.locked() as state:
                state["pending_checkout"]["authentication_context"]["payment_id"] = "987654"
            return failure
        self.browser.checkout_payment_failure.side_effect = concurrent
        with self.assertRaisesRegex(HouseholdError, "changed while resolving"):
            self.call("reconcile", confirmation_id="original")
        self.assertNotIn("payment_failure", self.app.store.read()["pending_checkout"])
        self.assertEqual(self.browser.clicks, 0)

    def test_late_addition_resolution_preserves_active_auth_and_excludes_delivery(self):
        from unittest import mock
        context = {"tab_id": "owned", "payment_id": "123456"}
        pending = {**self.original, "authentication_context": context}
        pending.pop("payment_failure")
        self.browser.checkout_payment_authentication = mock.Mock(return_value={"active": True, "challenge": True})
        self.browser.checkout_payment_failure = mock.Mock(side_effect=AssertionError("must not resolve this attempt"))
        self.assertTrue(self.app._checkout_authentication_wait(pending, None)["authentication_required"])
        self.browser.checkout_payment_authentication.return_value = None
        delivery = {**pending, "order_change": {**pending["order_change"], "requested_delivery": {"display": "unchanged"}}}
        self.assertFalse(self.app._checkout_authentication_wait(delivery, None)["recovery_preparation_available"])
        self.browser.checkout_payment_failure.assert_not_called()

    def challenged_recovery(self):
        from unittest import mock
        context = {"tab_id": "recovery-tab", "payment_id": "234567"}
        self.browser.checkout_payment_authentication = mock.Mock(return_value={"active": True, "challenge": True})
        self.browser.checkout_payment_failure = mock.Mock(return_value=None)
        def submit(cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            return {"authentication_context": context}
        self.browser.submit_payment_recovery = submit
        prepared = self.prepare()
        self.assertTrue(self.call("confirm", confirmation_id=prepared["confirmation_id"])["authentication_required"])
        return prepared["confirmation_id"], context

    def test_failed_recovery_child_is_archived_before_fresh_review_and_old_ids_stay_failed(self):
        from unittest import mock
        cid, context = self.challenged_recovery()
        pending = self.app.store.read()["pending_checkout"]
        self.assertFalse(self.prepare()["recovery_preparation_available"])
        self.browser.checkout_payment_failure.assert_not_called()
        self.browser.checkout_payment_authentication.return_value = None
        failure = deepcopy(self.original["payment_failure"])
        self.browser.checkout_payment_failure.return_value = failure
        result = self.call("reconcile", confirmation_id=cid)
        self.assertTrue(result["payment_failed"])
        self.assertTrue(result["recovery_preparation_available"])
        self.browser.checkout_payment_failure.assert_called_once_with(context, deadline=mock.ANY, expected_order_id="order-1")
        failed = deepcopy(pending["recovery"])
        failed["payment_failure"] = failure
        self.assertEqual(self.app.store.read()["pending_checkout"], {**pending, "recovery": failed})
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        fresh = self.prepare()
        self.assertNotEqual(cid, fresh["confirmation_id"])
        state = self.app.store.read()
        archived = deepcopy(state["protected_results"][cid])
        self.assertEqual(archived["failed_attempt"], failed)
        self.assertEqual({k: v for k, v in state["pending_checkout"].items() if k != "recovery"}, self.original)
        self.assertNotIn("payment_failure", state["pending_checkout"]["recovery"])
        self.assertEqual(self.browser.clicks, 1)
        self.browser.choose_checkout_bank_app = mock.Mock(side_effect=AssertionError("must not choose for an old confirmation"))
        for action in ("confirm", "reconcile", "authenticate"):
            result = self.call(action, confirmation_id=cid)
            self.assertFalse(result["confirmed"])
            self.assertTrue(result["payment_failed"])
            self.assertFalse(result["retry_allowed"])
            self.assertNotIn("failed_attempt", result)
        def lost_reply(cart, review, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            raise HouseholdError("lost reply after fresh recovery dispatch")
        self.browser.submit_payment_recovery = lost_reply
        with self.assertRaisesRegex(HouseholdError, "lost reply"):
            self.call("confirm", confirmation_id=fresh["confirmation_id"])
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: self.now
        self.assertFalse(self.prepare()["recovery_preparation_available"])
        self.assertFalse(self.call("confirm", confirmation_id=fresh["confirmation_id"])["confirmed"])
        self.assertFalse(self.call("confirm", confirmation_id="original")["confirmed"])
        self.assertEqual(self.browser.clicks, 2)
        self.accept()
        self.assertTrue(self.call("reconcile", confirmation_id=fresh["confirmation_id"])["confirmed"])
        self.assertTrue(self.call("reconcile", confirmation_id="original")["confirmed"])
        self.assertFalse(self.call("reconcile", confirmation_id=cid)["confirmed"])
        self.assertEqual(self.app.store.read()["protected_results"][cid], archived)
        self.assertEqual(self.browser.clicks, 2)

    def test_recovery_child_failure_rejects_wrong_pair_changed_base_and_concurrent_state(self):
        cid, _ = self.challenged_recovery()
        pending = self.app.store.read()["pending_checkout"]
        self.browser.checkout_payment_authentication.return_value = None
        failure = deepcopy(self.original["payment_failure"])
        for change in ({"order_id": "other"}, {"order_change_id": "other"}, {"payment_failed": False}):
            self.browser.checkout_payment_failure.return_value = {**failure, **change}
            with self.assertRaisesRegex(HouseholdError, "another merchant change"):
                self.call("reconcile", confirmation_id=cid)
            self.assertEqual(self.app.store.read()["pending_checkout"], pending)
        self.browser.checkout_payment_failure.return_value = failure
        for change in ({"grossAmount": 125.00}, {"currency": "NOK"},
                       {"products": [{"product_id": "4904", "quantity": 2}]},
                       {"deliverySlotDisplay": "Sön 13. sep 16:00 - 18:00"}):
            self.merchant.order = {**deepcopy(self.before), **change}
            with self.assertRaisesRegex(HouseholdError, "paid order changed"):
                self.call("reconcile", confirmation_id=cid)
            self.assertEqual(self.app.store.read()["pending_checkout"], pending)
        self.merchant.order = deepcopy(self.before)
        def concurrent(*args, **kwargs):
            with self.app.store.locked() as state:
                state["pending_checkout"]["recovery"]["authentication_context"]["payment_id"] = "345678"
            return failure
        self.browser.checkout_payment_failure.side_effect = concurrent
        with self.assertRaisesRegex(HouseholdError, "changed while resolving"):
            self.call("reconcile", confirmation_id=cid)
        self.assertNotIn("payment_failure", self.app.store.read()["pending_checkout"]["recovery"])
        self.assertEqual(self.app.store.read()["protected_results"], {})
        self.assertEqual(self.browser.clicks, 1)

    def test_replacement_recovery_requires_new_notice_and_failed_review_keeps_old_child(self):
        cid, _ = self.challenged_recovery()
        self.browser.checkout_payment_authentication.return_value = None
        self.browser.checkout_payment_failure.return_value = deepcopy(self.original["payment_failure"])
        self.call("reconcile", confirmation_id=cid)
        failed = self.app.store.read()["pending_checkout"]
        self.review_change = lambda review: review["amounts_minor"].update(bags=100)
        with self.assertRaisesRegex(HouseholdError, "fees differ"):
            self.prepare()
        self.assertEqual(self.app.store.read()["pending_checkout"], failed)
        self.assertEqual(self.app.store.read()["protected_results"], {})
        self.review_change = None
        self.app.confirmation_policy = "standing"
        with self.app.store.locked() as state:
            state["profile"]["diet"]["allergies_or_sensitivities"] = ["mustard"]
        findings = self.app._checkout_dietary(failed["summary"])["findings"]
        with self.app.store.locked() as state:
            state["profile"]["diet"]["uncertainty_permissions"] = [
                {**{k: f[k] for k in ("kind", "term", "product_ref", "condition")}, "accepted": True, "notify": True}
                for f in findings]
        prior = self.app._checkout_notice(cid, "before_dispatch", {"findings": findings})
        self.call("notice_result", notice_token=prior["notice_token"], send_outcome="sent", sender_receipt="earlier synthetic notice")
        fresh = self.prepare()
        held = self.call("confirm", confirmation_id=fresh["confirmation_id"])
        self.assertTrue(held["notification_required"])
        self.assertNotEqual(prior["notice_token"], held["notice"]["notice_token"])
        self.assertEqual(held["notice"]["confirmation_id"], fresh["confirmation_id"])
        self.assertEqual(held["notice"]["payload"]["summary"]["total"], 18.50)
        self.assertEqual(held["notice"]["payload"]["summary"]["merchant_summary_total"], 18.51)
        self.assertEqual(self.browser.clicks, 1)

    def test_same_addition_review_preserves_goods_and_separate_overview_total(self):
        prepared = self.prepare()
        self.assertEqual(prepared["summary"]["total"], 18.50)
        self.assertEqual(prepared["summary"]["merchant_summary_total"], 18.51)
        self.assertEqual(prepared["summary"]["items"], self.original["summary"]["items"])
        self.assertEqual(self.browser.clicks, 0)
        self.assertFalse(self.call("confirm", confirmation_id="original")["confirmed"])
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["changed_existing_order"])
        self.assertEqual(result["original_confirmation_id"], "original")
        self.assertEqual(self.browser.clicks, 1)
        for cid in ("original", prepared["confirmation_id"]):
            self.assertTrue(self.call("confirm", confirmation_id=cid)["idempotent"])
            self.assertTrue(self.call("reconcile", confirmation_id=cid)["confirmed"])
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        self.assertIsNone(self.app.store.read()["order_change"])
        self.assertNotIn("get_cart", self.merchant.calls)

    def test_lost_response_restart_and_repeated_failure_never_pay_twice(self):
        prepared = self.prepare()
        self.browser.lost_response = True
        with self.assertRaises(HouseholdError):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.now += timedelta(days=1)
        self.app._now = lambda: self.now
        for cid in ("original", prepared["confirmation_id"]):
            result = self.call("confirm", confirmation_id=cid)
            self.assertTrue(result["recovery_payment_unconfirmed"])
            self.assertFalse(result.get("recovery_preparation_available"))
        self.assertFalse(self.prepare()["confirmed"])
        self.assertEqual(self.browser.clicks, 1)
        self.accept()
        self.assertTrue(self.call("reconcile", confirmation_id=prepared["confirmation_id"])["confirmed"])
        self.assertTrue(self.call("confirm", confirmation_id="original")["confirmed"])
        self.assertEqual(self.browser.clicks, 1)

    def test_missing_original_capture_or_changed_base_cannot_prepare(self):
        with self.app.store.locked() as state:
            state["pending_checkout"].pop("payment_failure")
        with self.assertRaisesRegex(HouseholdError, "must be bound"):
            self.prepare()
        with self.app.store.locked() as state:
            state["pending_checkout"] = deepcopy(self.original)
        for change in ({"grossAmount": 125.00}, {"products": [{"product_id": "4904", "quantity": 2}]},
                       {"deliverySlotDisplay": "Sön 13. sep 16:00 - 18:00"}, {"currency": "NOK"}):
            self.merchant.order = {**deepcopy(self.before), **change}
            with self.assertRaisesRegex(HouseholdError, "paid order changed"):
                self.prepare()
        self.assertEqual(self.browser.clicks, 0)
        self.assertEqual(self.app.store.read()["pending_checkout"], self.original)

    def test_paid_owner_race_is_reconciled_without_recovery_dispatch(self):
        prepared = self.prepare()
        self.accept()
        with self.assertRaisesRegex(HouseholdError, "no longer unpaid"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        result = self.call("reconcile", confirmation_id="original")
        self.assertTrue(result["confirmed"])
        self.assertNotIn("original_confirmation_id", result)
        self.assertTrue(self.call("reconcile", confirmation_id=prepared["confirmation_id"])["confirmed"])
        self.assertEqual(self.browser.clicks, 0)

    def test_recovery_notice_discloses_payable_and_overview_and_records_result_once(self):
        self.app.confirmation_policy = "standing"
        with self.app.store.locked() as state:
            state["profile"]["diet"]["allergies_or_sensitivities"] = ["mustard"]
        prepared = self.prepare()
        with self.app.store.locked() as state:
            state["profile"]["diet"]["uncertainty_permissions"] = [
                {**{key: f[key] for key in ("kind", "term", "product_ref", "condition")}, "accepted": True, "notify": True}
                for f in prepared["summary"]["dietary_assessment"]["findings"]]
        prepared = self.prepare()
        held = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(held["notification_required"])
        message = held["notice"]["payload"]["message"]
        self.assertIn("Payment due now: 18.50 SEK", message)
        self.assertIn("overview separately shows 18.51 SEK", message)
        self.call("notice_result", notice_token=held["notice"]["notice_token"], send_outcome="sent", sender_receipt="synthetic sender receipt")
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["notice"]["dispatch"])
        replay = self.call("confirm", confirmation_id="original")
        self.assertEqual(result["notice"]["notice_token"], replay["notice"]["notice_token"])
        self.assertFalse(replay["notice"]["dispatch"])
        self.assertEqual(self.browser.clicks, 1)

    def test_changed_payment_or_added_fee_never_prepares(self):
        for change in (lambda r: r.update(payment_display="•••• 4321"),
                       lambda r: r["amounts_minor"].update(bags=100)):
            self.review_change = change
            with self.assertRaises(HouseholdError):
                self.prepare()
        self.assertEqual(self.browser.clicks, 0)


class OdaAdditionPaymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.merchant = Merchant()
        self.merchant.status = "paid_and_modifiable"
        self.original = deepcopy(self.merchant.order)
        self.cart = {"items": deepcopy(CART["items"]), "count": 1, "totalGrossAmount": 16.70}
        original_call = self.merchant.call
        self.merchant.call = lambda name, args, **kwargs: deepcopy(self.cart) if name == "get_cart" else original_call(name, args, **kwargs)
        self.browser = MerchantBrowser(self.merchant)
        self.settings = {"provider": "oda", "household": "Synthetic", "checkout_payment": {"method": "vipps"}}
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.app._now = lambda: datetime(2026, 9, 9, 20, tzinfo=timezone.utc)
        self.binding = {"account_reference_digest": "a" * 64, "receipt_address": "Example street 1"}
        self.choices = []
        self.context_change = None
        self.lost_response = False
        with self.app.store.locked() as state:
            state["order_change"] = {"provider": "oda", "order_id": "order-1", "status": "editing",
                "binding": deepcopy(self.binding), "expected_cart_quantities": {"67626": 1},
                "before": {"order": deepcopy(self.original), "tracking": {"orderNumber": "order-1", "status": "paid_and_modifiable"}}}
            state["order_snapshots"] = {"order-1": {"original": "menu receipt"}}
        self.snapshots = self.app.store.read()["order_snapshots"]

        def review(cart, order_id, order, *, payment, select_payment, expected_binding, **kwargs):
            self.assertEqual(order_id, "order-1")
            self.assertEqual(order, self.original)
            self.assertEqual(expected_binding, self.binding)
            self.choices.append((deepcopy(payment), select_payment))
            amounts = {key: None for key in AMOUNTS}
            amounts.update(product_subtotal=16.70, provider_total=16.70)
            return {"binding": deepcopy(self.binding), "payment_choice": deepcopy(payment),
                "payment_display": "Vipps" if payment["method"] == "vipps" else "•••• 1234",
                "amounts": amounts, "order_amounts": {"original_minor": 24640, "original_count": 1,
                    "added_minor": 1670, "added_count": 1, "payable_minor": 1670,
                    "combined_minor": 26310, "combined_count": 2}}

        def submit(cart, order_id, order, prepared, before_click, **kwargs):
            before_click()
            self.browser.clicks += 1
            if prepared["payment_choice"]["method"] == "saved_card":
                self.accept_addition()
                return {}
            context = {"tab_id": "owned", "expected_total": 1670, "gateway_url_digest": "b" * 64, "order_id": order_id}
            if self.context_change:
                context.update(self.context_change)
            kwargs["before_vipps_request"](context)
            self.browser.vipps_request_state = "sent"
            if self.lost_response:
                raise HouseholdError("lost after Vipps dispatch")
            return {"vipps_request_sent": True}
        self.browser.review_order_change = review
        self.browser.submit_order_change = submit

    def call(self, action, **kwargs):
        return self.app.handle({"operation": "checkout", "action": action, **kwargs})

    def accept_addition(self):
        self.merchant.order["grossAmount"] = 263.10
        self.merchant.order["products"][0]["quantity"] = 2

    def test_vipps_addition_retains_original_until_exact_delta_is_accepted(self):
        prepared = self.call("prepare")
        self.assertEqual(prepared["summary"]["payment_method"], "vipps")
        self.assertEqual(prepared["summary"]["total"], 16.70)
        result = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["payment_request_sent"])
        pending = self.app.store.read()["pending_checkout"]
        self.assertEqual(pending["vipps_request_context"]["order_id"], "order-1")
        self.assertEqual(pending["vipps_request_context"]["expected_total"], 1670)
        self.assertNotIn("authentication_unresolved", pending)
        self.assertFalse(self.call("reconcile", confirmation_id=prepared["confirmation_id"])["confirmed"])
        self.assertEqual(self.merchant.order, self.original)
        self.assertTrue(self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})["awaiting_user_payment"])
        with self.assertRaisesRegex(HouseholdError, "reconcile the pending"):
            self.call("prepare", checkout_payment={"method": "saved_card"})
        self.accept_addition()
        result = self.call("reconcile", confirmation_id=prepared["confirmation_id"])
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["changed_existing_order"])
        self.assertEqual(self.call("confirm", confirmation_id=prepared["confirmation_id"])["order_id"], "order-1")
        self.assertEqual(self.browser.clicks, 1)
        self.assertIsNone(self.app.store.read()["order_change"])
        self.assertEqual(self.app.store.read()["order_snapshots"], self.snapshots)

    def test_addition_reports_native_charge_separately_from_reviewed_delta(self):
        self.context_change = {"provider_charge_minor": 1200, "payment_id": "123456",
                               "order_change_id": "7654321"}
        prepared = self.call("prepare")
        sent = self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(sent["summary"]["total"], 16.70)
        self.assertEqual(sent["summary"]["provider_charge_total"], 12.00)
        followup = self.call("reconcile", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(followup["summary"]["total"], 16.70)
        self.assertEqual(followup["summary"]["provider_charge_total"], 12.00)
        self.assertEqual(self.browser.clicks, 1)

    def test_saved_card_override_is_frozen_without_changing_global_vipps(self):
        prepared = self.call("prepare", checkout_payment={"method": "saved_card", "card_last4": "1234"})
        self.assertEqual(prepared["summary"]["payment_method"], "saved_card")
        self.assertEqual(self.app.store.read()["checkout_payment"]["method"], "vipps")
        repeated = self.call("prepare")
        self.assertEqual(repeated["summary"]["payment"], "•••• 1234")
        result = self.call("confirm", confirmation_id=repeated["confirmation_id"])
        self.assertTrue(result["confirmed"])
        self.assertEqual(self.browser.clicks, 1)
        self.assertEqual(self.app.store.read()["checkout_payment"]["method"], "vipps")
        self.assertEqual(self.app.store.read()["order_snapshots"], self.snapshots)

    def test_prepare_accepts_only_the_exact_active_order_id(self):
        result = self.call("prepare", order_id="order-1")
        self.assertEqual(result["summary"]["total"], 16.70)
        for target in ("other", ""):
            with self.subTest(target=target), self.assertRaises(HouseholdError):
                self.call("prepare", order_id=target)
        with self.app.store.locked() as state:
            state["order_change"] = None
            state["pending_checkout"] = None
        with self.assertRaisesRegex(HouseholdError, "active Oda order change"):
            self.call("prepare", order_id="order-1")
        self.assertEqual(self.browser.clicks, 0)

    def test_override_global_preference_change_invalidates_confirmation(self):
        prepared = self.call("prepare", checkout_payment={"method": "saved_card"})
        with self.app.store.locked() as state:
            state["checkout_payment"] = {"method": "saved_card", "card_last4": "1234"}
        with self.assertRaisesRegex(HouseholdError, "payment preference changed"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(self.browser.clicks, 0)

    def test_lost_vipps_response_and_expiry_never_repeat_addition(self):
        prepared = self.call("prepare")
        self.lost_response = True
        with self.assertRaisesRegex(HouseholdError, "lost after Vipps"):
            self.call("confirm", confirmation_id=prepared["confirmation_id"])
        self.app = Application(StateStore(self.temp.name, self.settings), self.merchant, self.browser)
        self.assertTrue(self.call("reconcile", confirmation_id=prepared["confirmation_id"])["awaiting_user_payment"])
        self.browser.vipps_request_state = "expired"
        result = self.call("reconcile", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(result["payment_request_state"], "expired")
        self.assertFalse(result["recovery_preparation_available"])
        with self.assertRaisesRegex(HouseholdError, "original merchant change"):
            self.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        self.assertEqual(self.browser.clicks, 1)
        self.assertEqual(self.merchant.order, self.original)

    def test_vipps_callback_rejects_other_order_or_full_order_amount(self):
        for change in ({"order_id": None}, {"order_id": "other"}, {"expected_total": 26310}):
            with self.subTest(change=change):
                with self.app.store.locked() as state:
                    state["pending_checkout"] = None
                self.context_change = change
                prepared = self.call("prepare")
                with self.assertRaisesRegex(HouseholdError, "reviewed order and payable"):
                    self.call("confirm", confirmation_id=prepared["confirmation_id"])
                self.assertNotIn("vipps_request_context", self.app.store.read()["pending_checkout"])

    def test_vipps_zero_delta_cannot_prepare(self):
        self.cart["totalGrossAmount"] = 0
        with self.assertRaisesRegex(HouseholdError, "positive reviewed amount"):
            self.call("prepare")
        self.assertEqual(self.browser.clicks, 0)


class OdaAdditionBrowserTests(unittest.TestCase):
    def test_actual_addition_review_selection_and_final_click_bind_method_order_and_delta(self):
        import json
        import shutil
        import subprocess
        from contextlib import nullcontext
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import OdaBrowser
        node = shutil.which("node")
        if not node:
            self.skipTest("Node executes the actual Oda addition controls")
        rows = [["Opprinnelig bestilling", "1 vare", "100,00 kr"],
                ["Nye varer lagt til", "1 vare", "45,50 kr"],
                ["Å betale", "45,50 kr"], ["Ny totalsum", "2 varer", "145,50 kr"]]
        url = "https://oda.com/no/checkout/confirm/?orderNumber=order-1"
        binding = {"account_reference_digest": "a" * 64, "receipt_address": "Eksempelveien 1"}
        order = {"orderNumber": "order-1", "grossAmount": 100, "currency": "NOK",
                 "products": [{"product_id": "1", "quantity": 1}],
                 "deliverySlotDisplay": "12. september 09:00–12:00"}
        cart = {"items": [{"product_id": "2", "name": "Pasta", "description": "500 g", "brand": "Sopps",
                           "quantity": 1, "totalGrossAmount": "45.50"}],
                "count": 1, "totalGrossAmount": 45.50}
        for method in ("vipps", "saved_card"):
            payment = {"method": method}
            for change in ({}, {"selected": 2 if method == "vipps" else 0}, {"navigation_reset": True},
                           {"url": url.replace("order-1", "other")},
                           {"rows": [*rows[:2], ["Å betale", "145,50 kr"], rows[3]]},
                           {"rows": [rows[0], ["Nye varer lagt til", "2 varer", "45,50 kr"], *rows[2:]]},
                           {"payDisabled": True},
                           *([{"options": ["Vipps", "Nytt kort", "•••• 5678"]}] if method == "saved_card" else [])):
                with self.subTest(method=method, change=change):
                    config = {"url": url, "rows": rows, "selected": 2 if method == "vipps" else 0}
                    clicks, captures, preserves = [], [], []
                    def evaluate(script):
                        completed = subprocess.run([node, "-e", PAYMENT_DOM], input=json.dumps({"script": script, "c": config}),
                            text=True, capture_output=True, check=True)
                        result = json.loads(completed.stdout)
                        clicks.extend(result["clicks"])
                        selected = [i for i, checked in enumerate(result["selected"]) if checked]
                        if len(selected) == 1:
                            config["selected"] = selected[0]
                        return result["result"]
                    browser = OdaBrowser.__new__(OdaBrowser)
                    browser._checkout_deadline = None
                    browser._checkout_operation = lambda *a, **kw: (preserves.append(kw.get("preserve_session", False)) or nullcontext())
                    browser._read_order_binding = lambda *a, **kw: deepcopy(binding)
                    def navigate_cart():
                        if config.get("navigation_reset"):
                            config["selected"] = 2 if method == "vipps" else 0
                    browser._continue_checkout_cart = navigate_cart
                    browser._expand_checkout_items = lambda *a, **kw: None
                    browser._expand_checkout_amount_summary = lambda: None
                    browser._settle = lambda *a: None
                    browser._require_checkout_time = lambda *a: None
                    browser._checkout_dispatch_tab = lambda: "owned"
                    browser._oda_card_requests = lambda tab: []
                    browser._eval = evaluate
                    browser._capture_checkout_payment = lambda tab, **kw: captures.append((tab, kw)) or {}
                    review = browser.review_order_change(cart, "order-1", order, payment=payment,
                        select_payment=True, expected_binding=binding)
                    self.assertEqual(clicks, [0 if method == "vipps" else 2])
                    self.assertEqual(review["order_amounts"]["payable_minor"], 4550)
                    config.update(change)
                    clicks.clear()
                    if change and not ("selected" in change or "navigation_reset" in change):
                        with self.assertRaises(CheckoutPreconditionError):
                            browser.submit_order_change(cart, "order-1", order, review, lambda: None)
                        self.assertEqual(clicks, [])
                        self.assertEqual(captures, [])
                    else:
                        browser.submit_order_change(cart, "order-1", order, review, lambda: None)
                        self.assertEqual(clicks, ([0 if method == "vipps" else 2] if change else []) + ["PAY"])
                        self.assertEqual(captures[0][1]["order_id"], "order-1")
                        self.assertEqual(captures[0][1]["authentication_expected"], method == "saved_card")
                        self.assertEqual(captures[0][1]["vipps_expected_total"], 4550 if method == "vipps" else None)
                        self.assertEqual(captures[0][1]["vipps_source_url"], url if method == "vipps" else None)
                        self.assertEqual(preserves[1], method == "vipps")


class RetryAmountTests(unittest.TestCase):
    def test_oda_addition_retry_freezes_overview_and_native_charge_separately(self):
        import json
        import shutil
        import subprocess
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import _oda_checkout_amount_script
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for the native retry amount parser')
        url = 'https://oda.com/no/checkout/retry/?orderNumber=order-1&orderChangeId=7654321'
        config = {'url': url, 'button': 'Betal med 16,40 kr',
                  'rows': [['1 vare', '12,90 kr'], ['Leveringsemballasje', '7,50 kr'],
                           ['Total inkl. MVA', '20,41 kr']]}
        def evaluate(script, changes=None):
            result = subprocess.run([node, '-e', PAYMENT_DOM],
                input=json.dumps({'script': script, 'c': {**config, **(changes or {})}}),
                text=True, capture_output=True, check=True, timeout=10)
            return json.loads(result.stdout)
        read = _oda_checkout_amount_script(1640, expected_product_count=1,
                                            retry=True, addition_retry=True, addition_goods_minor=1290,
                                            native_charge_retry=True)
        observed = evaluate(read)['result']
        self.assertTrue(observed['amounts_valid'])
        self.assertEqual(observed['amounts']['provider_total'], 2041)
        self.assertEqual(observed['amounts']['bags'], 750)
        click = _oda_checkout_amount_script(1640, expected_product_count=1, retry=True,
            addition_retry=True, addition_goods_minor=1290, native_charge_retry=True, vipps=True,
            expected_amounts=observed['amounts'], expected_url=url,
            expected_itemized_discounts=observed['itemized_discount_rows'])
        self.assertEqual(evaluate(click)['clicks'], ['PAY'])
        for changes in ({'button': 'Betal med 20,40 kr'},
                        {'rows': [['1 vare', '12,90 kr'], ['Leveringsemballasje', '7,51 kr'],
                                  ['Total inkl. MVA', '20,41 kr']]},
                        {'rows': [['1 vare', '13,00 kr'], ['Leveringsemballasje', '7,50 kr'],
                                  ['Total inkl. MVA', '20,41 kr']]}):
            with self.subTest(changes=changes):
                self.assertEqual(evaluate(click, changes)['clicks'], [])

    def test_late_item_expansion_waits_for_controls_and_items_without_toggling_twice(self):
        import json
        import shutil
        import subprocess
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import OdaBrowser
        node = shutil.which("node")
        if not node:
            self.skipTest("Node executes the actual item expansion controls")
        harness = PAYMENT_DOM.replace("itemExpand.hideOnClick=true;", "itemExpand.hideOnClick=false;itemExpand.disabled=!!c.itemButtonDisabled;")
        harness = harness.replace("...expand,...(c.summaryOnly", "...expand,...(c.duplicateItems?[itemExpand]:[]),...(c.summaryOnly")
        for provider in ("oda", "mathem"):
            for scenario in ("late", "duplicate", "disabled", "wrong_count", "transient_summary", "visible_items"):
                with self.subTest(provider=provider, scenario=scenario):
                    cases = [
                        {"summaryOnly": True},
                        {"summaryOnly": True, "expandButtons": "item", "itemButtonDisabled": True},
                        {"summaryOnly": True, "expandButtons": "item"},
                        {"summaryOnly": True, "expandButtons": "item"},
                        {"summaryOnly": False, "expandButtons": "item", "itemButtonHidden": True},
                    ]
                    if scenario == "duplicate":
                        cases = [{"summaryOnly": True, "expandButtons": "item", "duplicateItems": True}]
                    if scenario == "disabled":
                        cases = [cases[1]]
                    if scenario == "transient_summary":
                        cases = [cases[2], {"summaryOnly": True}, cases[4]]
                    if scenario == "visible_items":
                        cases = [{"expandButtons": "item"}, cases[4]]
                    browser = OdaBrowser.__new__(OdaBrowser)
                    browser.checkout_provider = provider
                    calls = []
                    def evaluate(script):
                        config = {"provider": provider, **cases[min(len(calls), len(cases) - 1)]}
                        result = subprocess.run([node, "-e", harness], input=json.dumps({"script": script, "c": config}),
                            text=True, capture_output=True, check=True, timeout=10)
                        value = json.loads(result.stdout)
                        calls.append(value)
                        return value["result"]
                    browser._eval = evaluate
                    browser._settle = lambda seconds: None
                    if scenario in {"late", "transient_summary", "visible_items"}:
                        self.assertEqual(browser._expand_checkout_items(1,
                            allow_summary_only=scenario == "transient_summary",
                            expected_product_count=1 if scenario == "transient_summary" else None), "items")
                        self.assertEqual(len(calls), len(cases))
                    else:
                        with self.assertRaises(HouseholdError):
                            browser._expand_checkout_items(2 if scenario == "wrong_count" else 1)
                    self.assertEqual([click for call in calls for click in call["clicks"]],
                                     ["ITEM"] if scenario in {"late", "wrong_count", "transient_summary"} else [])
                    self.assertLessEqual(len(calls), 20)

    def test_oda_retry_accepts_exact_summary_count_without_product_controls(self):
        import json
        import shutil
        import subprocess
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import _oda_checkout_surface_script
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the actual browser script")
        expected = {
            "delivery_address": "Eksempelveien 1",
            "delivery_text": "12. september 09:00–12:00",
            "lines": [{"name": "Pasta", "description": "500 g", "brand": "Sopps", "quantity": 1}],
            "product_count": 1,
            "total_minor": 4550,
        }
        payment = {"method": "vipps"}

        def evaluate(count):
            script = _oda_checkout_surface_script(
                expected, payment, summary_product_count=count,
            )
            completed = subprocess.run(
                [node, "-e", PAYMENT_DOM],
                input=json.dumps({"script": script, "c": {
                    "summaryOnly": True,
                    "url": "https://oda.com/no/checkout/retry/?orderNumber=order-1",
                }}),
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            )
            return json.loads(completed.stdout)["result"]

        observed = evaluate(1)
        self.assertEqual(observed["items"], [])
        self.assertTrue(observed["summary_count_matches"])
        self.assertFalse(evaluate(2)["summary_count_matches"])

    def test_item_expansion_ignores_independent_amount_summary_control(self):
        import json
        import shutil
        import subprocess
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import OdaBrowser
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the actual browser script")
        for provider in ("oda", "mathem"):
            with self.subTest(provider=provider):
                browser = OdaBrowser.__new__(OdaBrowser)
                browser.checkout_provider = provider
                calls = []
                cases = [
                    {"provider": provider, "summaryOnly": True, "expandButtons": "both"},
                    {"provider": provider, "itemButtonHidden": True, "expandButtons": "both"},
                ]
                def evaluate(script):
                    completed = subprocess.run(
                        [node, "-e", PAYMENT_DOM],
                        input=json.dumps({"script": script, "c": cases[len(calls)]}),
                        text=True, capture_output=True, check=True, timeout=10,
                    )
                    result = json.loads(completed.stdout)
                    calls.append(result)
                    return result["result"]
                browser._eval = evaluate
                browser._settle = lambda seconds: None
                self.assertEqual(browser._expand_checkout_items(
                    1,
                    allow_summary_only=provider == "oda",
                    expected_product_count=1 if provider == "oda" else None,
                ), "items")
                self.assertEqual(calls[0]["clicks"], ["ITEM"])
                self.assertEqual(calls[1]["clicks"], [])

    def test_oda_summary_expansion_is_an_explicit_fallback(self):
        import json
        import shutil
        import subprocess
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import OdaBrowser
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the actual browser script")
        browser = OdaBrowser.__new__(OdaBrowser)
        browser.checkout_provider = "oda"
        calls = []
        cases = [
            {"summaryOnly": True, "expandButtons": "summary"},
            {"summaryOnly": True, "expandButtons": "summary", "summaryButtonHidden": True},
        ]
        def evaluate(script):
            completed = subprocess.run(
                [node, "-e", PAYMENT_DOM],
                input=json.dumps({"script": script, "c": cases[len(calls)]}),
                text=True, capture_output=True, check=True, timeout=10,
            )
            result = json.loads(completed.stdout)
            calls.append(result)
            return result["result"]
        browser._eval = evaluate
        browser._settle = lambda seconds: None
        self.assertEqual(browser._expand_checkout_items(
            1, allow_summary_only=True, expected_product_count=1,
        ), "summary")
        self.assertEqual(calls[0]["clicks"], ["SUMMARY"])
        self.assertEqual(calls[1]["clicks"], [])

    def test_summary_only_recovery_is_rejected_for_other_providers(self):
        from contextlib import nullcontext
        from oda_browser import OdaBrowser
        browser = OdaBrowser.__new__(OdaBrowser)
        browser.checkout_provider = "mathem"
        browser._checkout_deadline = None
        browser._checkout_operation = lambda *a, **k: nullcontext()
        with self.assertRaisesRegex(CheckoutPreconditionError, "only for Oda"):
            browser.submit_payment_recovery({}, {
                "summary_only": True,
                "payment_choice": {"method": "saved_card"},
            }, lambda: None)

    def test_vipps_recovery_reserves_the_form_and_final_click_window(self):
        from unittest import mock
        from oda_browser import OdaBrowser
        browser = OdaBrowser.__new__(OdaBrowser)
        browser.vipps_phone_number = "90000000"
        browser.checkout_provider = "oda"
        browser._checkout_deadline = None
        browser._checkout_dispatch_tab = mock.Mock(return_value="tab-1")
        browser._cart_expectation = mock.Mock(return_value={
            "delivery_address": "Eksempelveien 1", "delivery_text": "12. september 09:00–12:00",
            "lines": [], "product_count": 1, "total_minor": 4550,
        })
        review = {
            "order_id": "order-1", "binding": {}, "payment_choice": {"method": "vipps"},
            "surface": {"url": "https://oda.com/no/checkout/retry/?orderNumber=order-1"},
            "amounts_minor": {}, "summary_only": True,
        }
        browser.review_payment_recovery = mock.Mock(return_value=deepcopy(review))
        browser._eval = mock.Mock()
        browser._capture_checkout_payment = mock.Mock()
        before_click = mock.Mock()

        with mock.patch("oda_browser.time.monotonic", return_value=10.0):
            with self.assertRaisesRegex(CheckoutPreconditionError, "deadline reached"):
                browser.submit_payment_recovery(
                    {}, review, before_click, deadline=35.0,
                )

        before_click.assert_not_called()
        browser._eval.assert_not_called()
        browser._capture_checkout_payment.assert_not_called()

    def test_recovery_browser_rejects_same_count_and_total_with_changed_product(self):
        import json
        import shutil
        import subprocess
        from contextlib import nullcontext
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import OdaBrowser
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the actual browser script")
        harness = PAYMENT_DOM.replace("new E('p','Pasta')", "new E('p',c.product||'Pasta')")
        expected = {
            "delivery_address": "Eksempelveien 1",
            "delivery_text": "12. september 09:00–12:00",
            "lines": [{"name": "Pasta", "description": "500 g", "brand": "Sopps", "quantity": 1}],
            "product_count": 1,
            "total_minor": 4550,
        }
        binding = {"account_reference_digest": "a" * 64, "receipt_address": "Eksempelveien 1"}
        url = "https://oda.com/no/checkout/retry/?orderNumber=order-1"

        def review(product):
            browser = OdaBrowser.__new__(OdaBrowser)
            browser.checkout_provider = "oda"
            browser._checkout_deadline = None
            browser._checkout_operation = lambda *a, **k: nullcontext()
            browser._order_url = lambda order_id: f"https://oda.com/no/account/orders/{order_id}"
            browser._cart_expectation = lambda cart: expected
            browser._invoke = lambda *a, **k: {"tabs": [{"label": "meal-concierge-payment-recovery", "tabId": "tab-1"}]} if a == ("tab", "list") else {}
            browser._verify_checkout_account = lambda address: "a" * 64
            browser._open = lambda target: None
            browser._settle = lambda seconds: None
            browser._expand_checkout_amount_summary = lambda: None

            def evaluate(script):
                completed = subprocess.run(
                    [node, "-e", harness],
                    input=json.dumps({"script": script, "c": {"url": url, "product": product}}),
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=10,
                )
                return json.loads(completed.stdout)["result"]

            browser._eval = evaluate
            return browser.review_payment_recovery(
                {}, "order-1", payment={"method": "vipps"}, expected_binding=binding,
            )

        self.assertEqual(review("Pasta")["order_id"], "order-1")
        with self.assertRaisesRegex(HouseholdError, "differs from the original order"):
            review("Ris")

    def test_persisted_recovery_review_clicks_once_and_blocks_actual_drift(self):
        import json
        import shutil
        import subprocess
        from contextlib import nullcontext
        from unittest import mock
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import OdaBrowser, _oda_checkout_surface_script, _oda_checkout_amount_script
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the actual browser script")
        expected = {"delivery_address": "Eksempelveien 1", "total_minor": 4550, "product_count": 1}
        url = "https://oda.com/no/checkout/retry/?orderNumber=order-1"
        rows = [["1 vare", "26,50 kr"], ["Levering", "19,00 kr"], ["Total inkl. MVA", "45,50 kr"]]
        for method, selected, summary_only in [("vipps", 0, False), ("saved_card", 2, False), ("saved_card", 2, True)]:
            payment = {"method": method}
            def evaluate(script, **change):
                c = {"url": url, "rows": rows, "selected": selected, "summaryOnly": summary_only, **change}
                result = subprocess.run([node, "-e", PAYMENT_DOM], input=json.dumps({"script": script, "c": c}), text=True, capture_output=True, check=True)
                return json.loads(result.stdout)
            surface = evaluate(_oda_checkout_surface_script(expected, payment, summary_product_count=1 if summary_only else None))["result"]
            amounts = evaluate(_oda_checkout_amount_script(4550, expected_product_count=1, retry=True))["result"]["amounts"]
            # StateStore persists sorted object keys, including nested review fields.
            review = json.loads(json.dumps({"order_id": "order-1", "binding": {}, "payment_choice": payment,
                "surface": surface, "amounts_minor": amounts, "summary_only": summary_only}, sort_keys=True))
            for change in [{}, {"selected": 2 if selected == 0 else 0},
                           {"rows": [["2 varer", "26,50 kr"], *rows[1:]]} if summary_only else {"quantity": 2},
                           {"payDisabled": True}, {"url": url.replace("order-1", "order-2")},
                           {"rows": [["1 vare", "25,50 kr"], ["Levering", "20,00 kr"], ["Total inkl. MVA", "45,50 kr"]]}]:
                with self.subTest(method=method, change=change):
                    browser = OdaBrowser.__new__(OdaBrowser)
                    browser.vipps_phone_number = "90000000"
                    browser._checkout_dispatch_tab = lambda: "tab-1"
                    browser.checkout_provider = "oda"
                    browser._checkout_deadline = None
                    browser._checkout_operation = lambda *a, **k: nullcontext()
                    browser._cart_expectation = lambda cart: expected
                    browser.review_payment_recovery = lambda *a, **k: deepcopy(review)
                    browser._invoke = lambda *a, **k: {}
                    browser._settle = lambda seconds: None
                    browser._capture_checkout_payment = mock.Mock(return_value=None)
                    observed, callbacks = [], []
                    def final_eval(script):
                        self.assertEqual(callbacks, [True])
                        result = evaluate(script, **change)
                        observed.append(result)
                        return result["result"]
                    browser._eval = final_eval
                    def submit():
                        browser.submit_payment_recovery({}, review, lambda: callbacks.append(True))
                    if change:
                        with self.assertRaises(CheckoutPreconditionError) as caught:
                            submit()
                        message = str(caught.exception)
                        self.assertIn('"stage":"', message)
                        for private in ("Pasta", "Eksempelveien", "order-1"):
                            self.assertNotIn(private, message)
                    else:
                        submit()
                        browser._capture_checkout_payment.assert_called_once_with(
                            "tab-1",
                            order_id=("order-1" if method == "vipps" else None),
                            authentication_expected=method == "saved_card",
                            capture_failure=False,
                            vipps_expected_total=(4550 if method == "vipps" else None),
                            vipps_source_url=(url if method == "vipps" else None),
                            before_vipps_request=None,
                            on_vipps_gateway=None,
                        )
                    self.assertEqual(observed[0]["clicks"], [] if change else ["PAY"])
                    self.assertEqual(len(observed), 9 if change else 1)
                    if change:
                        self.assertTrue(all(result["result"]["clicked"] is False for result in observed))
                        diagnostic = json.dumps(
                            [result["result"].get("diagnostic") for result in observed],
                            ensure_ascii=False,
                        )
                        for private in ("Pasta", "Eksempelveien", "order-1"):
                            self.assertNotIn(private, diagnostic)

    def test_recovery_final_click_retries_only_explicit_false_results(self):
        from contextlib import nullcontext
        from unittest import mock
        from oda_browser import OdaBrowser

        review = {
            "order_id": "order-1",
            "binding": {},
            "payment_choice": {"method": "saved_card"},
            "surface": {"url": "https://oda.com/no/checkout/retry/?orderNumber=order-1"},
            "amounts_minor": {"provider_total": 4550},
        }
        expected = {
            "delivery_address": "Eksempelveien 1",
            "total_minor": 4550,
            "product_count": 1,
        }

        def browser_with(events, evaluate):
            browser = OdaBrowser.__new__(OdaBrowser)
            browser.checkout_provider = "oda"
            browser._checkout_deadline = None
            browser._checkout_operation = lambda *a, **k: nullcontext()
            browser._cart_expectation = lambda cart: expected
            browser.review_payment_recovery = lambda *a, **k: (
                events.append("review") or deepcopy(review)
            )
            browser._require_checkout_time = lambda seconds: events.append("time")
            browser._checkout_dispatch_tab = lambda: "tab-1"
            browser._oda_card_request_fence = lambda *args: None
            browser._settle = lambda seconds: events.append(("settle", seconds))
            browser._eval = evaluate
            browser._capture_checkout_payment = mock.Mock(return_value={"captured": True})
            return browser

        events = []
        results = iter([
            {"clicked": False, "diagnostic": {
                "stage": "surface", "difference_keys": ["submit_controls"],
            }},
            {"clicked": True},
        ])
        browser = browser_with(events, lambda script: events.append("eval") or next(results))
        result = browser.submit_payment_recovery(
            {}, review, lambda: events.append("callback"),
        )
        self.assertEqual(result, {"captured": True})
        self.assertEqual(events, [
            "review", "time", "callback", "time", "eval", "time",
            ("settle", 0.25), "time", "eval",
        ])
        browser._capture_checkout_payment.assert_called_once()

        events, scripts = [], []
        suffix_false = {"clicked": False, "diagnostic": {
            "stage": "amount",
            "url_matches": True,
            "control_matches": True,
            "amount_matches": True,
            "arithmetic_matches": True,
            "itemized_matches": False,
            "itemized_mismatch_count": 4,
            "itemized_mismatches": [
                {"index": index, "mismatch_kind": "suffix_identity",
                 "expected_prefix": prefix, "actual_prefix": prefix,
                 "expected_amount": amount, "actual_amount": amount}
                for index, (prefix, amount) in enumerate(
                    ((8, -810), (20, -2050), (26, -2680), (37, -3760))
                )
            ],
        }}
        results = iter([deepcopy(suffix_false) for _ in range(8)] + [{"clicked": True}])
        def suffix_then_exact(script):
            events.append("eval")
            scripts.append(script)
            return next(results)
        browser = browser_with(events, suffix_then_exact)
        self.assertEqual(browser.submit_payment_recovery(
            {}, review, lambda: events.append("callback"),
        ), {"captured": True})
        self.assertEqual(events.count("eval"), 9)
        self.assertEqual(events.count(("settle", 0.25)), 8)
        self.assertTrue(all(
            events[index - 1] == "time"
            for index, event in enumerate(events) if event == "eval"
        ))
        self.assertEqual(len(set(scripts)), 1)
        browser._capture_checkout_payment.assert_called_once()

        events = []
        browser = browser_with(
            events,
            lambda script: events.append("eval") or (_ for _ in ()).throw(
                HouseholdError("lost browser response"),
            ),
        )
        with self.assertRaisesRegex(HouseholdError, "click result is uncertain"):
            browser.submit_payment_recovery(
                {}, review, lambda: events.append("callback"),
            )
        self.assertEqual(events.count("eval"), 1)
        self.assertNotIn(("settle", 0.25), events)
        browser._capture_checkout_payment.assert_not_called()

        events = []
        browser = browser_with(
            events, lambda script: events.append("eval") or deepcopy(suffix_false),
        )
        time_checks = iter((None, None, HouseholdError("checkout deadline expired")))
        def expiring_time_check(seconds):
            events.append("time")
            failure = next(time_checks)
            if failure is not None:
                raise failure
        browser._require_checkout_time = expiring_time_check
        with self.assertRaises(RecoveryClickNotDispatchedError):
            browser.submit_payment_recovery(
                {}, review, lambda: events.append("callback"),
            )
        self.assertEqual(events.count("eval"), 1)
        self.assertNotIn(("settle", 0.25), events)
        browser._capture_checkout_payment.assert_not_called()

        events = []
        browser = browser_with(events, lambda script: events.append("eval"))
        with self.assertRaisesRegex(CheckoutPreconditionError, "claim failed"):
            browser.submit_payment_recovery(
                {}, review,
                lambda: (_ for _ in ()).throw(HouseholdError("claim failed")),
            )
        self.assertEqual(events, ["review", "time"])
        browser._capture_checkout_payment.assert_not_called()

        events = []
        false = deepcopy(suffix_false)
        browser = browser_with(events, lambda script: events.append("eval") or deepcopy(false))
        with self.assertRaises(RecoveryClickNotDispatchedError) as caught:
            browser.submit_payment_recovery(
                {}, review, lambda: events.append("callback"),
            )
        message = str(caught.exception)
        self.assertIn('"stage":"amount"', message)
        self.assertIn('"expected_prefix":8', message)
        self.assertNotIn("Private Product", message)
        self.assertNotIn("Eksempelveien", message)
        self.assertEqual(events.count("eval"), 9)
        self.assertEqual(events.count(("settle", 0.25)), 8)
        browser._capture_checkout_payment.assert_not_called()

        malformed_results = [
            {"clicked": 1},
            {"clicked": 1.0},
            {"clicked": False},
            {"clicked": False, "diagnostic": "Private Product"},
            {"clicked": False, "diagnostic": {"stage": "unknown"}},
            {"clicked": False, "diagnostic": {
                "stage": "surface", "difference_keys": "Eksempelveien 1",
            }},
            {"clicked": False, "diagnostic": {
                **false["diagnostic"], "raw": "Eksempelveien 1",
            }},
            {"clicked": False, "diagnostic": {
                **false["diagnostic"], "itemized_mismatch_count": 1,
                "itemized_mismatches": [{
                    key: value for key, value in false["diagnostic"]["itemized_mismatches"][0].items()
                    if key != "mismatch_kind"
                }],
            }},
            {"clicked": False, "diagnostic": {
                **false["diagnostic"], "itemized_mismatch_count": 1,
                "itemized_mismatches": [{
                    **false["diagnostic"]["itemized_mismatches"][0],
                    "mismatch_kind": "amount",
                }],
            }},
            {"clicked": False, "diagnostic": {
                **false["diagnostic"], "itemized_mismatch_count": 1,
                "itemized_mismatches": [{
                    **false["diagnostic"]["itemized_mismatches"][0],
                    "mismatch_kind": [],
                }],
            }},
            {"clicked": False, "diagnostic": {
                **false["diagnostic"], "itemized_mismatch_count": 1,
                "itemized_mismatches": [{
                    "index": 0,
                    "mismatch_kind": "row_presence",
                    "expected_prefix": None, "actual_prefix": None,
                    "expected_amount": None, "actual_amount": None,
                }],
            }},
            {"clicked": False, "diagnostic": {
                **false["diagnostic"], "itemized_mismatch_count": 1,
                "itemized_mismatches": [{
                    "index": 0,
                    "mismatch_kind": "prefix_and_amount",
                    "expected_prefix": 8, "actual_prefix": 20,
                    "expected_amount": 0, "actual_amount": 0,
                }],
            }},
        ]
        for malformed in malformed_results:
            with self.subTest(malformed=malformed):
                events = []
                browser = browser_with(
                    events, lambda script: events.append("eval") or deepcopy(malformed),
                )
                with self.assertRaisesRegex(
                    HouseholdError, "click result is uncertain",
                ) as caught:
                    browser.submit_payment_recovery(
                        {}, review, lambda: events.append("callback"),
                    )
                self.assertEqual(events.count("eval"), 1)
                self.assertNotIn(("settle", 0.25), events)
                browser._capture_checkout_payment.assert_not_called()
                self.assertNotIn("Private Product", str(caught.exception))
                self.assertNotIn("Eksempelveien", str(caught.exception))

        events = []
        browser = browser_with(
            events, lambda script: events.append("eval") or {"clicked": True},
        )
        browser._capture_checkout_payment.side_effect = CheckoutPreconditionError(
            "private post-click detail",
        )
        with self.assertRaisesRegex(
            HouseholdError, "dispatched but its result is uncertain",
        ) as caught:
            browser.submit_payment_recovery(
                {}, review, lambda: events.append("callback"),
            )
        self.assertEqual(events.count("eval"), 1)
        self.assertNotIn("private post-click detail", str(caught.exception))

    def test_observed_retry_without_delsum_and_atomic_amount_binding(self):
        import json
        import shutil
        import subprocess
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import _oda_checkout_amount_script
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the actual browser script")
        rows = [["1 vare", "26,50 kr"], ["Levering", "19,00 kr"], ["Total inkl. MVA", "45,50 kr"]]
        def execute(script, **config):
            result = subprocess.run([node, "-e", PAYMENT_DOM], input=json.dumps({"script": script, "c": {"rows": rows, **config}}), text=True, capture_output=True, check=True)
            return json.loads(result.stdout)
        normal = execute(_oda_checkout_amount_script(4550, expected_product_count=1))
        self.assertFalse(normal["result"]["amounts_valid"])
        self.assertIn("missing_required_row", normal["result"]["amount_check_failures"])
        script = _oda_checkout_amount_script(4550, expected_product_count=1, retry=True)
        review = execute(script)
        self.assertTrue(review["result"]["amounts_valid"])
        changed_rows = [["1 vare", "26,50 kr"], ["Levering", "20,00 kr"], ["Total inkl. MVA", "45,50 kr"]]
        invalid = execute(script, rows=changed_rows)["result"]
        self.assertFalse(invalid["amounts_valid"])
        self.assertEqual(invalid["amount_check_failures"], ["row_arithmetic"])
        url = "https://oda.com/no/checkout/retry/?orderNumber=order-1"
        click = _oda_checkout_amount_script(4550, expected_product_count=1, retry=True, vipps=True,
                    expected_amounts=review["result"]["amounts"], expected_url=url)
        self.assertEqual(execute(click, url=url)["clicks"], ["PAY"])
        self.assertEqual(execute(click, url=url.replace("order-1", "order-2"))["clicks"], [])
        self.assertEqual(execute(click, url=url, button="Betal med 46,50 kr")["clicks"], [])

    def test_oda_recovery_binds_itemized_product_discounts_once(self):
        import json
        import shutil
        import subprocess
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import _oda_checkout_amount_script
        node = shutil.which("node")
        if not node:
            self.skipTest("Node executes the actual amount review")

        rows = [
            ["55 varer", "2 457,30 kr"],
            ["8kr: Produkt A", "-8,10 kr"],
            ["20kr: Produkt B", "-20,50 kr"],
            ["26kr: Produkt C", "-26,80 kr"],
            ["37kr: Produkt D", "-37,60 kr"],
            ["Leveringsemballasje", "30,17 kr"],
            ["Total inkl. MVA", "2 394,47 kr"],
        ]

        def execute(script, selected_rows, harness=PAYMENT_DOM, **config):
            completed = subprocess.run(
                [node, "-e", harness],
                input=json.dumps({"script": script, "c": {"rows": selected_rows, **config}}),
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            )
            return json.loads(completed.stdout)

        read = _oda_checkout_amount_script(239447, expected_product_count=55, retry=True)
        observed = execute(read, rows)["result"]
        self.assertTrue(observed["amounts_valid"])
        self.assertEqual(observed["amounts"], {
            "product_subtotal": 245730,
            "delivery_price": None,
            "discounts": -9300,
            "deposits": None,
            "bags": 3017,
            "other_fees": None,
            "provider_total": 239447,
        })
        self.assertEqual(observed["itemized_discount_rows"], [
            {"label": "8kr: Produkt A", "amount": -810},
            {"label": "20kr: Produkt B", "amount": -2050},
            {"label": "26kr: Produkt C", "amount": -2680},
            {"label": "37kr: Produkt D", "amount": -3760},
        ])

        div_cell_harness = PAYMENT_DOM.replace(
            "parts.map(x=>new E('span',x))",
            "parts.map(x=>new E('div',x))",
        )
        div_cells = execute(
            _oda_checkout_amount_script(10000, expected_product_count=1, retry=True),
            [["1 vare", "108,10 kr"], ["8kr: Produkt A", "-8,10 kr"],
             ["Total inkl. MVA", "100,00 kr"]],
            harness=div_cell_harness,
        )["result"]
        self.assertTrue(div_cells["amounts_valid"])
        self.assertEqual(div_cells["amounts"]["discounts"], -810)

        decorated_label_harness = PAYMENT_DOM.replace(
            "rows.map(parts=>new E('div','',parts.map(x=>new E('span',x))))",
            "rows.map((parts,index)=>new E('div','',parts.map((x,cell)=>new E('div',x,index===1&&cell===0?[new E('span',''),new E('span','')]:[]))))",
        )
        decorated_label = execute(
            _oda_checkout_amount_script(10000, expected_product_count=1, retry=True),
            [["1 vare", "108,10 kr"], ["8kr: Produkt A", "-8,10 kr"],
             ["Total inkl. MVA", "100,00 kr"]],
            harness=decorated_label_harness,
        )["result"]
        self.assertTrue(decorated_label["amounts_valid"])
        self.assertEqual(decorated_label["amounts"]["discounts"], -810)

        changed = deepcopy(rows)
        changed[1][1] = "-8,11 kr"
        invalid = execute(read, changed)["result"]
        self.assertFalse(invalid["amounts_valid"])
        self.assertEqual(invalid["amount_check_failures"], ["row_arithmetic"])

        equal_aggregate = [*rows[:5], ["Du sparer", "-93,00 kr"], *rows[5:]]
        equal = execute(read, equal_aggregate)["result"]
        self.assertTrue(equal["amounts_valid"])
        self.assertEqual(equal["amounts"]["discounts"], -9300)

        mismatched_aggregate = deepcopy(equal_aggregate)
        mismatched_aggregate[5][1] = "-92,99 kr"
        mismatch = execute(read, mismatched_aggregate)["result"]
        self.assertFalse(mismatch["amounts_valid"])
        self.assertIn("row_arithmetic", mismatch["amount_check_failures"])

        arbitrary_label = execute(
            _oda_checkout_amount_script(10000, expected_product_count=1, retry=True),
            [["1 vare", "108,10 kr"], ["Tilfeldig rabatt", "-8,10 kr"],
             ["Total inkl. MVA", "100,00 kr"]],
        )["result"]
        self.assertTrue(arbitrary_label["amounts_valid"])
        self.assertEqual(arbitrary_label["itemized_discount_rows"],
                         [{"label": "Tilfeldig rabatt", "amount": -810}])

        for row in (
            ["Tilfeldig rabatt", "-8,10 kr"],
            ["8kr: Produkt A", "8,10 kr"],
            ["8.5kr: Produkt A", "-8,10 kr"],
            ["8kr: Produkt A", "-8 kr"],
            ["8kr: Produkt A", "-8,10kr"],
            ["8kr: Produkt A", "kr -8,10"],
            ["8kr: Produkt A", "ukjent"],
            ["8kr: Produkt A", ""],
        ):
            with self.subTest(row=row):
                unknown = execute(read, [
                    ["55 varer", "2 394,47 kr"],
                    row,
                    ["Total inkl. MVA", "2 394,47 kr"],
                ])["result"]
                self.assertFalse(unknown["amounts_valid"])
                self.assertIn("row_arithmetic" if row[1] == "-8,10 kr" else "unrecognized_amount_row",
                              unknown["amount_check_failures"])

        normal_checkout = execute(
            _oda_checkout_amount_script(900, expected_product_count=1),
            [["1 vare", "10,00 kr"], ["1kr: Produkt", "-1,00 kr"],
             ["Delsum", "9,00 kr"], ["Total inkl. MVA", "9,00 kr"]],
        )["result"]
        self.assertFalse(normal_checkout["amounts_valid"])
        self.assertIn("unrecognized_amount_row", normal_checkout["amount_check_failures"])

        valid_single = [
            ["1 vare", "108,10 kr"],
            ["8kr: Produkt A", "-8,10 kr"],
            ["Du sparer", "-8,10 kr"],
            ["Total inkl. MVA", "100,00 kr"],
        ]
        single_read = _oda_checkout_amount_script(10000, expected_product_count=1, retry=True)
        expected_single = execute(single_read, valid_single)["result"]
        self.assertTrue(expected_single["amounts_valid"])
        single_click = _oda_checkout_amount_script(
            10000,
            expected_product_count=1,
            retry=True,
            vipps=True,
            expected_amounts=expected_single["amounts"],
            expected_itemized_discounts=expected_single["itemized_discount_rows"],
            expected_url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
        )
        for malformed in ("-8,10kr", "kr -8,10", "ukjent", "8,10kr", ""):
            with self.subTest(malformed_itemized_amount=malformed):
                malformed_rows = deepcopy(valid_single)
                malformed_rows[1][1] = malformed
                rejected = execute(single_read, malformed_rows)["result"]
                self.assertFalse(rejected["amounts_valid"])
                self.assertIn("unrecognized_amount_row", rejected["amount_check_failures"])
                self.assertEqual(execute(
                    single_click,
                    malformed_rows,
                    url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
                    button="Betal med 100,00 kr",
                )["clicks"], [])

        persisted_itemized = json.loads(json.dumps(
            observed["itemized_discount_rows"], sort_keys=True,
        ))
        self.assertEqual(list(persisted_itemized[0]), ["amount", "label"])
        full_click = _oda_checkout_amount_script(
            239447,
            expected_product_count=55,
            retry=True,
            vipps=True,
            expected_amounts=observed["amounts"],
            expected_itemized_discounts=persisted_itemized,
            expected_url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
        )
        self.assertEqual(execute(
            full_click,
            rows,
            url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
            button="Betal med 2 394,47 kr",
        )["clicks"], ["PAY"])
        suffix_changed = deepcopy(rows)
        for index in range(1, 5):
            prefix = suffix_changed[index][0].split(":", 1)[0]
            suffix_changed[index][0] = prefix + ": Midlertidig etikett"
        suffix_click = execute(
            full_click,
            suffix_changed,
            url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
            button="Betal med 2 394,47 kr",
        )
        self.assertEqual(suffix_click["clicks"], [])
        suffix_diagnostic = suffix_click["result"]["diagnostic"]
        self.assertEqual(suffix_diagnostic["itemized_mismatch_count"], 4)
        self.assertEqual(
            [row["mismatch_kind"] for row in suffix_diagnostic["itemized_mismatches"]],
            ["suffix_identity"] * 4,
        )
        self.assertTrue(all(
            row["expected_prefix"] == row["actual_prefix"]
            and row["expected_amount"] == row["actual_amount"]
            for row in suffix_diagnostic["itemized_mismatches"]
        ))
        self.assertNotIn("Midlertidig", json.dumps(suffix_diagnostic, ensure_ascii=False))
        self.assertNotIn("Produkt", json.dumps(suffix_diagnostic, ensure_ascii=False))

        redistributed = deepcopy(rows)
        redistributed[1][1] = "-8,11 kr"
        redistributed[2][1] = "-20,49 kr"
        redistributed_read = execute(read, redistributed)["result"]
        self.assertTrue(redistributed_read["amounts_valid"])
        self.assertEqual(redistributed_read["amounts"]["discounts"], -9300)
        redistributed_click = execute(
            full_click,
            redistributed,
            url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
            button="Betal med 2 394,47 kr",
        )
        self.assertEqual(redistributed_click["clicks"], [])
        redistributed_diagnostic = redistributed_click["result"]["diagnostic"]
        self.assertEqual(redistributed_diagnostic["stage"], "amount")
        self.assertTrue(redistributed_diagnostic["url_matches"])
        self.assertTrue(redistributed_diagnostic["control_matches"])
        self.assertTrue(redistributed_diagnostic["amount_matches"])
        self.assertTrue(redistributed_diagnostic["arithmetic_matches"])
        self.assertFalse(redistributed_diagnostic["itemized_matches"])
        self.assertEqual(
            [row["index"] for row in redistributed_diagnostic["itemized_mismatches"]],
            [0, 1],
        )
        self.assertEqual(
            [row["mismatch_kind"] for row in redistributed_diagnostic["itemized_mismatches"]],
            ["amount", "amount"],
        )

        reassigned = deepcopy(rows)
        reassigned[1] = ["20kr: Produkt B", "-8,10 kr"]
        reassigned[2] = ["8kr: Produkt A", "-20,50 kr"]
        reassigned_read = execute(read, reassigned)["result"]
        self.assertTrue(reassigned_read["amounts_valid"])
        self.assertEqual(reassigned_read["amounts"]["discounts"], -9300)
        reassigned_click = execute(
            full_click,
            reassigned,
            url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
            button="Betal med 2 394,47 kr",
        )
        self.assertEqual(reassigned_click["clicks"], [])
        reassigned_diagnostic = reassigned_click["result"]["diagnostic"]
        self.assertEqual(reassigned_diagnostic["stage"], "amount")
        self.assertFalse(reassigned_diagnostic["itemized_matches"])
        self.assertEqual(
            reassigned_diagnostic["itemized_mismatches"],
            [{
                "index": 0,
                "mismatch_kind": "promo_prefix",
                "expected_prefix": 8,
                "actual_prefix": 20,
                "expected_amount": -810,
                "actual_amount": -810,
            }, {
                "index": 1,
                "mismatch_kind": "promo_prefix",
                "expected_prefix": 20,
                "actual_prefix": 8,
                "expected_amount": -2050,
                "actual_amount": -2050,
            }],
        )
        self.assertNotIn("Produkt", json.dumps(reassigned_diagnostic, ensure_ascii=False))

        too_many = [
            ["1 vare", "101,00 kr"],
            *[[f"1kr: Produkt {index}", "-1,00 kr"] for index in range(101)],
            ["Total inkl. MVA", "0,00 kr"],
        ]
        overflow = execute(_oda_checkout_amount_script(
            0, expected_product_count=1, retry=True,
        ), too_many)["result"]
        self.assertFalse(overflow["amounts_valid"])
        self.assertIn("unrecognized_amount_row", overflow["amount_check_failures"])

        nested_harness = PAYMENT_DOM.replace(
            "const summary=new E('section','',rows.map(parts=>new E('div','',parts.map(x=>new E('span',x)))));",
            "const summary=new E('section','',rows.map((parts,index)=>index===1&&c.nestedDiscount?new E('div','',[new E('span',parts[0]),new E('span',parts[1]),new E('div','',[new E('span','1kr: Inner'),new E('span','-1,00 kr')])]):new E('div','',parts.map(x=>new E('span',x)))));",
        )
        nested_rows = [
            ["1 vare", "101,00 kr"],
            ["8kr: Outer", "ukjent"],
            ["Total inkl. MVA", "100,00 kr"],
        ]
        nested = execute(
            _oda_checkout_amount_script(10000, expected_product_count=1, retry=True),
            nested_rows,
            harness=nested_harness,
            nestedDiscount=True,
        )["result"]
        self.assertFalse(nested["amounts_valid"])
        self.assertIn("unrecognized_amount_row", nested["amount_check_failures"])
        nested_expected = execute(
            _oda_checkout_amount_script(10000, expected_product_count=1, retry=True),
            [["1 vare", "101,00 kr"], ["1kr: Inner", "-1,00 kr"],
             ["Total inkl. MVA", "100,00 kr"]],
        )["result"]["amounts"]
        nested_click = _oda_checkout_amount_script(
            10000,
            expected_product_count=1,
            retry=True,
            vipps=True,
            expected_amounts=nested_expected,
            expected_url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
        )
        self.assertEqual(execute(
            nested_click,
            nested_rows,
            harness=nested_harness,
            nestedDiscount=True,
            url="https://oda.com/no/checkout/retry/?orderNumber=order-1",
            button="Betal med 100,00 kr",
        )["clicks"], [])

        url = "https://oda.com/no/checkout/retry/?orderNumber=order-1"
        click = _oda_checkout_amount_script(
            239447,
            expected_product_count=55,
            retry=True,
            vipps=True,
            expected_amounts=observed["amounts"],
            expected_url=url,
        )
        button = "Betal med 2 394,47 kr"
        self.assertEqual(execute(click, rows, url=url, button=button)["clicks"], ["PAY"])
        self.assertEqual(execute(click, changed, url=url, button=button)["clicks"], [])


class AuthenticationBrowserTests(unittest.TestCase):
    def test_late_addition_native_failure_requires_exact_original_pair_and_numeric_change(self):
        import json
        import shutil
        import subprocess
        from unittest import mock
        from oda_browser import MathemBrowser
        node = shutil.which("node")
        if not node:
            self.skipTest("Node executes the native payment-resolution script")
        browser = MathemBrowser.__new__(MathemBrowser)
        browser._checkout_deadline = None
        browser._invoke = mock.Mock(return_value={"tabs": [{"tabId": "owned", "active": True}]})
        context = {"tab_id": "owned", "payment_id": "123456"}
        url = "https://www.mathem.se/se/checkout/retry/?orderNumber=order-1&orderChangeId=7654321"
        browser._checkout_payment_observation = mock.Mock(return_value={"url": url, "failed": True})
        native = {"type": "checkout-payment-retry", "params": {"order_number": "order-1", "order_change_id": 7654321}}
        harness = r"""
const {script,c}=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
global.location={href:c.url};const calls=[];
global.fetch=async(url,options)=>{calls.push({url,...options});return {ok:c.ok,json:async()=>{if(c.changed)location.href+='&changed=1';return c.response}}};
Promise.resolve(eval(script)).then(result=>process.stdout.write(JSON.stringify({result:JSON.parse(result),calls})));
"""
        config = {"url": url, "ok": True, "response": native}
        calls = []
        def evaluate(script):
            run = subprocess.run([node, "-e", harness], input=json.dumps({"script": script, "c": config}),
                                 text=True, capture_output=True, check=True, timeout=10)
            result = json.loads(run.stdout)
            calls.extend(result["calls"])
            return result["result"]
        browser._eval = evaluate
        expected = {"payment_failed": True, "order_id": "order-1", "order_change_id": "7654321"}
        self.assertEqual(browser.checkout_payment_failure(context, expected_order_id="order-1"), expected)
        self.assertEqual(calls, [{"url": "/api/v1/payments/adyen/three-ds/123456/", "method": "GET",
                                  "credentials": "same-origin", "redirect": "error"}])
        for change in [{"ok": False}, {"changed": True},
                       {"response": {**native, "type": "payments-providers-adyen-three-ds"}},
                       *({"response": {**native, "params": params}} for params in [
                           {"order_number": "other", "order_change_id": 7654321},
                           {"order_number": ["order-1"], "order_change_id": 7654321},
                           {"order_number": "order-1"}, {**native["params"], "extra": True},
                           *({"order_number": "order-1", "order_change_id": value}
                             for value in [None, 7654322, "7654321", True, 7654321.5, 9007199254740992])])]:
            config = {"url": url, "ok": True, "response": native, **change}
            self.assertIsNone(browser.checkout_payment_failure(context, expected_order_id="order-1"))
        config = {"url": url, "ok": True, "response": native}
        browser._invoke.return_value = {"tabs": [{"tabId": "other", "active": True}]}
        self.assertIsNone(browser.checkout_payment_failure(context, expected_order_id="order-1"))
        browser._invoke.return_value = {"tabs": [{"tabId": "owned", "active": True}]}
        browser._eval = mock.Mock(side_effect=AssertionError("must not query an unrelated payment route"))
        for page in [{"url": url, "failed": False}, None,
                     *({"url": value, "failed": True} for value in [
                         url.replace("order-1", "other"), url + "&extra=1", url + "&orderChangeId=7654321",
                         url + "#other", url.replace("www.mathem.se", "example.com"),
                         url.replace("7654321", "change-1"), url.replace("&orderChangeId=7654321", "")])]:
            browser._checkout_payment_observation.return_value = page
            self.assertIsNone(browser.checkout_payment_failure(context, expected_order_id="order-1"))
        browser._eval.assert_not_called()

    def test_late_native_failure_requires_original_terminal_response_and_route(self):
        import json
        import shutil
        import subprocess
        from unittest import mock
        from oda_browser import MathemBrowser
        node = shutil.which("node")
        if not node:
            self.skipTest("Node executes the native payment-resolution script")
        browser = MathemBrowser.__new__(MathemBrowser)
        browser._checkout_deadline = None
        browser._invoke = mock.Mock(return_value={"tabs": [{"tabId": "owned", "active": True}]})
        context = {"tab_id": "owned", "payment_id": "123456"}
        url = "https://www.mathem.se/se/checkout/retry/?orderNumber=order-1"
        browser._checkout_payment_observation = mock.Mock(return_value={"url": url, "failed": True})
        native = {"type": "checkout-payment-retry", "params": {"order_number": "order-1", "order_change_id": None}}
        harness = r"""
const {script,c}=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
global.location={href:c.url};const calls=[];
global.fetch=async(url,options)=>{calls.push({url,...options});return {ok:c.ok,json:async()=>{if(c.changed)location.href+='&changed=1';return c.response}}};
Promise.resolve(eval(script)).then(result=>process.stdout.write(JSON.stringify({result:JSON.parse(result),calls})));
"""
        config = {"url": url, "ok": True, "response": native}
        calls = []
        def evaluate(script):
            run = subprocess.run([node, "-e", harness], input=json.dumps({"script": script, "c": config}),
                                 text=True, capture_output=True, check=True, timeout=10)
            result = json.loads(run.stdout)
            calls.extend(result["calls"])
            return result["result"]
        browser._eval = evaluate
        self.assertEqual(browser.checkout_payment_failure(context), {"payment_failed": True, "order_id": "order-1"})
        self.assertEqual(calls, [{"url": "/api/v1/payments/adyen/three-ds/123456/", "method": "GET",
                                  "credentials": "same-origin", "redirect": "error"}])
        for change in [{"ok": False}, {"changed": True},
                       {"response": {**native, "type": "payments-providers-adyen-three-ds"}},
                       *({"response": {**native, "params": params}} for params in [
                           {"order_number": "other", "order_change_id": None},
                           {"order_number": ["order-1"], "order_change_id": None},
                           {"order_number": "order-1", "order_change_id": "change-1"},
                           {"order_number": "order-1"},
                           {**native["params"], "extra": True}])]:
            config = {"url": url, "ok": True, "response": native, **change}
            self.assertIsNone(browser.checkout_payment_failure(context))
        browser._eval = mock.Mock(side_effect=AssertionError("must not query an unrelated payment route"))
        for page in [{"url": url, "failed": False}, {"url": url + "&orderChangeId=change-1", "failed": True},
                     {"url": url.replace("www.mathem.se", "example.com"), "failed": True}, None]:
            browser._checkout_payment_observation.return_value = page
            self.assertIsNone(browser.checkout_payment_failure(context))
        browser._eval.assert_not_called()

    def test_native_challenge_visibility_and_exact_retained_route_without_navigation(self):
        import json
        import shutil
        import subprocess
        from unittest import mock
        from oda_browser import OdaBrowser, MathemBrowser
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the native DOM observation")
        harness = r"""
const {script,c}=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
global.location={href:c.url};
global.getComputedStyle=e=>({display:e.hidden?'none':'block',visibility:'visible',opacity:'1'});
const parent={hidden:c.hiddenAncestor};
const frame={parentElement:parent,getBoundingClientRect:()=>({width:c.zero?0:400,height:400})};
const container={parentElement:parent,getBoundingClientRect:()=>({width:400,height:400}),querySelectorAll:s=>s==='iframe[name="threeDSIframe"]'?(c.duplicate?[frame,frame]:[frame]):[]};
global.document={querySelectorAll:s=>s==='.adyen-checkout__threeds2__challenge'?(c.fingerprint?[]:[container]):[]};
process.stdout.write(eval(script));
"""
        for cls, base in [(OdaBrowser, "https://oda.com/no/"), (MathemBrowser, "https://www.mathem.se/se/")]:
            browser = cls.__new__(cls)
            browser._checkout_deadline = None
            browser._invoke = mock.Mock(return_value={"tabs": [{"tabId": "owned", "active": True}]})
            context = {"tab_id": "owned", "payment_id": "123456"}
            url = base + "checkout/threeDS/?paymentId=123456"
            config = {"url": url}
            def evaluate(script):
                result = subprocess.run([node, "-e", harness], input=json.dumps({"script": script, "c": config}),
                                        capture_output=True, text=True, check=True, timeout=10)
                return json.loads(result.stdout)
            browser._eval = evaluate
            for change in ({}, {"fingerprint": True}, {"hiddenAncestor": True}, {"zero": True}, {"duplicate": True}):
                config = {"url": url, **change}
                self.assertEqual(browser.checkout_payment_authentication(context), {"active": True, "challenge": not change})
            for other in [url.replace("123456", "98765"), url + "&other=1", url + "#x",
                          url.replace(base, "https://example.com/no/"), base + "checkout/confirm/"]:
                config = {"url": other}
                self.assertIsNone(browser.checkout_payment_authentication(context))
            browser._invoke.return_value = {"tabs": [{"tabId": "different", "active": True}]}
            browser._eval = mock.Mock(side_effect=AssertionError("must not inspect another tab"))
            self.assertIsNone(browser.checkout_payment_authentication(context))
            self.assertTrue(all(call.args == ("tab", "list") for call in browser._invoke.call_args_list))

    def test_lost_first_observation_stays_unresolved_without_inventing_payment_identity(self):
        from unittest import mock
        from oda_browser import MathemBrowser
        browser = MathemBrowser.__new__(MathemBrowser)
        browser._invoke = mock.Mock(return_value={"tabs": [{"tabId": "owned", "active": True}]})
        browser._settle = mock.Mock()
        browser._eval = mock.Mock(side_effect=HouseholdError("lost first observation"))
        self.assertEqual(browser._capture_checkout_payment("owned"), {"authentication_unresolved": True})
        self.assertEqual(browser._capture_checkout_payment(None), {"authentication_unresolved": True})
        self.assertIsNone(browser._capture_checkout_payment(None, authentication_expected=False))
        browser._eval = mock.Mock(return_value={"url": "https://www.mathem.se/se/checkout/retry/?orderNumber=order-1", "failed": True})
        self.assertEqual(browser._capture_checkout_payment("owned"), {"payment_failed": True, "order_id": "order-1"})

    def test_recovery_capture_ignores_old_failure_until_new_payment_redirect(self):
        from unittest import mock
        from oda_browser import MathemBrowser
        browser = MathemBrowser.__new__(MathemBrowser)
        browser._invoke = mock.Mock(return_value={"tabs": [{"tabId": "owned", "active": True}]})
        browser._settle = mock.Mock()
        old = {"url": "https://www.mathem.se/se/checkout/retry/?orderNumber=order-1", "failed": True}
        auth = {"url": "https://www.mathem.se/se/checkout/threeDS/?paymentId=123456", "challenge": True}
        browser._eval = mock.Mock(side_effect=[deepcopy(old)] * 2 + [deepcopy(auth)] * 58)
        self.assertEqual(browser._capture_checkout_payment("owned", capture_failure=False),
                         {"authentication_context": {"tab_id": "owned", "payment_id": "123456"}})
        browser._eval = mock.Mock(return_value=old)
        self.assertEqual(browser._capture_checkout_payment("owned", capture_failure=False),
                         {"authentication_unresolved": True})
        self.assertEqual(browser._eval.call_count, 60)

    def test_original_capture_retains_context_but_terminal_success_or_failure_resolves_it(self):
        from unittest import mock
        from oda_browser import MathemBrowser
        browser = MathemBrowser.__new__(MathemBrowser)
        browser._invoke = mock.Mock(return_value={"tabs": [{"tabId": "owned", "active": True}]})
        browser._settle = mock.Mock()
        auth = {"url": "https://www.mathem.se/se/checkout/threeDS/?paymentId=123456", "challenge": True}
        context = {"tab_id": "owned", "payment_id": "123456"}
        for end, expected in [(HouseholdError("lost observation"), {"authentication_context": context}),
                              ({"url": "https://www.mathem.se/se/checkout/success/"}, None),
                              ({"url": "https://www.mathem.se/se/checkout/retry/?orderNumber=order-1&orderChangeId=change-1", "failed": True},
                               {"payment_failed": True, "order_id": "order-1", "order_change_id": "change-1"})]:
            browser._eval = mock.Mock(side_effect=[deepcopy(auth), end, end])
            self.assertEqual(browser._capture_checkout_payment("owned", order_id="order-1"), expected)


class MathemRetryBrowserTests(unittest.TestCase):
    def test_exact_dispatch_page_capture_and_missing_or_foreign_results(self):
        from unittest import mock
        from oda_browser import MathemBrowser
        url = "https://www.mathem.se/se/checkout/retry/?orderNumber=order-1&orderChangeId=change-1"
        browser = MathemBrowser.__new__(MathemBrowser)
        browser._settle = mock.Mock()
        browser._invoke = mock.Mock(return_value={"tabs": [{"tabId": "owned", "active": True}]})
        browser._eval = mock.Mock(side_effect=[HouseholdError("navigation context destroyed"), {"url": url, "failed": True}])
        result = browser._capture_addition_failure("order-1", "owned")
        self.assertEqual(result, {"payment_failed": True, "order_id": "order-1", "order_change_id": "change-1"})
        self.assertEqual(browser._eval.call_count, 2)
        self.assertFalse(any(args.args[0] in {"open", "click"} for args in browser._invoke.call_args_list))
        for wrong in (url.replace("order-1", "order-2"), url.replace("www.mathem.se", "example.com"),
                      url + "&orderChangeId=change-2", url + "#other", url.replace("&orderChangeId=change-1", "")):
            browser._eval = mock.Mock(return_value={"url": wrong, "failed": True})
            self.assertEqual(browser._capture_addition_failure("order-1", "owned"), {"authentication_unresolved": True})
        browser._eval = mock.Mock(return_value={"url": url, "failed": False})
        self.assertEqual(browser._capture_addition_failure("order-1", "owned"), {"authentication_unresolved": True})
        browser._invoke.return_value = {"tabs": [{"tabId": "different", "active": True}]}
        browser._eval.reset_mock()
        self.assertEqual(browser._capture_addition_failure("order-1", "owned"), {"authentication_unresolved": True})
        browser._eval.assert_not_called()
        self.assertEqual(browser._capture_addition_failure("order-1", None), {"authentication_unresolved": True})

    def test_actual_addition_retry_scripts_bind_payable_overview_and_final_review(self):
        import json
        import shutil
        import subprocess
        from contextlib import nullcontext
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import MathemBrowser, _oda_checkout_surface_script, _oda_checkout_amount_script
        node = shutil.which("node")
        if not node:
            self.skipTest("Node executes the actual final browser script")
        harness = PAYMENT_DOM.replace("Vi leverer varene dine", "Vi levererar din beställning")
        expected = {"delivery_address": "Eksempelveien 1", "total_minor": 1850, "product_count": 1}
        url = "https://www.mathem.se/se/checkout/retry/?orderNumber=order-1&orderChangeId=change-1"
        rows = [["1 vara", "18,50 kr"], ["Totalt inkl. moms", "18,51 kr"]]
        payment = {"method": "saved_card"}
        def evaluate(script, **change):
            config = {"url": url, "rows": rows, "selected": 2, "button": "Bekräfta och betala 18,50 kr", **change}
            result = subprocess.run([node, "-e", harness], input=json.dumps({"script": script, "c": config}), text=True, capture_output=True, check=True)
            return json.loads(result.stdout)
        read = _oda_checkout_amount_script(1850, expected_product_count=1, provider="mathem", retry=True, addition_retry=True)
        amounts = evaluate(read)["result"]
        self.assertTrue(amounts["amounts_valid"])
        self.assertEqual(amounts["amounts"]["provider_total"], 1851)
        self.assertEqual(amounts["amounts"]["product_subtotal"], 1850)
        self.assertFalse(evaluate(_oda_checkout_amount_script(1850, expected_product_count=1, provider="mathem", retry=True))["result"]["amounts_valid"])
        surface = evaluate(_oda_checkout_surface_script(expected, payment, provider="mathem"))["result"]
        review = json.loads(json.dumps({"order_id": "order-1", "binding": {}, "payment_choice": payment,
                                       "surface": surface, "amounts_minor": amounts["amounts"]}, sort_keys=True))
        changes = [{}, {"button": "Bekräfta och betala 18,51 kr"}, {"payDisabled": True}, {"selected": 0},
                   {"url": url.replace("change-1", "change-2")},
                   {"rows": [["1 vara", "18,50 kr"], ["Totalt inkl. moms", "18,52 kr"]]},
                   {"rows": [["1 vara", "18,49 kr"], ["Totalt inkl. moms", "18,51 kr"]]},
                   {"rows": [["2 varor", "18,50 kr"], ["Totalt inkl. moms", "18,51 kr"]]},
                   {"rows": rows + [["Extra avgift", "1,00 kr"]]},
                   {"rows": rows + [["Leverans", "1,00 kr"]]}]
        for change in changes:
            with self.subTest(change=change):
                browser = MathemBrowser.__new__(MathemBrowser)
                browser._checkout_dispatch_tab = lambda: None
                browser._checkout_deadline = None
                browser._checkout_operation = lambda *a, **k: nullcontext()
                browser._cart_expectation = lambda cart: expected
                browser._order_cart = lambda cart, *a: cart
                browser.review_payment_recovery = lambda *a, **k: deepcopy(review)
                observed, callbacks = [], []
                def final_eval(script):
                    self.assertEqual(callbacks, [True])
                    result = evaluate(script, **change)
                    observed.append(result)
                    return result["result"]
                browser._eval = final_eval
                def submit():
                    browser.submit_payment_recovery({}, review, lambda: callbacks.append(True),
                        addition={"before": {"order": {}}, "order_change_id": "change-1"})
                if change:
                    with self.assertRaises(CheckoutPreconditionError): submit()
                else:
                    submit()
                self.assertEqual(observed[0]["clicks"], [] if change else ["PAY"])


class OdaRetryZeroFeeTests(unittest.TestCase):
    def test_explicit_zero_bag_fee_allows_same_addition_but_nonzero_fee_stops(self):
        import json
        import shutil
        import subprocess
        from test_payment_setup import PAYMENT_DOM
        from oda_browser import _oda_checkout_amount_script
        node = shutil.which("node")
        if not node:
            self.skipTest("Node executes the actual amount review")
        script = _oda_checkout_amount_script(4370, expected_product_count=2,
                                             provider="oda", retry=True, addition_retry=True)
        for fee, valid in (("0,00 kr", True), ("1,00 kr", False)):
            with self.subTest(fee=fee):
                config = {"url": "https://oda.com/no/checkout/retry/?orderNumber=order-1&orderChangeId=123",
                          "rows": [["2 varer", "43,70 kr"], ["Leveringsemballasje", fee], ["Total inkl. MVA", "43,70 kr"]],
                          "selected": 2, "button": "Betal 43,70 kr"}
                result = subprocess.run([node, "-e", PAYMENT_DOM],
                    input=json.dumps({"script": script, "c": config}), text=True, capture_output=True, check=True)
                observed = json.loads(result.stdout)["result"]
                self.assertEqual(observed["amounts_valid"], valid)
                self.assertEqual(observed["amounts"]["product_subtotal"], 4370)


class VippsSwitchObserverTests(unittest.TestCase):
    """Execute the actual Node observer against one synthetic CDP payment tab."""

    def observe(self, **changes):
        import json
        import shutil
        import subprocess
        from oda_payment_switch import _VIPPS_OBSERVER_SCRIPT
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the payment observer")
        fixture = r'''
import vm from 'node:vm';
const test=TEST;
let clicks=0,reads=0,socket;
const source='https://pay.vipps.no/?token=synthetic';
const pollUrl='https://api.vipps.no/synthetic/request';
const auth={Authorization:test.wrongAuth?'Bearer other':'Bearer synthetic','Ocp-Apim-Subscription-Key':'DO_NOT_EMIT_SUBSCRIPTION','Content-Type':'application/json','Origin':'https://pay.vipps.no'};
const location={origin:'https://pay.vipps.no',href:test.changedSurface?'https://pay.vipps.no/?token=other':source};
const link={innerText:'Cancel the payment',href:'https://oda.com/no/checkout/123/synthetic/redirect-return/',
 getAttribute:k=>k==='aria-label'?'Cancel payment and return to the webshop':null,
 getBoundingClientRect:()=>({x:5,y:5,width:40,height:20}),contains:()=>false,scrollIntoView(){},
 click(){clicks++;
  for(const [method,params]of[
   ['Network.requestWillBeSent',{requestId:'delete',request:{url:pollUrl,method:'DELETE',headers:auth}}],
   ['Network.responseReceived',{requestId:'delete',response:{status:test.deleteHttp??204}}]
  ])socket.fire('message',{data:JSON.stringify({sessionId:'session',method,params})});
  // The real gateway returns even when cancellation failed.
  location.href='https://oda.com/no/checkout/retry/?orderNumber=order-1&orderChangeId=123';
 }};
const document={querySelectorAll:selector=>selector==='a.cancel-link[href]'?[link]:[],elementFromPoint:()=>link};
globalThis.fetch=async(url,options)=>{if(url!==pollUrl||options.headers['Content-Type']!=='application/json'||options.headers.Origin!=='https://pay.vipps.no')throw Error('Observed request headers were lost');const index=reads++;return {status:test.readHttp??200,
 headers:{get:()=> 'application/json'},json:async()=>({status:(test.statuses||['SUBMITTED','SUBMITTED','REJECTED'])[Math.min(index,(test.statuses||[]).length?test.statuses.length-1:2)]})};};
globalThis.WebSocket=class {
 constructor(){socket=this;this.listeners={};queueMicrotask(()=>this.fire('open',{}));}
 addEventListener(k,f){(this.listeners[k]??=[]).push(f)}
 fire(k,v){for(const f of this.listeners[k]||[])f(v)}
 async send(raw){const m=JSON.parse(raw);let result={};
  if(m.method==='Target.getTargets')result={targetInfos:[{type:'page',url:test.wrongTarget?'https://pay.vipps.no/?token=other':source,targetId:'owned'}]};
  if(m.method==='Target.createTarget'){if(m.params.url!=='https://pay.vipps.no/'||!m.params.background)throw Error('Unsafe reader page');result={targetId:'reader'}};
  if(m.method==='Target.attachToTarget')result={sessionId:m.params.targetId==='reader'?'reader-session':'session'};
  if(m.method==='Runtime.evaluate')result={result:{value:await vm.runInNewContext(m.params.expression,{document,location:m.sessionId==='reader-session'?{origin:'https://pay.vipps.no'}:location,URL,AbortSignal,fetch:globalThis.fetch,getComputedStyle:()=>({visibility:'visible',display:'block',opacity:'1'})})}};
  if(m.method==='Network.getResponseBody')result={body:JSON.stringify({status:'SUBMITTED'})};
  queueMicrotask(()=>{this.fire('message',{data:JSON.stringify({id:m.id,result})});
   if(m.method==='Network.enable'&&!test.noPoll)for(const [method,params]of[
    ['Network.requestWillBeSent',{requestId:'poll',request:{url:pollUrl,method:'GET',headers:auth}}],
    ['Network.responseReceived',{requestId:'poll',response:{status:test.pollHttp??200}}],
    ['Network.loadingFinished',{requestId:'poll'}]
   ])this.fire('message',{data:JSON.stringify({sessionId:'session',method,params})});
  });
 }
 close(){}
};
process.on('exit',()=>process.stderr.write(JSON.stringify({clicks,reads})));
'''.replace('TEST', json.dumps(changes))
        cfg = {'endpoint': 'ws://localhost/synthetic', 'url': 'https://pay.vipps.no/?token=synthetic',
               'mode': 'cancel', 'poll_path': '/synthetic/request', 'observe_ms': 25, 'after_ms': 25,
               'prior_attempted': changes.get('prior_attempted', False)}
        process = subprocess.run([node, '--input-type=module', '-e', fixture + _VIPPS_OBSERVER_SCRIPT],
                                 input=json.dumps(cfg) + '\ncancel_once\n', text=True,
                                 capture_output=True, timeout=10)
        self.assertNotIn('DO_NOT_EMIT', process.stdout)
        self.assertNotIn('Bearer synthetic', process.stdout)
        return [json.loads(row) for row in process.stdout.splitlines()], json.loads(process.stderr)

    def test_native_cancel_requires_independent_terminal_status_after_redirect(self):
        events, metrics = self.observe()
        self.assertTrue(events[0]['ready'])
        self.assertEqual(events[0]['payment_id'], '123')
        self.assertEqual(events[-1]['payment_id'], '123')
        self.assertEqual(events[-1]['status'], 'closed')
        self.assertEqual(events[-1]['terminal_status'], 'REJECTED')
        self.assertEqual(events[-1]['delete_http_status'], 204)
        self.assertEqual(metrics['clicks'], 1)
        events, metrics = self.observe(deleteHttp=500, statuses=['SUBMITTED'])
        self.assertEqual(events[-1]['status'], 'unknown')
        self.assertEqual(events[-1]['delete_http_status'], 500)
        self.assertEqual(metrics['clicks'], 1)

    def test_approval_race_is_paid_and_never_authorizes_replacement(self):
        for statuses, clicks in ((['ACCEPTED'], 0), (['SUBMITTED', 'ACCEPTED'], 0),
                                 (['SUBMITTED', 'SUBMITTED', 'ACCEPTED'], 1)):
            with self.subTest(statuses=statuses):
                events, metrics = self.observe(statuses=statuses)
                self.assertEqual(events[-1]['status'], 'paid')
                self.assertEqual(metrics['clicks'], clicks)

    def test_prior_attempt_observes_without_repeating_native_cancel(self):
        events, metrics = self.observe(prior_attempted=True, statuses=['SUBMITTED'])
        self.assertEqual(events[-1]['status'], 'unknown')
        self.assertEqual(metrics['clicks'], 0)
        events, metrics = self.observe(prior_attempted=True, statuses=['FAILED'])
        self.assertEqual(events[-1]['status'], 'closed')
        self.assertEqual(metrics['clicks'], 0)

    def test_missing_poll_unauthorized_status_and_changed_source_never_click(self):
        for changes in ({'noPoll': True}, {'pollHttp': 401, 'readHttp': 401}, {'readHttp': 401},
                        {'wrongTarget': True}, {'changedSurface': True}, {'wrongAuth': True}):
            with self.subTest(changes=changes):
                events, metrics = self.observe(**changes)
                self.assertEqual(events[-1]['status'], 'unknown')
                self.assertEqual(metrics['clicks'], 0)


class OdaSamePaymentRetryTests(unittest.TestCase):
    def test_same_payment_get_binds_target_and_rejects_changed_native_page(self):
        from contextlib import contextmanager, nullcontext
        from oda_payment_switch import prepare_oda_addition_retry, verify_oda_addition_retry
        merchant = Merchant()
        binding = {"account_reference_digest": "a" * 64, "receipt_address": "Example street 1"}
        class Browser:
            def __init__(self):
                self.url = "https://oda.com/no/account/orders/order-1/"
                self.api_change = 123
                self.scripts = []
            def _checkout_operation(self, *args, **kwargs): return nullcontext()
            def _binding_client(self): return merchant
            @contextmanager
            def _inspection_tab(self):
                previous = self.url
                self.url = "https://oda.com/no/"
                try:
                    yield
                finally:
                    self.url = previous
            def _read_order_binding(self, order_id, before, **kwargs):
                assert kwargs["expected_binding"] == binding
                self.url = "https://oda.com/no/account/orders/order-1/"
            def _open(self, url): self.url = url
            def _invoke(self, *args):
                assert args == ("get", "url")
                return {"url": self.url}
            def _eval(self, script):
                assert "method:'GET'" in script
                assert "'/api/v1/checkout/payment/'+\"456\"+'/retry/'" in script
                self.scripts.append(script)
                return {"retry": {"type": "checkout-payment-retry", "params": {
                    "order_number": "order-1", "order_change_id": self.api_change},
                    "payload": {"extra_items_group": []}}}
        browser = Browser()
        closure = {"status": "closed", "terminal_status": "REJECTED", "payment_id": "456"}
        before = deepcopy(merchant.order)
        target = prepare_oda_addition_retry(browser, "order-1", CART, before, binding,
                                           deadline=999999999, closure=closure)
        self.assertEqual(target["order_change_id"], "123")
        self.assertEqual(target["payment_id"], "456")
        self.assertGreaterEqual(len(browser.scripts), 2)
        verify_oda_addition_retry(browser, "order-1", CART, before, binding, target, deadline=999999999)
        browser.url = browser.url.replace("orderChangeId=123", "orderChangeId=999")
        with self.assertRaisesRegex(HouseholdError, "target changed"):
            verify_oda_addition_retry(browser, "order-1", CART, before, binding, target, deadline=999999999)
        browser.url = browser.url.replace("orderChangeId=999", "orderChangeId=123")
        browser.api_change = 999
        with self.assertRaisesRegex(HouseholdError, "target changed"):
            verify_oda_addition_retry(browser, "order-1", CART, before, binding, target, deadline=999999999)
        browser.api_change = 123
        changed_cart = deepcopy(CART)
        changed_cart["items"][0]["quantity"] = 2
        with self.assertRaisesRegex(HouseholdError, "goods changed"):
            verify_oda_addition_retry(browser, "order-1", changed_cart, before, binding, target, deadline=999999999)
        with self.assertRaisesRegex(HouseholdError, "not proven closed"):
            prepare_oda_addition_retry(browser, "order-1", CART, before, binding, deadline=999999999,
                                      closure={**closure, "status": "unknown"})


class VippsNativeTerminalTests(unittest.TestCase):
    def fixture(self):
        import json
        poll_url = "https://api.vipps.no/vipps-epayment-legacy-mobile-api/landing-page"
        validation = {"url": poll_url + "/validate-token?token=source", "method": "GET", "status": 200,
                      "timestamp": 1, "requestId": "validation", "responseBody": json.dumps({
                          "amount": 4370, "currency": "NOK", "url": poll_url,
                          "fallback": "https://oda.com/no/checkout/456/synthetic/redirect-return/?r=synthetic"})}
        poll = {"url": poll_url, "method": "GET", "status": 200, "timestamp": 2, "requestId": "poll",
                "headers": {"authorization": "Bearer source"}, "responseBody": '{"status":"TIMEOUT"}'}
        class Browser:
            def __init__(self): self.rows = [validation, poll]
            def _invoke(self, *args):
                if args[:2] == ("network", "requests"): return {"requests": deepcopy(self.rows)}
                assert args[:2] == ("network", "request")
                return deepcopy(next(row for row in self.rows if row["requestId"] == args[2]))
        return Browser(), validation, poll

    def test_native_http200_timeout_is_positive_terminal_and_newer_acceptance_is_paid(self):
        from oda_payment_switch import _native_vipps_terminal
        browser, _, poll = self.fixture()
        context = {"expected_total": 4370, "gateway_url_digest": "a" * 64}
        result = _native_vipps_terminal(browser, "https://pay.vipps.no/?token=source", context)
        self.assertEqual((result["status"], result["terminal_status"], result["source"]),
                         ("closed", "TIMEOUT", "native_http200"))
        self.assertEqual(result["payment_id"], "456")
        browser.rows.append({**poll, "timestamp": 3, "requestId": "newer", "responseBody": '{"status":"ACCEPTED"}'})
        self.assertEqual(_native_vipps_terminal(browser, "https://pay.vipps.no/?token=source", context)["status"], "paid")

    def test_http401_ui_timeout_and_mismatched_source_prove_nothing(self):
        import json
        from oda_payment_switch import _native_vipps_terminal
        for change in ("http401", "wrong_auth", "wrong_validation", "wrong_amount", "wrong_fallback", "not_terminal"):
            with self.subTest(change=change):
                browser, validation, poll = self.fixture()
                if change == "http401": poll["status"] = 401
                if change == "wrong_auth": poll["headers"]["authorization"] = "Bearer different"
                if change == "wrong_validation": validation["url"] = validation["url"].replace("token=source", "token=other")
                if change == "not_terminal": poll["responseBody"] = '{"status":"SUBMITTED"}'
                if change in {"wrong_amount", "wrong_fallback"}:
                    claims = json.loads(validation["responseBody"])
                    claims["amount" if change == "wrong_amount" else "fallback"] = 1 if change == "wrong_amount" else "https://example.org/no/checkout/456/synthetic/redirect-return/"
                    validation["responseBody"] = json.dumps(claims)
                self.assertIsNone(_native_vipps_terminal(browser, "https://pay.vipps.no/?token=source",
                                                       {"expected_total": 4370, "gateway_url_digest": "a" * 64}))

    def test_missing_latest_body_retains_only_binding_not_older_terminal_proof(self):
        from oda_payment_switch import _native_vipps_binding, _native_vipps_terminal
        browser, _, poll = self.fixture()
        browser.rows.append({**poll, "timestamp": 3, "requestId": "closed-reader", "responseBody": None})
        context = {"expected_total": 4370, "gateway_url_digest": "a" * 64}
        url = "https://pay.vipps.no/?token=source"
        binding = _native_vipps_binding(browser, url, context)
        self.assertEqual(binding["payment_id"], "456")
        self.assertEqual(binding["headers"], poll["headers"])
        self.assertIsNone(binding["status"])
        self.assertIsNone(_native_vipps_terminal(browser, url, context))
        for invalid in ("", "not-json", "{}", '{"status":"UNRECOGNIZED"}'):
            with self.subTest(body=invalid):
                browser.rows[-1]["responseBody"] = invalid
                self.assertIsNone(_native_vipps_binding(browser, url, context))

    def test_missing_body_outcome_requires_fresh_successful_native_read(self):
        from unittest import mock
        from oda_payment_switch import native_vipps_request_state
        browser, _, poll = self.fixture()
        poll["responseBody"] = None
        native_invoke = browser._invoke
        browser._invoke = lambda *args: ({"cdpUrl": "ws://localhost/synthetic"}
                                         if args == ("get", "cdp-url") else native_invoke(*args))
        context = {"expected_total": 4370, "gateway_url_digest": "a" * 64}
        url = "https://pay.vipps.no/?token=source"
        cases = [({"status": "closed", "terminal_status": "TIMEOUT"}, {"status": "expired", "terminal_status": "TIMEOUT"}),
                 ({"status": "paid", "terminal_status": "ACCEPTED"}, {"status": "sent", "terminal_status": "ACCEPTED"}),
                 ({"status": "unknown", "terminal_status": "SUBMITTED"}, {"status": "sent"}),
                 ({"status": "unknown", "read_http_status": 401}, {"status": "unknown"}),
                 ({"status": "unknown", "read_content_json": False}, {"status": "unknown"})]
        for observed, expected in cases:
            with self.subTest(observed=observed), mock.patch("oda_payment_switch.shutil.which", return_value="node"), \
                    mock.patch("oda_payment_switch.subprocess.Popen") as spawn, \
                    mock.patch("oda_payment_switch._line", return_value=observed):
                spawn.return_value.poll.return_value = 0
                result = native_vipps_request_state(browser, url, context, deadline=999999999)
                self.assertEqual(result, expected)
                import json
                cfg = json.loads(spawn.return_value.stdin.write.call_args.args[0])
                self.assertEqual(cfg["mode"], "state")
                self.assertIsNone(cfg["poll_seed"]["status"])
                self.assertEqual(cfg["poll_seed"]["payment_id"], "456")
        with mock.patch("oda_payment_switch.shutil.which", return_value=None):
            self.assertEqual(native_vipps_request_state(browser, url, context, deadline=999999999),
                             {"status": "unknown"})

    def test_missing_body_close_observes_without_repeating_cancellation(self):
        import hashlib
        from contextlib import nullcontext
        from unittest import mock
        from oda_payment_switch import close_vipps_request
        browser, _, poll = self.fixture()
        poll["responseBody"] = None
        url = "https://pay.vipps.no/?token=source"
        native_invoke = browser._invoke
        browser._invoke = lambda *args: ({"url": url} if args == ("get", "url") else
                                         {"cdpUrl": "ws://localhost/synthetic"} if args == ("get", "cdp-url") else native_invoke(*args))
        browser.checkout_provider = "oda"
        browser.vipps_phone_number = "12345678"
        browser._checkout_operation = lambda *args, **kwargs: nullcontext()
        browser._checkout_dispatch_tab = lambda: "owned"
        browser._select_payment_tab = lambda tab_id: tab_id == "owned"
        browser._eval = lambda script: {"identity": True, "expired": True}
        context = {"expected_total": 4370, "gateway_url_digest": hashlib.sha256(url.encode()).hexdigest(), "tab_id": "owned"}
        for status, terminal in (("closed", "TIMEOUT"), ("paid", "ACCEPTED"), ("unknown", "UNKNOWN")):
            with self.subTest(status=status), mock.patch("oda_payment_switch.shutil.which", return_value="node"), \
                    mock.patch("oda_payment_switch.subprocess.Popen") as spawn, \
                    mock.patch("oda_payment_switch._line", return_value={"status": status, "terminal_status": terminal, "payment_id": "456"}):
                spawn.return_value.poll.return_value = 0
                clicks = []
                result = close_vipps_request(browser, context, clicks.append, deadline=999999999,
                                            prior={"cancel_attempted": True})
                self.assertEqual(result["status"], status)
                self.assertEqual(clicks, [])
                self.assertEqual(spawn.return_value.stdin.write.call_count, 1)
                self.assertTrue(result["cancel_attempted"])

    def test_recorded_submitted_remains_sent_when_fresh_reader_unavailable(self):
        from unittest import mock
        from oda_payment_switch import native_vipps_request_state
        browser, _, poll = self.fixture()
        context = {"expected_total": 4370, "gateway_url_digest": "a" * 64}
        url = "https://pay.vipps.no/?token=source"
        with mock.patch("oda_payment_switch.shutil.which", return_value=None):
            poll["responseBody"] = '{"status":"SUBMITTED"}'
            self.assertEqual(native_vipps_request_state(browser, url, context, deadline=999999999),
                             {"status": "sent"})
            poll["responseBody"] = '{"status":"PENDING"}'
            self.assertEqual(native_vipps_request_state(browser, url, context, deadline=999999999),
                             {"status": "unknown"})
        poll["responseBody"] = '{"status":"SUBMITTED"}'
        native_invoke = browser._invoke
        browser._invoke = lambda *args: ({"cdpUrl": "ws://untrusted.invalid"}
                                         if args == ("get", "cdp-url") else native_invoke(*args))
        with mock.patch("oda_payment_switch.shutil.which", return_value="node"):
            self.assertEqual(native_vipps_request_state(browser, url, context, deadline=999999999),
                             {"status": "sent"})


    def test_redirected_owned_tab_recovers_exact_source_terminal_without_cancel(self):
        import hashlib
        from contextlib import nullcontext
        from oda_payment_switch import close_vipps_request
        browser, _, poll = self.fixture()
        source = "https://pay.vipps.no/?token=source"
        browser.rows.append({"url": source, "method": "GET", "resourceType": "Document"})
        native_invoke = browser._invoke
        browser._invoke = lambda *args: {"url": "https://oda.com/no/checkout/retry/"} if args == ("get", "url") else native_invoke(*args)
        browser.checkout_provider = "oda"
        browser._checkout_operation = lambda *args, **kwargs: nullcontext()
        browser._checkout_dispatch_tab = lambda: "owned"
        browser._select_payment_tab = lambda tab_id: tab_id == browser._checkout_dispatch_tab()
        context = {"expected_total": 4370, "gateway_url_digest": hashlib.sha256(source.encode()).hexdigest(), "tab_id": "owned"}
        clicks = []
        result = close_vipps_request(browser, context, clicks.append, deadline=999999999)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(clicks, [])
        poll["responseBody"] = '{"status":"SUBMITTED"}'
        self.assertEqual(close_vipps_request(browser, context, clicks.append, deadline=999999999)["status"], "unknown")
        poll["responseBody"] = '{"status":"TIMEOUT"}'
        context["gateway_url_digest"] = "b" * 64
        self.assertEqual(close_vipps_request(browser, context, clicks.append, deadline=999999999)["status"], "unknown")
        self.assertEqual(clicks, [])


if __name__ == "__main__":
    unittest.main()

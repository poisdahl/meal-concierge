"""Synthetic managed MENY neutral-cart and fresh order evidence."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import ANY, Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import HouseholdError, StateStore
from meny import MenyClient
from meny_edit_observation import observe
from service import Application
import test_meal_concierge as base


class MenyEditObservationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store, self.shop, _, self.app, _ = base.CartPlanTests.app(directory.name, "meny")
        self.now = datetime(2026, 9, 1, tzinfo=timezone.utc)
        self.app._now = lambda: self.now
        self.order_id = "99990001"
        self.order = {"provider": "meny", "orderNumber": self.order_id, "order_number": self.order_id,
                      "id": self.order_id, "status": "confirmed", "code": "TEST-CODE-1", "grossAmount": 40,
                      "deliverySlotDisplay": "torsdag 3. sep. kl. 09:00-12:00",
                      "products": [{"identity": "Brokkoli", "name": "Brokkoli", "quantity": 1}],
                      "productQuantityCount": 1, "merchant_created_at": "2026-08-31T12:00:00Z"}
        self.shop.orders = [self.order]
        self.app.handle({"operation": "orders", "action": "change_begin", "order_id": self.order_id})
        self.start = self.store.read()
        self.change = self.start["order_change"]
        self.tracking = {"order_id": self.order_id, "status": "confirmed"}
        self.cart = {**self.shop.cart, "ordinary_cart": True}
        self.neutral = {"provider": "meny", "order_id": None, "code": None, "editing": False}
        self.deadline = time.monotonic() + 60
        self.calls = []
        self.shop.call = self.read
        self.shop.verify_order_change = self.verify
        self.shop.abort_order_change = Mock(side_effect=AssertionError("merchant abort is forbidden"))

    def read(self, tool, arguments, *, deadline):
        self.assertEqual(deadline, self.deadline)
        self.calls.append(tool)
        self.now += timedelta(seconds=1)
        self.assertEqual(arguments, {"observe_order_mode": True} if tool == "get_cart"
                         else {"order_number": self.order_id})
        value = {"get_cart": self.cart, "get_order": self.order, "order_tracking": self.tracking}[tool]
        return {"observed_at": self.now.isoformat(), **deepcopy(value)}

    def verify(self, order_id, code, *, deadline):
        self.assertEqual((order_id, code, deadline), (None, None, self.deadline))
        self.calls.append("verify")
        return self.neutral

    def tearDown(self):
        self.shop.abort_order_change.assert_not_called()
        self.assertEqual(self.shop.change_begins, 1)
        self.assertEqual(self.shop.checkout_clicks, 0)
        self.assertEqual(self.store.read(), self.start)

    def test_observations_are_repeatable_without_reusing_cached_reads(self):
        for _ in range(2):
            self.calls.clear()
            self.assertEqual(observe(self.app, self.change, self.deadline), (self.cart, self.order, self.tracking))
            self.assertEqual(self.calls, ["get_cart", "get_order", "order_tracking", "verify", "get_cart"])

    def test_terminal_receipt_can_change_but_must_still_belong_to_the_same_order(self):
        self.cart.update(items=[], count=0, subtotal=None, total=0)
        for status in ("cancelled", "delivered"):
            self.order.update(status=status, grossAmount=0 if status == "cancelled" else 39,
                              deliverySlotDisplay="3. september 2026")
            self.tracking.update(status=status)
            self.assertEqual(observe(self.app, self.change, self.deadline), (self.cart, self.order, self.tracking))
            for field, value in (("code", "OTHER"), ("id", "9"), ("merchant_created_at", "2026-08-30T12:00:00Z")):
                previous = self.order[field]
                self.order[field] = value
                with self.assertRaises(HouseholdError):
                    observe(self.app, self.change, self.deadline)
                self.order[field] = previous

    def test_no_navigation_from_an_unverified_or_active_cart(self):
        for field, value in (("ordinary_cart", False), ("ordinary_cart", 1), ("provider", "oda"),
                             ("authenticated", False), ("editing", True), ("count", 2)):
            with self.subTest(field=field), patch.dict(self.cart, {field: value}):
                self.calls.clear()
                with self.assertRaises(HouseholdError):
                    observe(self.app, self.change, self.deadline)
                self.assertEqual(self.calls, ["get_cart"])

    def test_changed_active_order_or_unverified_session_never_releases(self):
        for row, field, value in (
                (self.order, "orderNumber", "8"), (self.order, "code", None), (self.order, "status", "unknown"),
                (self.order, "grossAmount", 42), (self.order, "productQuantityCount", True),
                (self.order, "products", [{"name": "Other", "quantity": 1}]),
                (self.tracking, "order_id", "8"), (self.tracking, "status", "cancelled"),
                (self.order, "observed_at", "2025-01-01T12:00:00Z"), (self.tracking, "observed_at", "bad"),
                (self.cart, "backend_freshness", "unverified"), (self.tracking, "signed_in", False),
                (self.neutral, "editing", True), (self.neutral, "code", "OTHER"), (self.neutral, "editing", 0)):
            with self.subTest(field=field), patch.dict(row, {field: value}):
                with self.assertRaises(HouseholdError):
                    observe(self.app, self.change, self.deadline)

    def test_cart_changed_on_return_or_session_replaced(self):
        def switched(*args, **kwargs):
            self.cart["total"] += 1
            return self.verify(*args, **kwargs)
        self.shop.verify_order_change = switched
        with self.assertRaises(HouseholdError):
            observe(self.app, self.change, self.deadline)
        self.app.browser = object()
        self.calls.clear()
        with self.assertRaises(HouseholdError):
            observe(self.app, self.change, self.deadline)
        self.assertEqual(self.calls, [])

    def test_service_refuses_active_edit_then_reviews_and_closes_only_the_local_journal(self):
        # Run the real read dispatcher with no browser or network implementation.
        shop = self.shop
        shop.call = partial(MenyClient.call, shop)
        shop._order_id = MenyClient._order_id
        shop._locked_operation = Mock(return_value=nullcontext())
        shop._require_login = Mock()
        shop._get_order = Mock(return_value=self.order)
        shop._enter_protected_cart = Mock()
        shop._read_cart = Mock(return_value=self.cart)
        def first_batch(_):
            self.cart["items"][0]["quantity"] = 2
            self.cart.update(count=2, total=70, subtotal=70)
            return deepcopy(self.cart)

        shop._change_cart = Mock(side_effect=first_batch)
        shop.verify_order_change = Mock(return_value={**self.neutral, "editing": True,
                                                      "order_id": self.order_id, "code": self.order["code"]})
        self.cart["ordinary_cart"] = False
        command = {"operation": "cart", "action": "change",
                   "operations": [{"product_id": base.MENY_PRODUCT, "quantity": 1}]}
        self.app.handle(command)
        self.assertEqual(self.store.read()["order_change"]["kind"], "full_order")
        shop._change_cart.side_effect = HouseholdError("lost response")
        with self.assertRaisesRegex(HouseholdError, "lost response"):
            self.app.handle(command)
        interrupted = self.store.read()
        pending = interrupted["pending_cart_change"]
        token = pending["operation_id"]
        review = {"operation": "cart", "action": "review_edit_abort", "order_id": self.order_id,
                  "operation_id": token}
        with self.assertRaises(HouseholdError):
            self.app.handle(review)
        shop._get_order.assert_not_called()
        self.assertEqual(self.store.read(), interrupted)

        self.cart["ordinary_cart"] = True
        shop.verify_order_change.return_value = self.neutral
        preview = self.app.handle(review)
        self.assertTrue(preview["edit_abort_available"])
        self.assertEqual(self.store.read(), interrupted)
        decision = {**review, "action": "accept_edit_abort", "cart_digest": preview["cart_digest"],
                    "edit_review_digest": preview["edit_review_digest"], "owner_authorization": {
                        "source": "explicit_owner_instruction", "reference": "synthetic-choice",
                        "instruction": "End the local edit and keep this observed cart."}}
        app = Application(StateStore(self.store.directory, self.store.config), shop, None)
        with patch.dict(self.cart, ordinary_cart=False), self.assertRaises(HouseholdError):
            app.handle(decision)
        self.assertEqual(self.store.read(), interrupted)
        result = app.handle(decision)
        self.assertEqual(result["dispatch_outcome"], "unknown")
        self.assertFalse(result["retry_allowed"])
        self.assertTrue(result["editing_aborted"])
        self.start = self.store.read()
        self.assertIsNone(self.start.get("order_change"))
        self.assertIsNone(self.start.get("pending_cart_change"))
        self.assertEqual(self.start["cart_change_receipts"][token]["original_operation"], pending)
        reads = shop._read_cart.call_count
        self.assertTrue(app.handle(decision)["idempotent"])
        self.assertEqual(shop._read_cart.call_count, reads)
        self.assertEqual(shop._get_order.call_count, 4)  # Detail and tracking for each successful observation.
        shop.verify_order_change.assert_called_with(None, None, deadline=ANY)
        self.assertEqual(shop._change_cart.call_count, 2)


if __name__ == "__main__":
    unittest.main()

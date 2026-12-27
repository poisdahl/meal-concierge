"""Owner-directed local exit from an order edit with an uncertain cart write."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_meal_concierge_acceptance as groceries
import test_meal_concierge_mathem as mathem
from core import HouseholdError, StateStore
from service import Application


OWNER = {"source": "explicit_owner_instruction", "reference": "synthetic-message",
         "instruction": "Keep the current cart and abandon this local edit without retrying the change."}


class EditAbortTests(unittest.TestCase):
    def restart(self):
        self.app = Application(StateStore(self.store.directory, self.store.config), self.shop, self.browser)

    def begin(self, provider, *, delivery_only=False):
        topup = groceries.GroceryTopupTests()
        self.addCleanup(topup.doCleanups)
        if provider == "meny":
            self.store, self.shop, _, self.app, product = topup.household("meny")
            self.browser = self.shop
            self.order_id = "99990001"
            self.shop.orders = [{"orderNumber": self.order_id, "status": "confirmed", "code": "TEST-CODE-1"}]
        elif provider == "oda":
            self.store, self.shop, self.browser, self.app, product = topup.household()
            topup.order(self.shop)
            self.order_id = "topup-order"
        else:
            case = mathem.MathemGuardedCheckoutTests()
            case.setUp()
            self.addCleanup(case.doCleanups)
            self.store, self.shop, self.browser, self.app = case.store, case.shop, case.browser, case.app
            self.shop.orders.append(case.order())
            self.order_id, product = "123456", "4694"
        if provider != "meny":
            self.shop.cart = {"items": [], "count": 0, "subtotal": 0, "deliveryAddress": self.browser.receipt_address}
        self.orders = deepcopy(self.shop.orders)
        opened = self.app.handle({"operation": "orders", "action": "change_begin", "order_id": self.order_id,
                                  "delivery_only": delivery_only})
        self.assertTrue(opened["editing"])
        return topup, product

    def interrupt(self, provider="oda", *, applied=False, minimum=4, prior_addition=False):
        topup, product = self.begin(provider)
        if prior_addition:
            self.assertTrue(topup.ensure(self.app, product, 3)["ensured"])
            self.assertEqual(self.store.read()["order_change"]["kind"], "addition")
        original = self.shop.call
        self.writes = []

        def interrupt_write(tool, args, **kwargs):
            if tool == "manipulate_cart":
                self.writes.append(deepcopy(args))
                if applied:
                    original(tool, args, **kwargs)
                    raise HouseholdError("synthetic response lost after write")
                raise HouseholdError("retailer rejected the operation")
            return original(tool, args, **kwargs)

        with patch.object(self.shop, "call", side_effect=interrupt_write), self.assertRaises(HouseholdError) as failure:
            topup.ensure(self.app, product, minimum)
        self.assertTrue(failure.exception.outcome_unknown)
        self.assertEqual(len(self.writes), 1)
        self.cart = deepcopy(self.shop.cart)
        self.pending = self.store.read()["pending_cart_change"]
        self.assertEqual(self.pending["order_change"], self.store.read()["order_change"])
        self.assertFalse(self.pending.get("dispatch_finished"))
        self.quantities = self.pending["expected" if applied else "before"]
        self.assertEqual(self.app._observed_cart_lines(self.cart)[0], self.quantities)
        self.token = self.pending["operation_id"]
        self.request = {"operation": "cart", "action": "review_edit_abort",
                        "order_id": self.order_id, "operation_id": self.token}

        def read_only(tool, args, **kwargs):
            self.assertIn(tool, {"get_cart", "get_delivery_addresses", "get_order", "order_tracking"})
            return original(tool, args, **kwargs)

        self.shop.call = Mock(side_effect=read_only)
        self.browser.abort_order_change = Mock(side_effect=AssertionError("unexpected provider abort"))
        self.browser.read_order_binding = Mock(wraps=self.browser.read_order_binding)
        self.restart()

    def review(self, **options):
        before = self.store.read()
        result = self.app.handle({**self.request, **options})
        self.assertTrue(result["edit_abort_available"])
        self.assertEqual(result["cart_digest"], self.app._cart_digest(self.quantities))
        self.assertRegex(result["edit_review_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.store.read(), before)
        self.assertIn("get_cart", [call.args[0] for call in self.shop.call.call_args_list])
        self.assert_no_writes()
        self.shop.call.reset_mock()
        self.browser.read_order_binding.reset_mock()
        return {**self.request, "action": "accept_edit_abort", "cart_digest": result["cart_digest"],
                "edit_review_digest": result["edit_review_digest"], "owner_authorization": deepcopy(OWNER)}

    def assert_no_writes(self):
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.shop.orders, self.orders)
        self.assertEqual(self.browser.checkout_clicks, 0)
        self.assertEqual(self.browser.cancel_clicks, 0)
        self.browser.abort_order_change.assert_not_called()

    def assert_held(self, request):
        before = self.store.read()
        try:
            result = self.app.handle(request)
        except HouseholdError:
            pass
        else:
            self.assertFalse(result.get("editing_aborted"))
            self.assertFalse(result.get("edit_abort_available"))
            self.assertFalse(result.get("retry_allowed"))
        self.assertEqual(self.store.read(), before)
        self.assertIsNotNone(before["order_change"])
        self.assertIsNotNone(before["pending_cart_change"])
        self.assertNotIn(self.token, before.get("cart_change_receipts", {}))
        self.assert_no_writes()

    def test_delivery_only_prevents_cart_writes_even_before_window_selection(self):
        for provider in ("oda", "mathem", "meny"):
            with self.subTest(provider=provider):
                _, product = self.begin(provider, delivery_only=True)
                self.restart()
                before = self.store.read()
                self.assertTrue(before["order_change"]["delivery_only"])
                self.assertFalse(before["order_change"].get("requested_delivery"))
                self.app.handle({"operation": "cart", "action": "get"})
                with patch.object(self.shop, "call", wraps=self.shop.call) as calls:
                    for request in ({"action": "change", "operations": [{"product_id": product, "quantity": 1}]},
                                    {"action": "ensure", "requirements": [
                                        {"product_id": product, "product_name": "Synthetic", "quantity": 4}]}):
                        with self.assertRaisesRegex(HouseholdError, "delivery-only"):
                            self.app.handle({"operation": "cart", **request})
                    self.assertNotIn("manipulate_cart", [call.args[0] for call in calls.call_args_list])
                self.assertEqual(self.store.read(), before)

    def test_unchanged_rejection_and_lost_response_keep_the_physical_cart_and_archive_uncertainty(self):
        for provider in ("oda", "mathem"):
            for applied in (False, True):
                with self.subTest(provider=provider, applied=applied):
                    self.interrupt(provider, applied=applied)
                    approval = self.review()
                    self.restart()
                    before = self.store.read()
                    result = self.app.handle(approval)
                    self.assertTrue(result["editing_aborted"])
                    self.assertTrue(result["cart_retained"])
                    self.assertIs(result["retry_allowed"], False)
                    self.assertEqual(self.shop.cart, self.cart)
                    self.assertIn("get_cart", [call.args[0] for call in self.shop.call.call_args_list])
                    self.assert_no_writes()
                    self.restart()
                    after = self.store.read()
                    self.assertIsNone(after.get("pending_cart_change"))
                    self.assertIsNone(after.get("order_change"))
                    receipt = after["cart_change_receipts"][self.token]
                    self.assertEqual(receipt["original_operation"], self.pending)
                    self.assertEqual(receipt["dispatch_outcome"], "unknown")
                    for key in ("menu", "cart_plan", "pending_checkout", "protected_results", "order_snapshots",
                                "recurring_fulfilled", "recipe_usage"):
                        self.assertEqual(after.get(key), before.get(key))
                    self.shop.call.reset_mock()
                    self.browser.read_order_binding.reset_mock()
                    replay = self.app.handle(approval)
                    self.assertTrue(replay["editing_aborted"])
                    self.assertIs(replay["retry_allowed"], False)
                    self.assertEqual(self.store.read(), after)
                    self.shop.call.assert_not_called()
                    self.browser.read_order_binding.assert_not_called()
                    self.assert_no_writes()

    def test_agent_review_preserves_the_required_digests(self):
        self.interrupt(applied=True)
        for view in ({}, {"response_view": "agent"}):
            action = self.app.handle({"operation": "status", **view})["workflow"]["next_action"]
            self.assertTrue(action["ready_to_call"])
            self.assertEqual({"operation": action["operation"], **action["arguments"]}, self.request)
        approval = self.review(response_view="agent")
        self.app.handle(approval)
        self.restart()
        cart = self.app.handle({"operation": "cart", "action": "get"})
        self.assertFalse(cart.get("cart_write_pending"))
        self.assertEqual(self.app._observed_cart_lines(cart.get("cart", cart))[0], self.quantities)
        self.assert_no_writes()

    def test_wrong_store_currency_uncertain_tracking_and_conflicting_lines_hold(self):
        self.interrupt(applied=True)
        read = self.shop.call.side_effect
        for target, fields in (("get_cart", {"provider": "meny"}), ("get_order", {"provider": "mathem"}),
                               ("get_cart", {"currency": "EUR"}), ("get_cart", {"signed_in": False}),
                               ("get_cart", {"groups": [], "count": 0}),
                               ("get_cart", {"items": [{**self.cart["items"][0], "productId": 11}]}),
                               ("order_tracking", {"status": " Unknown "})):
            with self.subTest(target=target, fields=fields):
                def conflict(tool, args, **kwargs):
                    result = read(tool, args, **kwargs)
                    return {**result, **fields} if tool == target else result

                self.shop.call.side_effect = conflict
                self.assert_held(self.request)

    def test_native_adapter_and_completed_write_keep_their_own_recovery(self):
        self.interrupt()
        with patch.object(self.shop, "validate_cart_reconciliation", create=True):
            self.assert_held(self.request)
        with self.store.locked() as state:
            state["pending_cart_change"]["dispatch_finished"] = True
        self.assert_held(self.request)

    def test_a_readable_delivered_order_can_still_be_reviewed_for_local_abort(self):
        for provider in ("oda", "mathem"):
            with self.subTest(provider=provider):
                self.interrupt(provider)
                self.shop.tracking = "delivered"
                self.review()

    def test_refusal_of_a_second_addition_preserves_the_first_staged_goods(self):
        for provider in ("oda", "mathem"):
            with self.subTest(provider=provider):
                self.interrupt(provider, prior_addition=True)
                self.assertTrue(self.pending["before"])
                self.assertEqual(self.pending["before"], self.pending["order_change"]["expected_cart_quantities"])
                approval = self.review()
                self.restart()
                result = self.app.handle(approval)
                self.assertTrue(result["editing_aborted"])
                self.assertTrue(result["cart_retained"])
                self.assertEqual(self.cart, self.shop.cart)
                receipt = self.store.read()["cart_change_receipts"][self.token]
                self.assertEqual(receipt["original_operation"], self.pending)
                self.assertEqual(receipt["dispatch_outcome"], "unknown")
                self.assert_no_writes()

    def test_rejected_delta_cannot_be_accepted_as_an_ordinary_cart_or_silently_aborted(self):
        self.interrupt()
        self.assert_held({"operation": "cart", "action": "accept_current", "operation_id": self.token,
                          "cart_digest": self.app._cart_digest(self.quantities)})
        self.assert_held({"operation": "orders", "action": "change_abort", "order_id": self.order_id,
                          "retain_cart": True})
        self.assert_held({"operation": "checkout", "action": "prepare"})
        self.assert_held({"operation": "cart", "action": "change", "operations": [{"product_id": 10, "quantity": 1}]})

    def test_approval_requires_both_review_digests_and_the_original_edit_and_instruction(self):
        self.interrupt()
        self.assert_held({**self.request, "order_id": "wrong"})
        self.assert_held({**self.request, "operation_id": "wrong"})
        approval = self.review()
        for field in ("operation_id", "order_id", "cart_digest", "edit_review_digest", "owner_authorization"):
            with self.subTest(missing=field):
                self.assert_held({k: v for k, v in approval.items() if k != field})
        for change in ({"operation_id": "wrong"}, {"order_id": "wrong"}, {"cart_digest": "0" * 64},
                       {"edit_review_digest": "0" * 64}, {"owner_authorization": {**OWNER, "source": "standing"}},
                       {"owner_authorization": {**OWNER, "instruction": " "}}):
            with self.subTest(change=change):
                self.assert_held({**approval, **change})

    def test_fresh_quantities_and_complete_cart_are_required_even_after_restart(self):
        # One staged unit makes defaulting a missing quantity to one particularly risky.
        self.interrupt("mathem", applied=True, minimum=2)
        self.assertEqual(self.quantities, {"4694": 1})
        approval = self.review()
        self.restart()
        for items in ([], [{k: v for k, v in self.cart["items"][0].items() if k != "quantity"}]):
            with self.subTest(empty=not items):
                self.shop.cart = {**self.cart, "items": items, "count": len(items)}
                self.assert_held(approval)

    def test_original_account_must_be_verified_on_review_and_acceptance(self):
        for provider in ("oda", "mathem"):
            with self.subTest(provider=provider):
                self.interrupt(provider)
                approval = self.review()
                self.browser.read_order_binding.side_effect = HouseholdError("original order account changed")
                self.assert_held(self.request)
                self.assert_held(approval)

    def test_conflicting_address_fields_cannot_be_overridden_by_the_browser_binding(self):
        for provider in ("oda", "mathem"):
            self.interrupt(provider)
            approval = self.review()
            read = self.shop.call.side_effect
            address = self.browser.receipt_address
            for target in ("get_cart", "get_order", "order_tracking"):
                for fields in ({"deliveryAddressId": 8}, {"deliveryAddress": {"id": 8, "address": address}},
                               {"delivery_address": {"id": 8, "display": address}},
                               {"deliveryAddress": "Different address"}):
                    with self.subTest(provider=provider, target=target, fields=fields):
                        def conflict(tool, args, **kwargs):
                            result = read(tool, args, **kwargs)
                            return {**result, **fields} if tool == target else result

                        self.shop.call.side_effect = conflict
                        self.assert_held(self.request)
                        self.assert_held(approval)

    def test_drift_in_the_local_order_edit_invalidates_the_earlier_review(self):
        self.interrupt()
        approval = self.review()
        with self.store.locked() as state:
            state["order_change"]["started_at"] = "2026-09-02T12:30:00+00:00"
        self.assert_held(self.request)
        self.assert_held(approval)

    def test_an_approval_cannot_move_to_a_replaced_edit_with_the_same_order_and_cart(self):
        self.interrupt()
        approval = self.review()
        with self.store.locked() as state:
            state["order_change"]["started_at"] = "2026-09-02T12:30:00+00:00"
            state["pending_cart_change"]["order_change"] = deepcopy(state["order_change"])
        self.assert_held(approval)

    def test_an_edit_changed_during_the_final_read_cannot_be_overwritten(self):
        self.interrupt()
        approval = self.review()
        read = self.shop.call.side_effect
        changed = []

        def concurrent_change(tool, args, **kwargs):
            result = read(tool, args, **kwargs)
            if tool == "get_cart" and not changed:
                with self.store.locked() as state:
                    state["order_change"]["started_at"] = "2026-09-02T12:30:00+00:00"
                changed.append(self.store.read())
            return result

        self.shop.call.side_effect = concurrent_change
        with self.assertRaises(HouseholdError):
            self.app.handle(approval)
        self.assertEqual(changed, [self.store.read()])
        self.assert_no_writes()

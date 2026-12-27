"""Local closure preserves uncertainty and the original checkout's replay keys."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_oda_checkout_identity as identity
import test_meal_concierge_acceptance as groceries
from core import HouseholdError
from retail_order_evidence import prior_ids


REVIEW = "review_unattributed_closure"
CLOSE = "close_unattributed"
SUBMIT = {"operation": "checkout", "action": "submit", "idempotency_key": "original-submit"}
OWNER = {"source": "explicit_owner_instruction", "reference": "synthetic-message",
         "instruction": "Close this local checkout without assigning either order."}


class UnattributedClosureTests(unittest.TestCase):
    def delivered(self, terminal="ACCEPTED", *, keyed=False):
        flow = identity.OdaCheckoutIdentityTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        if keyed:
            flow.app.confirmation_policy = "standing"
            sent = flow.app.handle(SUBMIT)
            self.assertTrue(sent["payment_request_sent"])
            flow.token = sent["confirmation_id"]
        else:
            flow.submit(None)
        self.flow = flow
        flow.shop.orders.append({**deepcopy(flow.shop.orders[0]), "order_number": "other"})
        flow.shop.tracking = "delivered"
        flow.browser.checkout_vipps_order_id = Mock(return_value=None)
        flow.browser.checkout_vipps_request_state = Mock(return_value={
            "status": "sent" if terminal == "ACCEPTED" else "expired", "terminal_status": terminal})
        self.restart()
        held = flow.checkout()
        self.assertFalse(held["confirmed"])
        self.assertTrue(flow.app.store.read()["pending_checkout"]["candidate_binding_ambiguous"])
        flow.shop.calls.clear()
        flow.browser.checkout_vipps_request_state.reset_mock()
        return flow

    def restart(self):
        self.flow.restart()
        self.flow.app._now = lambda: identity.oda.ODA_FIXTURE_NOW + timedelta(days=3)

    def review(self):
        flow = self.flow
        before = flow.app.store.read()
        result = flow.checkout(REVIEW)
        self.assertTrue(result["closure_available"])
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["excluded_count"], 0)
        self.assertEqual(flow.app.store.read(), before)
        self.assertEqual(flow.browser.checkout_clicks, 1)
        return {"expected_checkout_digest": result["expected_checkout_digest"],
                "closure_review_digest": result["closure_review_digest"],
                "owner_authorization": deepcopy(OWNER)}

    def assert_closed(self, result):
        self.assertTrue(result["closed_unattributed"])
        self.assertIs(result["confirmed"], False)
        self.assertIs(result["retry_allowed"], False)
        self.assertEqual(result["payment_outcome"], "unknown")
        self.assertNotIn("order_id", result)
        self.assertFalse(result.get("recovery_preparation_available"))

    def test_close_rechecks_both_orders_and_preserves_the_unattributed_journal(self):
        for terminal in ("ACCEPTED", "TIMEOUT"):
            with self.subTest(terminal=terminal):
                flow = self.delivered(terminal)
                before = flow.app.store.read()
                order_reads = [("get_orders", {"page": 1, "size": 20})]
                for order in ("new-order", "other"):
                    order_reads.extend((tool, {"order_number": order}) for tool in ("get_order", "order_tracking"))
                with patch.object(flow.browser, "read_order_binding", wraps=flow.browser.read_order_binding) as binding:
                    request = self.review()
                    self.assertCountEqual(flow.shop.calls, order_reads)
                    flow.shop.calls.clear()
                    self.restart()
                    result = flow.checkout(CLOSE, **request)
                    self.assert_closed(result)
                    self.assertCountEqual(flow.shop.calls, order_reads)
                    self.assertCountEqual([call.args[0] for call in binding.call_args_list],
                                          ["new-order", "other"] * 2)
                self.assertGreaterEqual(flow.browser.checkout_vipps_request_state.call_count, 2)
                self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))
                after = flow.app.store.read()
                self.assertIsNone(after["pending_checkout"])
                changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
                self.assertEqual(changed, {"pending_checkout", "protected_results", "last_checkout_confirmation_id"})
                record = after["protected_results"][flow.token]
                self.assertIsNone(record["target_id"])
                self.assertEqual(record["unattributed_attempt"], before["pending_checkout"])
                self.assertEqual(set(record["closure_evidence"]["orders"]), {"new-order", "other"})
                self.assertEqual(record["closure_evidence"]["terminal_status"], terminal)
                for key, value in request.items():
                    self.assertEqual(record[key], value)
                self.assertEqual(prior_ids(after, {}), {"new-order", "other"})
                self.assertEqual(record["result"], result)

    def test_restart_replays_original_and_owner_operations_without_reads_or_writes(self):
        flow = self.delivered(keyed=True)
        request = self.review()
        result = flow.checkout(CLOSE, **request)
        self.restart()
        saved = flow.app.store.read()
        self.assertEqual(saved["protected_requests"]["checkout:original-submit"]["result"], result)
        flow.shop.calls.clear()
        flow.browser.checkout_vipps_request_state.reset_mock()
        flow.browser.checkout_vipps_order_id.reset_mock()
        for replay in (flow.checkout(CLOSE, **request), flow.checkout("confirm"), flow.checkout(),
                       flow.app.handle(SUBMIT)):
            self.assertEqual(replay, {**result, "idempotent": True})
        for change in ({"owner_authorization": {**OWNER, "reference": "different"}},
                       {"closure_review_digest": "a" * 64}, {"expected_checkout_digest": "b" * 64}):
            with self.assertRaises(HouseholdError):
                flow.checkout(CLOSE, **{**request, **change})
        self.assertEqual(flow.app.store.read(), saved)
        self.assertEqual(flow.shop.calls, [])
        flow.browser.checkout_vipps_request_state.assert_not_called()
        flow.browser.checkout_vipps_order_id.assert_not_called()
        self.assertEqual(flow.browser.checkout_clicks, 1)

    def addition(self, *, staged=False, minimum=3):
        flow = self.delivered()
        self.assert_closed(flow.checkout(CLOSE, **self.review()))
        self.restart()
        app, shop = flow.app, flow.shop
        app.handle({"operation": "setup", "action": "apply", "keep_current": False,
                    "changes": {"checkout_payment": {"method": "saved_card"}}})
        prior = deepcopy(shop.orders)
        topup = groceries.GroceryTopupTests()
        topup.order(shop)
        shop.orders[0].update(deliveryDate="2026-09-12", deliverySlotDisplay="Lør 12. sep 09:00 - 12:00")
        shop.orders.extend(prior)
        shop.cart.update(items=[], count=0, subtotal=0)
        shop.call("select_delivery_slot", {"delivery_slot_id": 77})
        original = shop.call

        def tracking(tool, args, **kwargs):
            response = original(tool, args, **kwargs)
            if tool == "order_tracking" and args["order_number"] == "topup-order":
                response["status"] = "paid_and_modifiable"
            return response

        shop.call = tracking
        begin = {"operation": "orders", "action": "change_begin", "order_id": "topup-order"}
        if staged:
            topup.ensure(app, "10", minimum - 2)
            begin["cart_digest"] = app.handle(begin)["cart_digest"]
        self.assertTrue(app.handle(begin)["editing"])
        if not staged:
            # Two units already ordered. The closed basket contained one.
            topup.ensure(app, "10", minimum)
        self.assertEqual(app.store.read()["order_change"].get("kind"), None if staged else "addition")
        return flow

    def test_identical_addition_is_held_even_with_standing_authority_or_a_staged_cart(self):
        for staged in (True, False):
            with self.subTest(staged=staged):
                flow = self.addition(staged=staged)
                app = flow.app
                app.confirmation_policy = "standing"
                for request in ({"action": "prepare"}, {"action": "submit", "idempotency_key": "addition"}):
                    with self.assertRaisesRegex(HouseholdError, "basket matches an unattributed"):
                        app.handle({"operation": "checkout", **request})
                    state = app.store.read()
                    self.assertIsNone(state.get("pending_checkout"))
                    self.assertNotIn("checkout:addition", state.get("protected_requests", {}))
                    self.assertEqual(state["order_change"]["status"], "editing")
                    self.assertEqual(flow.browser.checkout_clicks, 1)

    def test_different_addition_is_not_a_repeat(self):
        flow = self.addition(minimum=4)
        flow.app.confirmation_policy = "standing"
        result = flow.app.handle({"operation": "checkout", "action": "submit", "idempotency_key": "addition"})
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["changed_existing_order"])
        self.assertEqual(flow.browser.checkout_clicks, 2)

    def test_addition_rechecks_the_closure_history_at_save_and_confirmation(self):
        for at_save in (True, False):
            with self.subTest(at_save=at_save):
                flow = self.addition()
                app = flow.app
                with app.store.locked() as state:
                    receipt = state["protected_results"].pop(flow.token)

                def restore():
                    with app.store.locked() as state:
                        state["protected_results"][flow.token] = receipt

                prepare = {"operation": "checkout", "action": "prepare"}
                if at_save:
                    assess = app._checkout_dietary

                    def late_observation(*args, **kwargs):
                        result = assess(*args, **kwargs)
                        restore()
                        return result

                    with patch.object(app, "_checkout_dietary", side_effect=late_observation):
                        with self.assertRaisesRegex(HouseholdError, "basket matches an unattributed"):
                            app.handle(prepare)
                    self.assertIsNone(app.store.read().get("pending_checkout"))
                else:
                    token = app.handle(prepare)["confirmation_id"]
                    restore()
                    self.restart()
                    with self.assertRaisesRegex(HouseholdError, "basket matches an unattributed"):
                        flow.app.handle({"operation": "checkout", "action": "confirm", "confirmation_id": token,
                                         "repeat_purchase_approved": True})
                    self.assertEqual(flow.app.store.read()["pending_checkout"]["status"], "awaiting_confirmation")
                self.assertEqual(flow.browser.checkout_clicks, 1)

    def test_only_exact_interactive_evidence_and_owner_instruction_can_close(self):
        flow = self.delivered()
        request = self.review()
        before = flow.app.store.read()
        invalid = [{key: value for key, value in request.items() if key != missing} for missing in request]
        invalid.extend({**request, "owner_authorization": invalid_owner} for invalid_owner in (
            None, {}, {**OWNER, "source": "standing"}, {**OWNER, "reference": " "},
            {**OWNER, "instruction": ""}, {**OWNER, "unexpected": True}))
        invalid.extend({**request, **extra} for extra in (
            {"expected_checkout_digest": True}, {"closure_review_digest": "short"},
            {"order_id": "new-order"}, {"repeat_purchase_approved": True},
            {"weekly": True}, {"idempotency_key": "another"}))
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(HouseholdError):
                flow.checkout(CLOSE, **fields)
        for fields in ({"order_id": "other"}, {"owner_authorization": OWNER}, request):
            with self.assertRaises(HouseholdError):
                flow.checkout(REVIEW, **fields)
        with self.assertRaises(HouseholdError):
            flow.app.handle({"operation": "checkout", "action": CLOSE, "confirmation_id": "other", **request})
        self.assertEqual(flow.app.store.read(), before)
        self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))

    def test_changed_journal_or_changed_receipt_cannot_use_an_earlier_review(self):
        flow = self.delivered()
        request = self.review()
        before = flow.app.store.read()
        flow.shop.tracking = "shipped"
        with self.assertRaises(HouseholdError):
            flow.checkout(CLOSE, **request)
        self.assertEqual(flow.app.store.read(), before)
        flow.shop.tracking = "delivered"
        with flow.app.store.locked() as state:
            state["pending_checkout"]["expires_at"] = "2026-09-03T13:32:00+00:00"
        changed = flow.app.store.read()
        self.assertNotEqual(changed, before)
        with self.assertRaises(HouseholdError):
            flow.checkout(CLOSE, **request)
        self.assertEqual(flow.app.store.read(), changed)
        self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))

    def test_concurrent_journal_change_during_final_read_cannot_be_overwritten(self):
        flow = self.delivered()
        request = self.review()
        original = flow.shop.call
        changed = []

        def observe(tool, arguments, **kwargs):
            result = original(tool, arguments, **kwargs)
            if tool == "order_tracking" and not changed:
                with flow.app.store.locked() as state:
                    state["pending_checkout"]["closure_history"]["incomplete"] = True
                changed.append(flow.app.store.read())
            return result

        with patch.object(flow.shop, "call", side_effect=observe), self.assertRaises(HouseholdError):
            flow.checkout(CLOSE, **request)
        self.assertEqual(changed, [flow.app.store.read()])
        self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))

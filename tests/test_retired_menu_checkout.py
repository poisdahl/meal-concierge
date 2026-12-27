"""A retired Oda checkout guards its frozen menu without marking it ordered."""
from copy import deepcopy
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_meal_concierge as base
from checkout_retirement import matching_retired_orders, retired_menu_order_id


class DeliveredMenuCheckout(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("service.now", return_value=base.ODA_FIXTURE_NOW))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store, self.shop, self.browser, self.app, product = base.CartPlanTests.app(directory, "oda")
        self.app.confirmation_policy = "standing"
        original = self.browser.review_checkout

        def review(*args, **kwargs):
            return {**original(*args, **kwargs), "account_reference_digest": hashlib.sha256(b"7").hexdigest()}

        self.browser.review_checkout = review
        with self.store.locked() as state:
            state["checkout_payment"] = {"method": "vipps"}
        base.CartPlanTests.sync(self.app, product, quantity=1)
        self.submit = {"operation": "checkout", "action": "submit", "idempotency_key": "original"}
        first = self.app.handle(self.submit)
        if first.get("cart_reconciliation_required"):
            self.app.handle({"operation": "cart", "action": "reconcile", "decision": "keep_current",
                             "menu_ref": self.app._cart_menu_ref(self.store.read()["menu"]),
                             "cart_digest": first["cart_plan"]["cart_digest"]})
            first = self.app.handle(self.submit)
        self.assertTrue(first["awaiting_user_payment"])
        self.assertEqual(self.browser.checkout_clicks, 1)
        self.token = first["confirmation_id"]
        self.shop.tracking = "delivered"


class UnattributedMenuCheckoutTests(DeliveredMenuCheckout):
    def setUp(self):
        super().setUp()
        self.shop.orders.append({**deepcopy(self.shop.orders[0]), "order_number": "other"})
        self.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "sent", "terminal_status": "ACCEPTED"}
        checkout = {"operation": "checkout", "confirmation_id": self.token}
        held = self.app.handle({**checkout, "action": "reconcile"})
        self.assertFalse(held["confirmed"])
        self.assertEqual(held["next_action"]["action"], "review_unattributed_closure")
        before = self.store.read()
        review = self.app.handle({**checkout, "action": "review_unattributed_closure", "response_view": "agent"})
        closed = self.app.handle({
            **checkout, "action": "close_unattributed", "expected_checkout_digest": review["expected_checkout_digest"],
            "closure_review_digest": review["closure_review_digest"],
            "owner_authorization": {"source": "explicit_owner_instruction", "reference": "fixture",
                                    "instruction": "Close locally without identifying a purchase."}})
        self.assertTrue(closed["closed_unattributed"])
        self.app = base.Application(self.store, self.shop, self.browser)
        self.app.confirmation_policy = "standing"
        after = self.store.read()
        for key in ("menu", "cart_plan", "order_snapshots", "recipe_usage", "recurring_fulfilled",
                    "checkout_notices", "occurrences", "email_jobs"):
            self.assertEqual(before.get(key), after.get(key), key)
        self.assertEqual(after["version"], 18)
        self.shop.calls.clear()

    def test_status_and_replays_do_not_confirm_or_offer_the_menu_again(self):
        workflow = self.app.handle({"operation": "status"})["workflow"]
        self.assertEqual(workflow["checkout_status"], "closed_unattributed")
        self.assertFalse(workflow["settled"]["order_confirmed"])
        self.assertEqual(workflow["next_action"]["arguments"], {"action": "get"})
        self.assertEqual(workflow["next_action"]["operation"], "menu")
        self.assertTrue(self.app.handle(self.submit)["closed_unattributed"])
        for fields in ({}, {"weekly": True}):
            with self.assertRaisesRegex(base.HouseholdError, "unattributed"):
                self.app.handle({**self.submit, **fields, "idempotency_key": "second"})
        self.assertEqual(self.shop.calls, [])
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_cart_only_and_scheduled_replays_cannot_bypass_the_frozen_goods(self):
        with self.assertRaisesRegex(base.HouseholdError, "basket"):
            self.app.handle({**self.submit, "cart_only": True, "idempotency_key": "another"})
        with self.store.locked() as state:
            state["menu"] = None
            state["cart_plan"] = None
        self.app.handle({"operation": "schedule", "action": "update",
                         "changes": {"enabled": True, "delivery": {"weekday": "Saturday"}, "auto_checkout": True}})
        self.app.handle({"operation": "schedule", "action": "set_cron_job", "cron_job_id": "fixture"})
        with self.assertRaisesRegex(base.HouseholdError, "basket"):
            self.app.handle({"operation": "checkout", "action": "auto", "occurrence": "2026-W36"})
        self.assertFalse(any(name == "select_delivery_slot" for name, _ in self.shop.calls))
        self.assertEqual(self.browser.checkout_clicks, 1)


class RetiredMenuCheckoutTests(DeliveredMenuCheckout):
    def setUp(self):
        super().setUp()
        self.shop.orders[0]["grossAmount"] = 34.0
        review = self.app.handle({"operation": "checkout", "action": "review_retirement",
                                  "confirmation_id": self.token})
        self.retire = {"operation": "checkout", "action": "retire_attempt",
                       **{key: review[key] for key in ("confirmation_id", "order_id",
                              "expected_checkout_digest", "retirement_review_digest")},
                       "owner_authorization": {"source": "explicit_owner_instruction", "reference": "fixture",
                                               "instruction": "Retire this local checkout."}}
        self.assertTrue(self.app.handle(self.retire)["retired_locally"])
        self.app = base.Application(self.store, self.shop, self.browser)
        self.app.confirmation_policy = "standing"
        self.before = self.store.read()
        self.assertEqual(self.before["menu"]["phase"], "draft")
        self.assertFalse(self.before["order_snapshots"])

    def test_retired_menu_blocks_fresh_checkout_and_preserves_replays(self):
        self.shop.calls.clear()
        for request in ({"operation": "checkout", "action": "prepare"},
                        {**self.submit, "idempotency_key": "another"},
                        {**self.submit, "weekly": True, "idempotency_key": "weekly"}):
            with self.subTest(request=request), self.assertRaisesRegex(base.HouseholdError, "retired Oda"):
                self.app.handle(request)
        for request in (self.submit, self.retire, {"operation": "checkout", "action": "confirm",
                                                  "confirmation_id": self.token}):
            replay = self.app.handle(request)
            self.assertTrue(replay["idempotent"])
            self.assertTrue(replay["retired_locally"])
            self.assertFalse(replay["confirmed"])
        self.assertEqual(self.shop.calls, [])
        self.assertEqual(self.browser.checkout_clicks, 1)
        self.assertEqual(self.store.read(), self.before)

    def test_status_points_to_receipt_without_claiming_purchase(self):
        workflow = self.app.handle({"operation": "status"})["workflow"]
        self.assertEqual(workflow["checkout_status"], "retired_locally")
        self.assertEqual(workflow["next_action"]["operation"], "orders")
        self.assertEqual(workflow["next_action"]["arguments"], {"action": "get", "order_id": self.retire["order_id"]})
        self.assertFalse(workflow["settled"]["order_confirmed"])

    def test_existing_preview_cannot_be_confirmed_or_rebound_to_a_new_key(self):
        with self.store.locked() as state:
            preview = deepcopy(state["protected_results"][self.token]["retired_attempt"])
            preview.update(status="awaiting_confirmation", confirmation_id="stale-preview")
            state["pending_checkout"] = preview
        before = self.store.read()
        for request in ({"operation": "checkout", "action": "confirm", "confirmation_id": "stale-preview"},
                        {**self.submit, "idempotency_key": "another"}):
            with self.assertRaisesRegex(base.HouseholdError, "retired Oda"):
                self.app.handle(request)
        self.assertEqual(self.store.read(), before)
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_retirement_observed_during_dispatch_stops_before_the_click(self):
        with self.store.locked() as state:
            archived = state["protected_results"].pop(self.token)
        fresh = self.app.handle({"operation": "checkout", "action": "prepare"})
        original = self.browser.submit_checkout

        def submit(*args, **kwargs):
            with self.store.locked() as state:
                state["protected_results"][self.token] = archived
            return original(*args, **kwargs)

        with patch.object(self.browser, "submit_checkout", side_effect=submit):
            with self.assertRaisesRegex(base.CheckoutPreconditionError, "retired Oda"):
                self.app.handle({"operation": "checkout", "action": "confirm",
                                 "confirmation_id": fresh["confirmation_id"]})
        self.assertEqual(self.browser.checkout_clicks, 1)
        self.assertEqual(self.store.read()["protected_results"][self.token], archived)

    def assert_repeat_review(self, review):
        self.assertTrue(review["confirmation_required"])
        self.assertEqual(review["summary"]["retired_order_ids"], [self.retire["order_id"]])
        self.assertIn("repeat_purchase_approved=true", review["next"])
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_revised_draft_still_blocked_but_new_week_can_review_identical_goods(self):
        with self.store.locked() as state:
            state["menu"].update(revision=2, digest="b" * 64)
        with self.assertRaisesRegex(base.HouseholdError, "retired Oda"):
            self.app.handle({**self.submit, "idempotency_key": "revised"})
        with self.store.locked() as state:
            state["menu"].update(menu_id="new-week", week="2026-W37", revision=1, digest="c" * 64)
            state["cart_plan"] = None
        base.CartPlanTests.sync(self.app, "10", quantity=1)
        fresh = self.app.handle({"operation": "checkout", "action": "prepare"})
        if fresh.get("cart_reconciliation_required"):
            self.app.handle({"operation": "cart", "action": "reconcile", "decision": "keep_current",
                             "menu_ref": self.app._cart_menu_ref(self.store.read()["menu"]),
                             "cart_digest": fresh["cart_plan"]["cart_digest"]})
            fresh = self.app.handle({"operation": "checkout", "action": "prepare"})
        self.assertEqual(fresh["summary"]["menu_attribution"], "menu_bound")
        self.assertEqual(self.store.read()["pending_checkout"]["menu"]["menu_id"], "new-week")
        self.assert_repeat_review(fresh)

    def test_cart_only_purchase_does_not_rebind_draft(self):
        fresh = self.app.handle({"operation": "checkout", "action": "prepare", "cart_only": True})
        self.assert_repeat_review(fresh)
        self.assertEqual(fresh["summary"]["menu_attribution"], "cart_only")
        self.assertIsNone(self.store.read()["pending_checkout"]["menu"])
        self.assertEqual(self.store.read()["menu"], self.before["menu"])

    def test_cart_only_repeat_requires_explicit_approval_on_one_matching_confirmation(self):
        request = {**self.submit, "idempotency_key": "repeat", "cart_only": True}
        review = self.app.handle(request)
        self.assertFalse(review["confirmed"])
        self.assert_repeat_review(review)
        token = review["confirmation_id"]
        self.assertNotEqual(token, self.token)
        confirm = {"operation": "checkout", "action": "confirm", "confirmation_id": token}
        for retry in (request, {**request, "idempotency_key": "alternate"}, confirm):
            with self.subTest(retry=retry):
                waiting = self.app.handle(retry)
                self.assertFalse(waiting["confirmed"])
                self.assertEqual(waiting["confirmation_id"], token)
                self.assert_repeat_review(waiting)
        approved = {**confirm, "repeat_purchase_approved": True}
        for invalid in ({**approved, "confirmation_id": "different"},
                        {**approved, "repeat_purchase_approved": 1},
                        {**request, "repeat_purchase_approved": True}):
            with self.subTest(invalid=invalid), self.assertRaises(base.HouseholdError):
                self.app.handle(invalid)
        self.assertEqual(self.browser.checkout_clicks, 1)
        self.assertEqual(self.store.read()["pending_checkout"]["status"], "awaiting_confirmation")
        result = self.app.handle(approved)
        self.assertTrue(result["awaiting_user_payment"])
        self.assertEqual(self.browser.checkout_clicks, 2)
        with self.assertRaises(base.HouseholdError):
            self.app.handle(approved)
        self.assertTrue(self.app.handle(self.submit)["retired_locally"])
        self.assertEqual(matching_retired_orders(self.store.read(), review["summary"]), [self.retire["order_id"]])
        # FakeBrowser uses one constant ID for every click. Give the new
        # merchant receipt its own ID before reconciling this second order.
        self.shop.orders[-1]["order_number"] = "second-order"
        reconcile = {"operation": "checkout", "action": "reconcile", "confirmation_id": token}
        # Approval to repeat the basket does not identify the new receipt.
        held = self.app.handle(reconcile)
        self.assertFalse(held["confirmed"])
        self.assertIn("unverified_target", held["checkout_recovery"]["receipt_gaps"])
        self.assertEqual(self.store.read()["pending_checkout"]["confirmation_id"], token)
        self.assertEqual(matching_retired_orders(self.store.read(), review["summary"]), [self.retire["order_id"]])
        self.assertEqual(self.browser.checkout_clicks, 2)
        with patch.object(self.browser, "checkout_vipps_order_id", create=True, return_value="second-order"):
            paid = self.app.handle(reconcile)
        self.assertTrue(paid["confirmed"])
        self.assertEqual(paid["order_id"], "second-order")
        self.assertEqual(paid["repeat_of_retired_order_ids"], [self.retire["order_id"]])
        for replay in (request, approved):
            self.assertTrue(self.app.handle(replay)["idempotent"])
        subsequent = self.app.handle({"operation": "checkout", "action": "prepare", "cart_only": True})
        self.assertFalse(subsequent["confirmation_required"])
        self.assertNotIn("retired_order_ids", subsequent["summary"])
        self.assertEqual(self.browser.checkout_clicks, 2)

    def test_substituted_receipt_protects_original_and_delivered_products_only(self):
        state = deepcopy(self.before)
        record = state["protected_results"][self.token]
        record["result"]["goods_changes"] = [
            {"product_id": "10", "original": {"quantity": 1}, "delivered": None},
            {"product_id": "20", "original": None, "delivered": {"quantity": 1}},
        ]
        for product_id in ("10", "20", "30"):
            with self.subTest(product_id=product_id):
                basket = {"items": [{"product_id": product_id, "quantity": 1, "price": 42.0}]}
                self.assertEqual(matching_retired_orders(state, basket),
                                 [] if product_id == "30" else [self.retire["order_id"]])

    def test_substitute_for_retired_occurrence_requires_approval_without_releasing_whole_basket(self):
        self.app.handle({"operation": "recurring", "action": "add", "item": {
            "product_id": "10", "product_name": "Fullkornspasta", "quantity": 1,
            "schedule": {"unit": "days", "every": 7, "anchor": "2026-09-02"}}})
        item, = self.app.handle({"operation": "recurring", "action": "due"})["due"]
        with self.store.locked() as state:
            # Model the existing retired order as having included this occurrence.
            retired = state["protected_results"][self.token]["retired_attempt"]
            retired["cart_plan"]["recurring_items"] = [item]
            state["menu"].update(menu_id="new-menu", digest="c" * 64)
            state["cart_plan"] = None
        self.app.handle({"operation": "recurring", "action": "substitute", "product_id": "10",
                         "replacement": {"product_id": "20", "product_name": "Oats", "quantity": 1}})
        scope, _ = self.app._menu_recurring_scope(self.store.read())
        self.shop.cart["items"][0].update(product_id=20, name="Oats")
        menu_ref = self.app._cart_menu_ref(self.store.read()["menu"])
        self.app._cart_sync({"menu_ref": menu_ref, "requirements": [], "_reviewed_recurring_scope": scope,
                             "_allow_empty_requirements": True}, None)
        request = {"operation": "checkout", "action": "prepare"}
        review = self.app.handle(request)
        if review.get("cart_reconciliation_required"):
            self.app.handle({"operation": "cart", "action": "reconcile", "decision": "keep_current",
                             "menu_ref": menu_ref, "cart_digest": review["cart_plan"]["cart_digest"]})
            review = self.app.handle(request)
        self.assert_repeat_review(review)
        confirm = {"operation": "checkout", "action": "confirm", "confirmation_id": review["confirmation_id"]}
        self.assert_repeat_review(self.app.handle(confirm))
        self.assertTrue(self.app.handle({**confirm, "repeat_purchase_approved": True})["awaiting_user_payment"])
        self.assertFalse(self.store.read().get("recurring_fulfilled"))
        self.shop.orders[-1]["order_number"] = "substitute-order"
        self.shop.orders[-1]["products"][0]["product"].update(id=20, name="Oats")
        reconcile = {**confirm, "action": "reconcile"}
        held = self.app.handle(reconcile)
        self.assertFalse(held["confirmed"])
        self.assertIn("unverified_target", held["checkout_recovery"]["receipt_gaps"])
        self.assertFalse(self.store.read().get("recurring_fulfilled"))
        self.assertEqual(matching_retired_orders(self.store.read(), retired["summary"]), [self.retire["order_id"]])
        self.assertEqual(self.browser.checkout_clicks, 2)
        with patch.object(self.browser, "checkout_vipps_request_state",
                          return_value={"status": "sent", "terminal_status": "ACCEPTED"}):
            result = self.app.handle(reconcile)
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["order_id"], "substitute-order")
        self.assertNotIn("repeat_of_retired_order_ids", result)
        state = self.store.read()
        self.assertEqual(state["recurring_fulfilled"][item["fulfillment_key"]]["order_id"], "substitute-order")
        self.assertEqual(matching_retired_orders(state, retired["summary"]), [self.retire["order_id"]])
        self.assertEqual(self.browser.checkout_clicks, 2)

    def test_only_shared_unfulfilled_occurrences_present_in_both_baskets_trigger_review(self):
        state = deepcopy(self.before)
        attempt = state["protected_results"][self.token]["retired_attempt"]
        item = {"product_id": "10", "fulfillment_key": "current"}
        attempt["cart_plan"]["recurring_items"] = [item]
        basket = {"items": [{"product_id": "10", "quantity": 1}, {"product_id": "30", "quantity": 1}]}
        plan = {"recurring_items": [item]}
        # An independent full-basket repeat did not buy this recurring occurrence.
        state["protected_results"]["another"] = {"kind": "checkout", "result": {
            "confirmed": True, "repeat_of_retired_order_ids": [self.retire["order_id"]]}}
        self.assertEqual(matching_retired_orders(state, basket, plan), [self.retire["order_id"]])
        for stale in ({**item, "fulfillment_key": "next"}, {**item, "product_id": "absent"}):
            self.assertEqual(matching_retired_orders(state, basket, {"recurring_items": [stale]}), [])
        state["recurring_fulfilled"] = {"current": {"order_id": "confirmed"}}
        self.assertEqual(matching_retired_orders(state, basket, plan), [])

    def test_changed_quantity_is_not_an_exact_repeat(self):
        self.app.handle({"operation": "cart", "action": "change",
                         "operations": [{"product_id": "10", "quantity": 1}]})
        review = self.app.handle({"operation": "checkout", "action": "prepare", "cart_only": True})
        self.assertEqual(review["summary"]["items"][0]["quantity"], 2)
        self.assertNotIn("retired_order_ids", review["summary"])
        self.assertFalse(review["confirmation_required"])
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_scheduled_repeat_after_menu_removed_cannot_dispatch_even_on_retry(self):
        with self.store.locked() as state:
            state["menu"] = None
            state["cart_plan"] = None
        self.app.handle({"operation": "schedule", "action": "update",
                         "changes": {"enabled": True, "delivery": {"weekday": "Saturday"}, "auto_checkout": True}})
        self.app.handle({"operation": "schedule", "action": "set_cron_job", "cron_job_id": "fixture"})
        request = {"operation": "checkout", "action": "auto", "occurrence": "2026-W36"}
        for _ in range(2):
            waiting = self.app.handle(request)
            self.assertFalse(waiting["confirmed"])
            self.assertFalse(waiting["completed"])
            self.assert_repeat_review(waiting)
        with self.assertRaises(base.HouseholdError):
            self.app.handle({**request, "repeat_purchase_approved": True})
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_scheduled_retry_stops_before_reserving_delivery(self):
        self.app.handle({"operation": "schedule", "action": "update",
                         "changes": {"enabled": True, "delivery": {"weekday": "Saturday"}, "auto_checkout": True}})
        self.app.handle({"operation": "schedule", "action": "set_cron_job", "cron_job_id": "fixture"})
        with patch.object(self.app, "_scheduled_delivery_choice", side_effect=AssertionError("reserved delivery")):
            with self.assertRaisesRegex(base.HouseholdError, "retired Oda"):
                self.app.handle({"operation": "checkout", "action": "auto", "occurrence": "2026-W36"})
        self.assertEqual(self.store.read()["occurrences"], self.before["occurrences"])
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_legacy_archive_requires_menu_attribution(self):
        state = deepcopy(self.before)
        record = state["protected_results"][self.token]
        archived = record["retired_attempt"]
        archived.pop("menu_ref")
        archived["summary"].pop("menu_attribution")
        self.assertEqual(retired_menu_order_id(state, state["menu"]), self.retire["order_id"])
        archived["cart_plan"]["required_quantities"] = {}
        self.assertIsNone(retired_menu_order_id(state, state["menu"]))
        archived["summary"]["menu_attribution"] = "cart_only"
        self.assertIsNone(retired_menu_order_id(state, state["menu"]))

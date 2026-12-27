"""A local closure cannot be turned into permission to buy the same goods again."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checkout_retirement import (guard_unattributed_basket, matching_retired_orders,
                                 retired_menu_order_id, unattributed_menu)
from core import HouseholdError


def basket(*lines):
    return {"items": [{"product_id": product, "quantity": quantity} for product, quantity in lines]}


def plan(product, key):
    return {"provider": "oda", "recurring_items": [{"product_id": product, "fulfillment_key": key}]}


class UnattributedDuplicatesTests(unittest.TestCase):
    def setUp(self):
        self.menu = {"menu_id": "menu-a", "revision": 1, "digest": "first"}
        self.attempt = {
            "menu_ref": deepcopy(self.menu),
            "summary": {**basket(("10", 2), ("11", 1)), "menu_attribution": "menu_bound"},
            "cart_plan": plan("11", "period-a"),
        }
        self.record = {"kind": "checkout", "target_id": None,
                       "result": {"closed_unattributed": True, "confirmed": False},
                       "unattributed_attempt": self.attempt}
        self.state = {"provider": "oda", "menu": {"menu_id": "menu-b"},
                      "protected_results": {"original": self.record}}

    def test_menu_guard_follows_the_frozen_source_across_revisions_and_restart(self):
        revised = {**self.menu, "revision": 2, "digest": "dated"}
        restored = json.loads(json.dumps(self.state))
        self.assertTrue(unattributed_menu(restored, revised))
        self.assertFalse(unattributed_menu(restored, restored["menu"]))
        self.assertFalse(unattributed_menu(restored, None))
        self.assertIsNone(retired_menu_order_id(restored, revised))
        self.attempt["menu"] = self.attempt.pop("menu_ref")
        self.assertTrue(unattributed_menu(self.state, self.menu))
        self.attempt["summary"]["menu_attribution"] = "cart_only"
        self.assertFalse(unattributed_menu(self.state, self.menu))
        del self.attempt["summary"]["menu_attribution"]
        self.assertFalse(unattributed_menu(self.state, self.menu))

    def test_independent_cart_blocks_identical_quantities_without_claiming_a_menu(self):
        self.attempt["cart_only"] = True
        self.assertFalse(unattributed_menu(self.state, self.menu))
        # Different line order, split quantities, price, menu and delivery.
        proposal = {**basket((11, 1), (10, 1), ("10", 1)), "total": 45,
                    "delivery": {"date": "2026-09-19"}, "menu_attribution": "cart_only"}
        self.state["protected_results"]["approved"] = {
            "kind": "checkout", "result": {"confirmed": True, "repeat_of_retired_order_ids": ["original"]}}
        before = deepcopy(self.state)
        self.assertEqual(matching_retired_orders(self.state, proposal), [])
        for flags in ({}, {"automatic_checkout": True}, {"repeat_purchase_approved": True}):
            with self.subTest(flags=flags), self.assertRaisesRegex(HouseholdError, "basket"):
                guard_unattributed_basket(self.state, {**proposal, **flags})
        self.assertEqual(self.state, before)
        guard_unattributed_basket(self.state, basket(("10", 3), ("11", 1)))
        guard_unattributed_basket(self.state, basket(("10", 2), ("11", 1), ("12", 1)))

    def test_recurring_key_survives_substitution_without_blocking_another_period(self):
        proposal = basket(("20", 1), ("30", 3))
        replacement = plan("20", "period-a")
        replacement["recurring_items"][0]["original_product_id"] = "11"
        restored = json.loads(json.dumps(self.state))
        before = deepcopy(restored)
        with self.assertRaisesRegex(HouseholdError, "recurring occurrence"):
            guard_unattributed_basket(restored, proposal, replacement)
        self.assertEqual(restored, before)
        with self.assertRaisesRegex(HouseholdError, "recurring occurrence"):
            guard_unattributed_basket(restored, basket(("11", 2)), plan("11", "period-a"))
        guard_unattributed_basket(restored, proposal, plan("20", "period-b"))
        guard_unattributed_basket(restored, proposal, plan("absent", "period-a"))
        guard_unattributed_basket(restored, proposal)
        self.attempt["cart_plan"] = plan("absent", "period-a")
        guard_unattributed_basket(self.state, proposal, replacement)

    def test_only_staged_additions_buy_goods_and_do_not_consume_a_saved_plan(self):
        original = basket(("10", 2), ("11", 1))
        for change in ({"order_id": "target"}, {"order_id": "target", "kind": "addition"}):
            with self.assertRaisesRegex(HouseholdError, "basket"):
                guard_unattributed_basket(self.state, original, order_change=change)
            guard_unattributed_basket(self.state, basket(("11", 2)), self.attempt["cart_plan"], order_change=change)
        for change in ({"delivery_only": True}, {"requested_delivery": {"slot_ref": "new"}}, {"kind": "reduction"}):
            guard_unattributed_basket(self.state, original, self.attempt["cart_plan"], order_change=change)

    def test_unrelated_providers_and_other_receipts_do_not_activate_guards(self):
        for provider in ("meny", "mathem"):
            other = {**self.state, "provider": provider}
            self.assertFalse(unattributed_menu(other, self.menu))
            guard_unattributed_basket(other, self.attempt["summary"])
        for change in ({"kind": "cancellation"}, {"result": {"closed_unattributed": False}},
                       {"result": {"retired_locally": True}},
                       {"unattributed_attempt": {**self.attempt, "order_change": {"order_id": "change"}}}):
            state = {**self.state, "protected_results": {"other": {**self.record, **change}}}
            self.assertFalse(unattributed_menu(state, self.menu))
            guard_unattributed_basket(state, self.attempt["summary"])

    def test_invalid_quantities_cannot_turn_a_match_into_a_nonmatch(self):
        for bad in (True, 0, 1.5):
            with self.subTest(quantity=bad), self.assertRaises(HouseholdError):
                guard_unattributed_basket(self.state, basket(("10", 2), ("11", bad)))
        self.attempt["summary"]["items"] = []
        with self.assertRaises(HouseholdError):
            guard_unattributed_basket(self.state, basket(("10", 2), ("11", 1)))

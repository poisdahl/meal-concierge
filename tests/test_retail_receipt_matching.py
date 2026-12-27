"""Ordinary Oda and Mathem receipt identity is stricter than cart presentation."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from service_common import order_delivery_matches_checkout, order_matches_checkout, order_proven_unrelated


class RetailReceiptMatchingTests(unittest.TestCase):
    def setUp(self):
        self.summary = {
            "items": [{"product_id": "10", "quantity": 1}], "total": 35.0, "count": 1,
            "delivery": {"display": "12. sep 09:00 - 12:00", "address": "Example 1", "slot_id": 77,
                         "date": "2026-09-12", "slot": {
                             "slot_ref": "oda:2026-09-12:77", "provider_slot_id": 77, "selected": True,
                             "start_at": "2026-09-12T07:00:00Z", "end_at": "2026-09-12T10:00:00Z",
                             "price_kind": "exact", "price_ore": 0}}}
        self.order = {
            "currency": "NOK", "deliveryDate": "2026-09-12", "deliverySlotDisplay": "12. sep 09:00 - 12:00",
            "deliveryAddress": "Example 1", "grossAmount": "35.00",
            "products": [{"product": {"id": 10}, "quantity": 1.0}]}

    def test_only_explicit_complete_goods_can_match_or_rule_out_an_order(self):
        self.assertTrue(order_matches_checkout(self.order, self.summary))
        for identity in (10, 12):
            row = {"product": {"id": identity}, "quantity": 1}
            for bad in ({"product": row["product"]}, {**row, "quantity": False}, {**row, "quantity": 0},
                        {**row, "quantity": -1}, {**row, "quantity": 1.5}, {**row, "uncredited_quantity": 0},
                        {**row, "uncreditedQuantity": True}, {**row, "product_id": "19"},
                        {**row, "totalGrossAmount": "-35.00"},
                        {**row, "product": {"id": identity, "productId": "19"}}):
                with self.subTest(bad=bad):
                    self.assert_ambiguous({**self.order, "products": [bad]})
            for invalid in ({"count": True}, {"productQuantityCount": 2}, {"products": [row, row]}):
                with self.subTest(invalid=invalid):
                    self.assert_ambiguous({**self.order, "products": [row], **invalid})
        self.assert_ambiguous({**self.order, "products": []})
        for invalid_id in (True, "", " ", 0, -1, None, 1.2):
            self.assert_ambiguous({**self.order, "products": [{"product_id": invalid_id, "quantity": 1}]})

    def assert_ambiguous(self, order):
        self.assertFalse(order_matches_checkout(order, self.summary))
        self.assertFalse(order_proven_unrelated(order, self.summary, provider="oda"))

    def test_aliases_must_agree_with_each_other_and_the_frozen_slot(self):
        valid = {**self.order, "delivery_address": {"address": "  example  1  ", "id": 7},
                 "delivery_address_id": "7", "deliverySlotId": 77, "delivery_date": "2026-09-12"}
        self.assertTrue(order_matches_checkout(valid, self.summary))
        for conflict in ({"delivery_address": "Elsewhere"}, {"delivery_address": None},
                         {"deliveryAddress": {"address": "Example 1", "display": "Elsewhere"}},
                         {"deliveryAddressId": 8}, {"delivery_slot_id": 76}, {"deliverySlot": {"id": 78}},
                         {"delivery_date": "2026-09-13"}, {"delivery_slot_display": "12. sep 13:00 - 16:00"},
                         {"deliverySlotDisplay": "12. sep 2027 09:00 - 12:00"}):
            with self.subTest(conflict=conflict):
                self.assert_ambiguous({**valid, **conflict})
        for conflict in ({"slot_id": 76}, {"date": "2027-09-12"}):
            summary = deepcopy(self.summary)
            summary["delivery"].update(conflict)
            self.assertFalse(order_delivery_matches_checkout(valid, summary, provider="oda"))

    def test_only_a_coherent_other_day_or_fully_distinct_goods_clear_a_competitor(self):
        other = {**self.order, "deliveryDate": "2026-09-13", "deliverySlotDisplay": "13. sep 09:00 - 12:00"}
        self.assertTrue(order_proven_unrelated(other, self.summary, provider="oda"))
        for conflicting in ({"delivery_date": "2026-09-12"}, {"deliverySlotDisplay": "12. sep 09:00 - 12:00"},
                            {"deliverySlot": {"date": "2026-09-12"}}, {"deliverySlotDisplay": "12 Sep 09:00 - 12:00"},
                            {"deliverySlotDisplay": "2027-09-13 09:00 - 12:00"}):
            self.assert_ambiguous({**other, **conflicting})
        self.assert_ambiguous({**self.order, "grossAmount": "35.01"})
        disjoint = {"product_id": "other", "quantity": 1}
        self.assertTrue(order_proven_unrelated({**self.order, "products": [disjoint]}, self.summary, provider="oda"))
        self.assert_ambiguous({**self.order, "products": [disjoint, *self.order["products"]]})

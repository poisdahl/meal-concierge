"""Synthetic managed Oda retirement reviews for signed merchant receipts."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_payment_retirement as fixture
from core import HouseholdError, StateStore
from service import Application


def line(quantity, amount, *, pid=67626, name="Wholegrain pasta", **extra):
    return {"product": {"id": pid, "name": name}, "quantity": quantity, "totalGrossAmount": amount, **extra}


class CreditedReceiptTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.RetirementTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.order = self.case.merchant.order
        self.order.update(products=[line(2, "33.40", uncreditedQuantity=1), line(-1, "-16.70")],
                          productQuantityCount=1)

    def test_equal_net_goods_still_require_a_previously_verified_order(self):
        case = self.case
        for source in (None, "oda_retry_available_page"):
            if source:
                case.bind_order(source)
            summary = case.review(order_id="order-1")
            self.assertEqual(summary["reason"], "changed_goods_unbound")
            self.assertFalse(summary["retirement_available"])
            with self.assertRaises(HouseholdError):
                case.retire(retirement_review_digest="a" * 64)
            self.assertEqual(case.app.store.read(), case.before)
        case.browser.read_order_binding.assert_not_called()
        case.bind_order()
        with self.assertRaises(HouseholdError):
            case.review(order_id="another-order")
        review = case.approve_review()
        change, = review["goods_changes"]
        self.assertEqual(change["quantity_scope"], "signed_receipt")
        self.assertEqual(change["original"]["quantity"], change["delivered"]["quantity"])
        self.assertEqual(change["purchased"]["quantity"], 2)
        self.assertEqual(change["purchased"]["amount_ore"], 3340)
        self.assertEqual(change["credits"], [{"quantity": -1, "amount_ore": -1670}])
        self.assertEqual(change["net_amount_ore"], 1670)
        self.assertEqual(review["identity_evidence"], "previously_bound")

    def test_credits_are_rechecked_even_when_net_goods_and_values_have_not_changed(self):
        case = self.case
        case.bind_order("oda_checkout_pay_response")
        self.order["products"] = [line(3, "50.10"), line(-2, "-33.40")]
        case.approve_review()
        self.order["products"] = [line(-1, "-16.70"), line(3, "50.10"), line(-1, "-16,70")]
        with self.assertRaisesRegex(HouseholdError, "Review the current delivered"):
            case.retire()
        self.assertEqual(case.app.store.read(), case.before)
        approved = case.approve_review()
        self.assertEqual(len(approved["goods_changes"][0]["credits"]), 2)
        result = case.retire()
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["retry_allowed"])
        self.assertEqual(result["payment_resolution"]["refund"], "unknown")
        self.assertEqual(result["goods_changes"], approved["goods_changes"])
        self.assertEqual([call.args[0] for call in case.merchant.call.call_args_list],
                         ["get_orders", "get_order", "order_tracking"])
        case.app = Application(StateStore(case.flow.temp.name, case.flow.settings), case.merchant, case.browser)
        archived = case.app.store.read()["protected_results"]["original"]["retirement_evidence"]
        self.assertEqual(archived["order"], self.order)
        case.merchant.call.side_effect = AssertionError("replay must stay local")
        self.assertTrue(case.retire()["idempotent"])
        self.assertEqual(case.browser.clicks, 0)

    def test_fully_credited_extra_product_does_not_disappear(self):
        self.order["products"] = [line(1, "16.70"), line(-1, "-10.00", pid=9, name="Oats"),
                                  line(1, "10.00", pid=9, name="Oats", uncredited_quantity=0)]
        self.assertEqual(self.case.review()["reason"], "changed_goods_unbound")
        self.case.bind_order()
        change, = self.case.approve_review()["goods_changes"]
        self.assertEqual(change["product_id"], "9")
        self.assertIsNone(change["original"])
        self.assertIsNone(change["delivered"])
        self.assertEqual(change["credits"], [{"quantity": -1, "amount_ore": -1000}])
        self.assertEqual(change["net_amount_ore"], 0)

    def test_ambiguous_or_contradictory_credit_details_preserve_the_pending_attempt(self):
        case = self.case
        case.bind_order()
        original = deepcopy(self.order)
        for purchase, credit, count in (
            ({}, {"quantity": -3}, 1), ({}, {"totalGrossAmount": "16.70"}, 1),
            ({}, {"totalGrossAmount": "-33.41"}, 1), ({}, {"totalGrossAmount": "-0.00"}, 1),
            ({}, {"totalGrossAmount": "-16.701"}, 1), ({}, {"product_id": "other"}, 1),
            ({}, {"product": {"id": 7, "name": "Wholegrain pasta"}}, 1),
            ({}, {"product": {"id": 67626, "name": "Oats"}}, 1),
            ({"uncreditedQuantity": 2}, {}, 1), ({"uncredited_quantity": 0}, {}, 1),
            ({}, {"uncreditedQuantity": 0}, 1), ({}, {}, 2), ({}, {}, True),
            ({"quantity": 1, "uncreditedQuantity": 0}, {}, 0),
        ):
            with self.subTest(purchase=purchase, credit=credit, count=count):
                self.order.update(deepcopy(original))
                self.order["products"][0].update(purchase)
                self.order["products"][1].update(credit)
                self.order["productQuantityCount"] = count
                with self.assertRaises(HouseholdError):
                    case.review()
                self.assertEqual(case.app.store.read(), case.before)
        case.browser.read_order_binding.assert_not_called()
        self.assertEqual(case.browser.clicks, 0)

    def test_effective_quantity_alone_cannot_hide_missing_credits(self):
        self.case.bind_order()
        for purchase in (line(1, "16.70", uncreditedQuantity=0),
                         line(1, "-16.70"), line(1, "16.70", price=-1)):
            with self.subTest(purchase=purchase):
                self.order["products"] = [purchase]
                with self.assertRaises(HouseholdError):
                    self.case.review()
                self.assertEqual(self.case.app.store.read(), self.case.before)

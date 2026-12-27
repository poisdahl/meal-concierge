"""Synthetic Oda and Mathem receipts after a lost checkout response."""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_meal_concierge as oda
import test_meal_concierge_mathem as mathem
import test_oda_checkout_identity as vipps
import test_payment_recovery as payment
from core import HouseholdError, StateStore
from oda_browser import _oda_checkout_amounts_minor
from service import Application


class RetailCheckoutAttributionTests(unittest.TestCase):
    providers = ("oda", "mathem")

    @contextmanager
    def shopping(self, provider):
        case = oda.FlowTests() if provider == "oda" else mathem.MathemGuardedCheckoutTests()
        with patch("service.now", return_value=oda.ODA_FIXTURE_NOW):
            case.setUp()
            try:
                self.app, self.browser = case.app, case.browser
                self.shop = case.oda if provider == "oda" else case.shop
                review = self.browser.review_checkout
                self.browser.review_checkout = lambda *a, **kw: {
                    **review(*a, **kw), "account_reference_digest": oda.FAKE_ACCOUNT_REFERENCE_DIGEST}
                self.receipt = case.order() if provider == "mathem" else {
                    "orderNumber": "123456", "currency": "NOK", "grossAmount": 35.0,
                    "deliveryDate": "2026-09-05", "deliverySlotDisplay": "Saturday 2026-09-05 09:00 - 12:00",
                    "deliveryAddress": self.shop.cart["deliveryAddress"],
                    "products": [{"product": {"id": 10, "name": "Fullkornspasta"},
                                  "quantity": 1, "totalGrossAmount": "35.00"}]}
                yield
            finally:
                case.tearDown()
                case.doCleanups()

    def restart(self):
        store = self.app.store
        self.app = Application(StateStore(store.directory, store.config), self.shop, self.browser)

    def checkout(self, action, **kwargs):
        return self.app.handle({"operation": "checkout", "action": action, **kwargs})

    def dispatch(self, *, lost=True):
        def submit(cart, review, before_click, **kwargs):
            before_click()
            self.browser.checkout_clicks += 1
            if lost:
                raise HouseholdError("lost synthetic response")
            self.shop.orders.append(deepcopy(self.receipt))

        before = self.browser.checkout_clicks
        self.token = self.checkout("prepare")["confirmation_id"]
        with patch.object(self.browser, "submit_checkout", side_effect=submit):
            if lost:
                with self.assertRaises(HouseholdError):
                    self.checkout("confirm", confirmation_id=self.token)
                self.assertEqual(self.app.store.read()["pending_checkout"]["confirmation_id"], self.token)
            else:
                self.assertTrue(self.checkout("confirm", confirmation_id=self.token)["confirmed"])
        self.clicks = self.browser.checkout_clicks
        self.assertEqual(self.clicks, before + 1)

    def assert_held(self):
        try:
            result = self.checkout("reconcile", confirmation_id=self.token)
        except HouseholdError:
            pass
        else:
            self.assertFalse(result.get("confirmed"))
            self.assertFalse(result.get("retry_allowed"))
        state = self.app.store.read()
        self.assertEqual(state["pending_checkout"]["confirmation_id"], self.token)
        self.assertNotIn(self.token, state["protected_results"])
        self.assertEqual(self.browser.checkout_clicks, self.clicks)

    def assert_only_matching_receipt(self):
        result = self.checkout("reconcile", confirmation_id=self.token)
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["order_id"], self.receipt["orderNumber"])
        self.restart()
        self.assertTrue(self.checkout("reconcile", confirmation_id=self.token)["idempotent"])
        self.assertEqual(self.browser.checkout_clicks, self.clicks)

    def test_matching_order_appearing_between_review_and_confirmation_stops_dispatch(self):
        for provider in self.providers:
            with self.subTest(provider=provider), self.shopping(provider):
                token = self.checkout("prepare")["confirmation_id"]
                self.shop.orders.append(deepcopy(self.receipt))

                def submit(cart, review, before_click, **kwargs):
                    before_click()
                    self.browser.checkout_clicks += 1
                    raise HouseholdError("lost synthetic response")

                with patch.object(self.browser, "submit_checkout", side_effect=submit):
                    try:
                        result = self.checkout("confirm", confirmation_id=token)
                    except HouseholdError:
                        pass
                    else:
                        self.assertFalse(result.get("confirmed"))
                self.assertEqual(self.browser.checkout_clicks, 0)
                self.assertFalse(self.app.store.read()["protected_results"].get(token, {}).get("result", {}).get("confirmed"))

    def test_previously_known_order_cannot_become_a_new_purchase_when_history_changes(self):
        for provider in self.providers:
            for proof in ("confirmed", "cancellation_preview"):
                with self.subTest(provider=provider, proof=proof), self.shopping(provider):
                    if proof == "confirmed":
                        self.dispatch(lost=False)
                    else:
                        self.shop.orders.append(deepcopy(self.receipt))
                        self.app.handle({"operation": "orders", "action": "cancel_prepare",
                                         "order_id": self.receipt["orderNumber"]})
                    old = self.shop.orders.pop()
                    self.dispatch()
                    self.shop.orders.append(old)
                    self.restart()
                    self.assert_held()
                    self.assertEqual(self.browser.cancel_clicks, 0)

    def test_unreadable_competitor_cannot_disappear_into_confirmation(self):
        for provider in self.providers:
            with self.subTest(provider=provider), self.shopping(provider):
                self.dispatch()
                other = {**deepcopy(self.receipt), "orderNumber": "123457"}
                self.shop.orders.extend([self.receipt, other])
                original = self.shop.call

                def read(tool, arguments, **kwargs):
                    if tool == "get_order" and arguments["order_number"] == other["orderNumber"]:
                        raise HouseholdError("detail temporarily unavailable")
                    return original(tool, arguments, **kwargs)

                with patch.object(self.shop, "call", side_effect=read):
                    self.assert_held()
                    self.shop.orders.pop()
                    self.restart()
                    self.assert_held()
                other.update(deliveryDate="2026-09-19", deliverySlotDisplay="2026-09-19 09:00 - 12:00")
                self.shop.orders.append(other)
                self.assert_only_matching_receipt()

    def test_early_unpaid_match_does_not_exclude_later_matching_card_receipt(self):
        for provider in self.providers:
            with self.subTest(provider=provider), self.shopping(provider):
                self.dispatch()
                self.shop.orders.append({**deepcopy(self.receipt), "orderNumber": "123457"})
                self.shop.tracking = "unpaid_order"
                self.assert_held()
                self.restart()
                self.shop.orders.append(self.receipt)
                self.shop.tracking = "paid_and_modifiable"
                self.assert_held()
                self.shop.orders.pop()
                self.restart()
                self.assert_held()

    def test_early_unpaid_match_does_not_exclude_later_matching_vipps_receipt(self):
        case = vipps.OdaCheckoutIdentityTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.submit(None)
        actual = case.shop.orders.pop()
        case.shop.orders.append({**deepcopy(actual), "order_number": "other"})
        case.shop.tracking = "unpaid_order"
        self.assertFalse(case.checkout()["confirmed"])
        case.restart()
        case.shop.orders.append(actual)
        case.shop.tracking = "paid_and_modifiable"
        for hide_competitor in (False, True):
            if hide_competitor:
                case.shop.orders.pop()
                case.restart()
            result = case.checkout()
            self.assertFalse(result["confirmed"])
            self.assertFalse(result.get("retry_allowed"))
            self.assertEqual(case.app.store.read()["pending_checkout"]["confirmation_id"], case.token)
        self.assertEqual(case.phone_requests, 1)
        self.assertEqual(case.browser.checkout_clicks, 1)

    def prepare_inferred_card_recovery(self, provider):
        if provider == "oda":
            original = self.browser.review_checkout
            amounts = {"product_subtotal": 35.0, "delivery_price": None, "discounts": None,
                       "deposits": None, "bags": None, "other_fees": None, "provider_total": 35.0}
            self.browser.review_checkout = lambda *a, **kw: {**original(*a, **kw), "amounts": amounts}
        self.dispatch()
        self.shop.orders.append({**deepcopy(self.receipt), "orderNumber": "123457"})
        self.shop.tracking = "unpaid_order"
        self.assert_held()
        self.browser.order_payment_state = lambda *a, **kw: {"status": "retry_available"}
        previous = self.browser.review_payment_recovery

        def review(*a, **kw):
            reviewed = self.app.store.read()["pending_checkout"]["browser_review"]
            minor = _oda_checkout_amounts_minor(reviewed["amounts"], provider=provider)
            if provider == "mathem":
                minor["discount_breakdown"] = {"product_discount": None, "delivery_discount": -5900}
            return {**previous(*a, **kw), "amounts_minor": minor}

        self.browser.review_payment_recovery = review
        prepared = self.checkout("prepare", recovery=True)
        self.assertTrue(prepared["recovery"])
        self.restart()
        return prepared["confirmation_id"]

    def test_inferred_order_is_rechecked_when_confirming_card_recovery(self):
        for provider in self.providers:
            for change in ("competing_receipt", "paid_detail"):
                with self.subTest(provider=provider, change=change), self.shopping(provider):
                    token = self.prepare_inferred_card_recovery(provider)
                    if change == "competing_receipt":
                        self.shop.orders.append(self.receipt)
                    else:
                        self.shop.orders[0]["status"] = "paid_and_modifiable"
                    try:
                        result = self.checkout("confirm", confirmation_id=token)
                    except HouseholdError:
                        pass
                    else:
                        self.assertFalse(result.get("confirmed"))
                    self.assertEqual(self.browser.checkout_clicks, self.clicks)
                    self.assertEqual(self.app.store.read()["pending_checkout"]["confirmation_id"], self.token)

    def test_conflicting_list_and_detail_cannot_dismiss_a_competitor_during_recovery(self):
        for provider in self.providers:
            for change in ({"deliveryDate": "2026-09-19", "deliverySlotDisplay": "2026-09-19 09:00 - 12:00"},
                           {"products": [{"product_id": "9999", "quantity": 1}]}):
                with self.subTest(provider=provider, change=change), self.shopping(provider):
                    token = self.prepare_inferred_card_recovery(provider)
                    self.shop.orders.append(deepcopy(self.receipt))
                    original = self.shop.call

                    def read(tool, arguments, **kwargs):
                        reply = original(tool, arguments, **kwargs)
                        if tool == "get_order" and arguments["order_number"] == self.receipt["orderNumber"]:
                            return {**reply, **change}
                        return reply

                    with patch.object(self.shop, "call", side_effect=read), self.assertRaises(HouseholdError):
                        self.checkout("confirm", confirmation_id=token)
                    self.assertEqual(self.browser.checkout_clicks, self.clicks)
                    self.restart()
                    pending = self.app.store.read()["pending_checkout"]
                    self.assertEqual(pending["confirmation_id"], self.token)
                    self.assertCountEqual(pending["retail_candidate_ids"], ["123457", self.receipt["orderNumber"]])

    def test_distinct_later_delivery_keeps_inferred_order_recovery_available(self):
        for provider in self.providers:
            with self.subTest(provider=provider), self.shopping(provider):
                self.prepare_inferred_card_recovery(provider)
                self.shop.orders.append({**deepcopy(self.receipt), "deliveryDate": "2026-09-19",
                                         "deliverySlotDisplay": "2026-09-19 09:00 - 12:00"})
                pending = self.app.store.read()["pending_checkout"]
                self.assertEqual(self.app._checkout_recovery_target(pending, None), "123457")
                self.assertEqual(self.app.store.read()["pending_checkout"], pending)
                self.assertEqual(self.browser.checkout_clicks, self.clicks)

    def test_first_paid_card_receipt_cannot_override_an_open_bank_challenge(self):
        for provider in self.providers:
            with self.subTest(provider=provider), self.shopping(provider):
                self.dispatch()
                self.shop.orders.append(self.receipt)
                self.shop.tracking = "paid_and_modifiable"
                with self.app.store.locked() as state:
                    state["pending_checkout"]["authentication_context"] = {"tab_id": "bank", "payment_id": "1"}
                with patch.object(self.browser, "checkout_payment_authentication", create=True,
                                  return_value={"active": True, "challenge": True}) as observe:
                    result = self.checkout("reconcile", confirmation_id=self.token)
                    self.assertFalse(result["confirmed"])
                    self.assertTrue(result["authentication_required"])
                    observe.assert_called_once()
                    observe.return_value = None
                    self.assert_only_matching_receipt()

    def test_first_paid_card_receipt_cannot_override_payable_oda_page(self):
        with self.shopping("oda"):
            self.dispatch()
            self.shop.orders.append(self.receipt)
            self.shop.tracking = "paid_and_modifiable"
            with patch.object(self.browser, "order_payment_state", return_value={"status": "retry_available"}):
                self.assert_held()
            self.assert_only_matching_receipt()

    def test_account_and_history_contradictions_block_an_otherwise_matching_checkout(self):
        for provider in self.providers:
            with self.subTest(provider=provider), self.shopping(provider):
                self.dispatch()
                self.shop.orders.append(self.receipt)
                original = self.shop.call
                for tool_name, conflict in (
                    ("get_order", {"deliveryAddressId": 8}),
                    ("get_orders", {"deliveryAddressId": 8}),
                    ("get_orders", {"deliveryAddress": "Another address"}),
                    ("get_orders", {"status": "cancelled"}),
                    ("get_orders", {"status": "unpaid_order"}),
                ):
                    def read(tool, arguments, **kwargs):
                        reply = original(tool, arguments, **kwargs)
                        if tool == tool_name:
                            (reply["orders"][0] if tool == "get_orders" else reply).update(conflict)
                        return reply

                    with self.subTest(tool=tool_name, conflict=conflict), patch.object(self.shop, "call", side_effect=read):
                        self.assert_held()
                self.receipt["deliveryAddressId"] = 7
                self.assert_only_matching_receipt()

    def test_competing_receipt_with_same_goods_or_incomplete_detail_is_not_unrelated(self):
        for provider in self.providers:
            for variation in ("same", "missing_products", "adjusted_price"):
                with self.subTest(provider=provider, variation=variation), self.shopping(provider):
                    self.dispatch()
                    other = {**deepcopy(self.receipt), "orderNumber": "123457"}
                    if variation == "missing_products":
                        other.pop("products")
                    if variation == "adjusted_price":
                        other["grossAmount"] += 1
                    self.shop.orders.extend([self.receipt, other])
                    self.assert_held()
                    self.shop.orders.pop()
                    self.restart()
                    self.assert_held()

    def test_different_day_or_distinct_goods_does_not_strand_one_exact_order(self):
        for provider in self.providers:
            for difference in ("day", "goods"):
                with self.subTest(provider=provider, difference=difference), self.shopping(provider):
                    self.dispatch()
                    other = {**deepcopy(self.receipt), "orderNumber": "123457"}
                    if difference == "day":
                        other.update(deliveryDate="2026-09-19", deliverySlotDisplay="2026-09-19 09:00 - 12:00")
                    else:
                        other["products"][0]["product"].update(id=909, name="Oats")
                    self.shop.orders.extend([other, self.receipt])
                    self.assert_only_matching_receipt()

    def test_missing_quantity_and_conflicting_receipt_evidence_do_not_confirm(self):
        for provider in self.providers:
            for change in ("missing_quantity", "count", "uncredited", "detail_id", "tracking_id",
                           "cancelled", "slot"):
                with self.subTest(provider=provider, change=change), self.shopping(provider):
                    self.dispatch()
                    order = self.receipt
                    if change == "missing_quantity":
                        order["products"][0].pop("quantity")
                    elif change == "uncredited":
                        order["products"][0]["uncreditedQuantity"] = 0
                    elif change == "count":
                        order["productQuantityCount"] = 2
                    elif change == "detail_id":
                        order["order_number"] = "123457"
                    elif change == "cancelled":
                        order["status"] = "cancelled"
                    elif change == "slot":
                        order["deliverySlotId"] = 1234
                    self.shop.orders.append(order)
                    original = self.shop.call

                    def read(tool, arguments, **kwargs):
                        result = original(tool, arguments, **kwargs)
                        if tool == "order_tracking" and change == "tracking_id":
                            result.update(orderNumber=arguments["order_number"], order_id="123457")
                        return result

                    with patch.object(self.shop, "call", side_effect=read):
                        self.assert_held()

    def test_owner_no_request_report_does_not_erase_prior_ambiguous_vipps_orders(self):
        for first_read in ("reconcile", "prepare"):
            with self.subTest(first_read=first_read):
                self.check_ambiguous_recovery(first_read)

    def check_ambiguous_recovery(self, first_read):
        case = payment.RecoveryTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with case.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
        second = {**deepcopy(case.merchant.order), "orderNumber": "order-2"}
        visible = [case.merchant.order, second]
        original = case.merchant.call

        def read(tool, arguments, **kwargs):
            if tool == "get_orders":
                return {"orders": deepcopy(visible)}
            if arguments.get("order_number") == "order-2":
                if tool == "get_order":
                    return deepcopy(second)
                if tool == "order_tracking":
                    return {"orderNumber": "order-2", "status": "paid_and_modifiable"}
            return original(tool, arguments, **kwargs)

        case.merchant.call = read
        case.browser.payment_state = "retry_available"
        if first_read == "reconcile":
            self.assertFalse(case.call("reconcile", confirmation_id="original")["confirmed"])
        else:
            try:
                result = case.call("prepare", recovery=True, confirmation_id="original",
                                   order_id="order-1", vipps_request_not_received=True)
            except HouseholdError:
                pass
            else:
                self.assertFalse(result.get("recovery"))
                self.assertFalse(result.get("confirmed"))
        visible.pop()
        case.app = Application(StateStore(case.temp.name, case.settings), case.merchant, case.browser)
        case.app._now = lambda: case.now
        try:
            review = case.call("prepare", recovery=True, confirmation_id="original",
                               order_id="order-1", vipps_request_not_received=True)
            if review.get("recovery"):
                case.call("confirm", confirmation_id=review["confirmation_id"])
        except HouseholdError:
            pass
        self.assertEqual(case.browser.clicks, 0)
        self.assertEqual(case.app.store.read()["pending_checkout"]["confirmation_id"], "original")

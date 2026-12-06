"""Synthetic native browser evidence for a new Swedish saved-card purchase."""
from copy import deepcopy
import hashlib
import unittest
from unittest.mock import Mock

from core import HouseholdError
from dots_mathem_checkout import ACCOUNT, CHECKOUT, SITE, DotsMathemBrowser
from oda_browser import CheckoutPreconditionError


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(provider="mathem")
        self.client.call.return_value = {"result": [{"id": 123, "address": "Testgatan 1", "isSelected": True}]}
        self.observation = {
            "url": CHECKOUT, "account_url": ACCOUNT, "address_edit_urls": [ACCOUNT + "edit/123/"],
            "signed_in": True, "new_order": True, "available": True, "address": "Testgatan 1",
            "delivery": "Lör 12. sep 09:00 - 12:00", "masked_card": "•••• 1234",
            "items": [{"product_id": "4694", "title": "Pasta Fusilli", "subtitle": "500 g, Barilla", "quantity": 1}],
            "pay_controls": ["Bekräfta och betala 121,95 kr"],
            "amount_rows": [{"label": label, "value": value} for label, value in [
                ("1 vara", "15,95 kr"), ("Delsumma", "15,95 kr"), ("Avgift för liten varukorg", "99,00 kr"),
                ("Lådor", "7,00 kr"), ("Leverans", "59,00 kr"), ("Gratis leverans", "−59,00 kr"),
                ("Totalt inkl. moms", "121,95 kr")]]}
        self.cart = {
            "items": [{"product": {"id": 4694, "name": "Pasta Fusilli", "description": "500 g", "brand": "Barilla"},
                       "quantity": 1, "totalGrossAmount": 15.95}],
            "productQuantityCount": 1, "totalGrossAmount": 121.95, "deliveryAddress": "Testgatan 1",
            "deliverySlot": {"id": 77, "name": "Hemleverans mellan 09 och 12, 12. sep"}}
        self.outcome = SITE + "checkout/threeDS/?paymentId=42"
        self.writes = []
        self.receipt = {"url": SITE + "account/orders/7391/", "order_number": "7391", "signed_in": True,
                        "address": "Testgatan 1", "total_label": "Totalt inkl. moms", "total": "121,95 kr",
                        "account_url": ACCOUNT, "address_edit_urls": [ACCOUNT + "edit/123/"]}
        self.browser = DotsMathemBrowser(self.client, self.exchange, tab_id="original")
        self.auth = {"url": self.outcome, "challenge_visible": True}

    def exchange(self, operation, arguments, *, deadline=None, write=False):
        if write:
            self.assertEqual(operation, "mathem_checkout_submit")
            self.writes.append(arguments)
            self.assertEqual(arguments["approved_observation"], self.observation)
            return {"clicked": True, "before_click": deepcopy(self.observation), "url": self.outcome}
        if operation == "mathem_checkout_review":
            return deepcopy(self.observation)
        if operation == "mathem_receipt":
            return deepcopy(self.receipt)
        self.assertEqual(operation, "mathem_card_status")
        return self.auth

    def test_one_approved_click_bank_handoff_and_verified_receipt(self):
        review = self.browser.review_checkout(self.cart)
        self.assertEqual(review["amounts"]["provider_total"], 121.95)
        self.assertEqual(review["discount_breakdown"], {"delivery_discount": -59, "product_discount": None})
        calls = []
        def before_click():
            self.assertFalse(self.writes)
            calls.append("journal")
        sent = self.browser.submit_checkout(self.cart, review, before_click)
        self.assertEqual(calls, ["journal"])
        self.assertEqual(len(self.writes), 1)
        self.client.finish_browser_frame.assert_called_once_with()
        context = sent["authentication_context"]
        self.assertEqual(self.browser.checkout_payment_authentication(context), {"active": True, "challenge": True})
        for changed in ({"tab_id": "other", "payment_id": "42"}, {"tab_id": "original", "payment_id": "43"}):
            self.assertIsNone(self.browser.checkout_payment_authentication(changed))
        expected = {"account_reference_digest": hashlib.sha256(b"123").hexdigest(), "receipt_address": "Testgatan 1"}
        order = {"currency": "SEK", "orderNumber": "7391", "grossAmount": 121.95}
        self.assertEqual(self.browser.read_order_binding("7391", order, expected_binding=expected), expected)
        self.assertEqual(len(self.writes), 1)
        for key, value in (("url", self.receipt["url"]+"?other=1"), ("address", "Annangatan 1"),
                           ("order_number", "7392"), ("signed_in", False), ("total", "121,94 kr")):
            with self.subTest(key=key):
                original = self.receipt[key]
                self.receipt[key] = value
                with self.assertRaises(HouseholdError):
                    self.browser.read_order_binding("7391", order, expected_binding=expected)
                self.receipt[key] = original

    def test_refuses_drift_or_wrong_store_before_permit(self):
        initial = deepcopy(self.observation)
        review = self.browser.review_checkout(self.cart)
        for key, changed in (
                ("signed_in", False), ("available", False), ("new_order", False),
                ("url", "https://oda.com/no/checkout/confirm/"), ("address", "Other 1"),
                ("address_edit_urls", [ACCOUNT+"edit/124/"]), ("account_url", "https://oda.com/no/account/delivery/"),
                ("masked_card", "•••• 8765"), ("delivery", "Lör 12. sep 10:00 - 12:00"),
                ("pay_controls", ["Bekräfta och betala 121,94 kr"]),
                ("amount_rows", self.observation["amount_rows"][:-1]+[{"label":"Totalt inkl. moms","value":"121,95 NOK"}]),
                ("amount_rows", self.observation["amount_rows"]+[{"label":"Extra","value":"0,00 kr"}]),
                ("items", [{**self.observation["items"][0], "product_id":"4695"}])):
            with self.subTest(key=key, value=changed):
                self.observation = {**initial, key: changed}
                callback = Mock()
                with self.assertRaises(CheckoutPreconditionError):
                    self.browser.submit_checkout(self.cart, review, callback)
                callback.assert_not_called()
                self.assertFalse(self.writes)

    def checkout_household(self):
        from test_meal_concierge_mathem import MathemGuardedCheckoutTests

        fixture = MathemGuardedCheckoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.shop.provider = "mathem"
        self.observation["address"] = self.receipt["address"] = fixture.cart["deliveryAddress"]
        self.receipt.update(order_number="123456", url=SITE + "account/orders/123456/")
        original_call = fixture.shop.call

        def app_call(tool, arguments, **kwargs):
            if tool == "get_delivery_addresses":
                return {"result": [{"id": 123, "address": fixture.cart["deliveryAddress"], "isSelected": True}]}
            return original_call(tool, arguments, **kwargs)

        fixture.shop.call = app_call
        return fixture

    def test_private_bank_handoff_resumes_original_confirmation_after_restart(self):
        from core import StateStore
        from dots_mathem import MathemApplication

        fixture = self.checkout_household()
        fixture.shop.finish_browser_frame = Mock()
        browser = DotsMathemBrowser(fixture.shop, self.exchange, tab_id="original")
        app = MathemApplication(fixture.store, fixture.shop, browser)
        prepared = app.handle({"operation": "checkout", "action": "prepare"})
        confirmation = {"operation": "checkout", "confirmation_id": prepared["confirmation_id"]}
        challenge = app.handle({**confirmation, "action": "confirm"})
        self.assertTrue(challenge["authentication_required"])
        self.assertFalse(challenge["retry_allowed"])
        for text in ("Return control", "Waiting for you", "Klar", "checkout.reconcile", "original confirmation_id"):
            self.assertIn(text, challenge["next"])
        self.assertNotIn("Use authenticate", challenge["next"])
        self.assertIn("Keep BankID and bank credentials out of chat", challenge["next"])
        self.assertIn("Return control", self.writes[0]["instructions"])

        restarted = MathemApplication(StateStore(fixture.root / "state", fixture.store.config), fixture.shop, browser)
        reconcile = {**confirmation, "action": "reconcile"}
        self.auth["challenge_visible"] = False
        for url, expected in ((self.outcome, "awaiting_outcome"), (CHECKOUT, "unavailable")):
            self.auth["url"] = url
            unknown = restarted.handle(reconcile)
            self.assertEqual(unknown["authentication_status"], expected)
            self.assertFalse(unknown["confirmed"])
            self.assertFalse(unknown["authentication_required"])
            self.assertNotIn("Return control", unknown["next"])
            self.assertIn("fresh command UUID", unknown["next"])
            self.assertIn("original confirmation_id", unknown["next"])
        fixture.shop.orders.append(fixture.order())
        fixture.shop.tracking = "paid_and_modifiable"
        fixture.shop.cart = {"items": [], "subtotal": 0, "delivery": None}
        self.assertTrue(restarted.handle(reconcile)["confirmed"])
        self.assertIsNone(fixture.store.read()["pending_checkout"])
        self.assertEqual(len(self.writes), 1)

    def test_application_journals_a_lost_click_then_reconciles_only_the_paid_original_order(self):
        from service import Application
        from core import StateStore

        fixture = self.checkout_household()

        def interrupted_exchange(operation, arguments, *, deadline=None, write=False):
            if write:
                self.assertEqual(fixture.store.read()["pending_checkout"]["status"], "clicking")
                self.writes.append(operation)
                raise HouseholdError("lost final browser response")
            return self.exchange(operation, arguments, deadline=deadline, write=False)

        browser = DotsMathemBrowser(fixture.shop, interrupted_exchange, tab_id="original")
        app = Application(fixture.store, fixture.shop, browser)
        prepared = app.handle({"operation": "checkout", "action": "prepare"})
        confirm = {"operation": "checkout", "action": "confirm", "confirmation_id": prepared["confirmation_id"]}
        with self.assertRaisesRegex(HouseholdError, "lost final browser response"):
            app.handle(confirm)
        self.assertEqual(fixture.store.read()["pending_checkout"]["status"], "uncertain")
        restarted = Application(StateStore(fixture.root / "state", fixture.store.config), fixture.shop, browser)
        reconcile = {**confirm, "action": "reconcile"}
        self.assertFalse(restarted.handle(reconcile)["confirmed"])
        fixture.shop.orders.append(fixture.order())
        fixture.shop.tracking = "paid_and_modifiable"
        fixture.shop.cart = {"items": [], "subtotal": 0, "delivery": None}
        self.receipt["total"] = "121,94 kr"
        self.assertFalse(restarted.handle(reconcile)["confirmed"])
        self.receipt["total"] = "121,95 kr"
        self.assertTrue(restarted.handle(reconcile)["confirmed"])
        self.assertEqual(self.writes, ["mathem_checkout_submit"])

    def test_changed_observation_after_dispatch_is_uncertain(self):
        real_exchange = self.browser.exchange

        def changed_reply(operation, arguments, *, deadline=None, write=False):
            reply = real_exchange(operation, arguments, deadline=deadline, write=write)
            if write:
                reply["before_click"]["items"][0]["quantity"] = True
            return reply

        self.browser.exchange = changed_reply
        review = self.browser.review_checkout(self.cart)
        with self.assertRaisesRegex(HouseholdError, "uncertain outcome") as result:
            self.browser.submit_checkout(self.cart, review, lambda: None)
        self.client.finish_browser_frame.assert_not_called()
        self.assertNotIsInstance(result.exception, CheckoutPreconditionError)
        self.assertEqual(len(self.writes), 1)

    def test_only_original_definitive_refusal_can_release_dispatch_guard(self):
        original = self.browser.exchange
        refused = {"clicked": False, "url": CHECKOUT, "before_click": self.observation,
                   "owner_handoff_started": False, "host_result": "blocked_before_dispatch"}
        review = self.browser.review_checkout(self.cart)
        for changes, safe in (({}, True), ({"owner_handoff_started": True}, False),
                              ({"host_result": "timeout"}, False), ({"url": SITE}, False),
                              ({"before_click":{**self.observation, "available":False}}, False)):
            with self.subTest(changes=changes):
                def exchange(operation, arguments, *, deadline=None, write=False):
                    return {**refused, **changes} if write else original(operation, arguments, deadline=deadline)
                self.browser.exchange = exchange
                with self.assertRaises(HouseholdError) as error:
                    self.browser.submit_checkout(self.cart, review, lambda: None)
                self.assertEqual(isinstance(error.exception, CheckoutPreconditionError), safe)
                self.assertEqual(self.client.finish_browser_frame.called, safe)
                self.client.finish_browser_frame.reset_mock()

    def test_unknown_or_external_page_only_marks_outcome_unresolved(self):
        self.outcome = "https://oda.com/no/checkout/threeDS/?paymentId=42"
        review = self.browser.review_checkout(self.cart)
        self.assertEqual(self.browser.submit_checkout(self.cart, review, lambda: None), {"authentication_unresolved": True})
        self.assertEqual(len(self.writes), 1)
        with self.assertRaises(CheckoutPreconditionError):
            self.browser.submit_checkout(self.cart, review)
        self.assertEqual(len(self.writes), 1)


if __name__ == "__main__":
    unittest.main()

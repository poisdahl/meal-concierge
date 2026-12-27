"""Synthetic browser observations for optional new-order Vipps evidence."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import HouseholdError
from oda_browser import CHECKOUT_URL, VIPPS_POST_GATEWAY_MARGIN, OdaBrowser


class VippsOrderEvidenceTests(unittest.TestCase):
    gateway = "https://payments.example/hosted/synthetic"
    ready = {"identity": True, "ready": True, "sent": False, "expired": False,
             "fillable": True, "phone_matches": True}
    post = {"mode": {"type": "confirm"}, "primaryPayment": {"methodId": 25, "paymentMethodData": {}}}
    response = {"type": "payments-providers-vipps", "params": {"orderNumber": "order-1"}, "url": gateway}

    def setUp(self):
        self.browser = OdaBrowser.__new__(OdaBrowser)
        self.browser.vipps_phone_number = "90000000"
        self.browser._checkout_deadline = 100.0
        self.browser._settle = lambda _: self.fail("no waiting or retry expected")
        self.clock = 1.0
        self.enterContext(patch("oda_browser.time.monotonic", side_effect=lambda: self.clock))
        self.tab = "owned"
        self.url = self.gateway
        self.row = {"method": "POST", "url": "https://oda.com/api/v1/checkout/pay/",
                    "requestId": "current", "timestamp": 2, "status": 200}
        self.request = {**self.row, "postData": json.dumps(self.post), "responseBody": json.dumps(self.response)}
        self.prior = [{**self.row, "requestId": "prior", "timestamp": 1}]
        self.new = [self.row]
        self.trace = []
        self.after_lookup = lambda: None
        self.browser._invoke = self.invoke
        self.browser._eval = self.evaluate

    def invoke(self, *args):
        if args == ("tab", "list"):
            return {"tabs": [{"tabId": self.tab, "active": True}]}
        if args == ("network", "requests", "--filter", "/api/v1/checkout/pay/", "--method", "POST"):
            self.trace.append("list")
            return {"requests": self.prior + (self.new if "checkout" in self.trace else [])}
        if args == ("network", "request", "current"):
            self.trace.append("detail")
            self.after_lookup()
            return deepcopy(self.request)
        if args == ("get", "url"):
            return {"url": self.url}
        if args == ("get", "box", "[data-oda-household-vipps-next]"):
            return {"x": 10, "y": 20, "width": 30, "height": 40}
        if args in (("scrollintoview", "[data-oda-household-vipps-next]"),
                    ("mouse", "move", "25", "40"), ("mouse", "down"), ("mouse", "up")):
            if args == ("mouse", "down"):
                self.trace.append("next")
            return {}
        self.fail("Unexpected browser operation")

    def evaluate(self, script):
        if "checkout" not in self.trace:
            self.trace.append("checkout")
            return {"clicked": True}
        return {"sent": True} if "next" in self.trace else dict(self.ready)

    def dispatch(self, captured=False):
        expected = {"tab_id": "owned", "expected_total": 4550, "order_id": None,
                    "gateway_url_digest": hashlib.sha256(self.gateway.encode()).hexdigest()}
        if captured:
            expected["pay_response_order_id"] = "order-1"

        def retain(context):
            self.trace.append("gateway")
            self.assertEqual(context, expected)

        def before_request(context):
            self.trace.append("request")
            self.assertEqual(context, expected)

        result = self.browser._click_checkout_submit(
            4550, CHECKOUT_URL, lambda: self.trace.append("journal"),
            expected_product_count=1, expected_amounts={"product_subtotal": 26.5, "delivery_price": 19,
                "discounts": None, "deposits": None, "bags": None, "other_fees": None, "provider_total": 45.5},
            review_surface=("surface", {"payment_display": "Vipps"}), authentication_expected=False,
            on_vipps_gateway=retain, before_vipps_request=before_request)
        self.assertEqual(result, {"vipps_request_sent": True, "vipps_request_context": expected})
        self.assertEqual([event for event in self.trace if event not in ("list", "detail")],
                         ["journal", "checkout", "gateway", "request", "next"])
        return expected

    def test_only_the_new_exact_response_reaches_both_callbacks_and_gateway_observation(self):
        context = self.dispatch(captured=True)
        self.assertEqual(self.trace, ["list", "journal", "checkout", "list", "detail", "gateway", "request", "next"])
        self.assertEqual(self.browser._checkout_deadline, 100.0)
        with patch.object(self.browser, "_select_payment_tab", return_value=True), \
                patch("oda_payment_switch.native_vipps_request_state", return_value={"status": "sent"}):
            self.assertEqual(self.browser.checkout_vipps_request_state(context), {"status": "sent"})
            for change in ({"order_id": "other"}, {"pay_response_order_id": "../bad"}):
                self.assertEqual(self.browser.checkout_vipps_request_state({**context, **change}), {"status": "unknown"})

    def test_missing_or_ambiguous_observation_does_not_change_the_gateway_flow(self):
        for rows in ([], [self.row, {**self.row, "requestId": "another"}], [{**self.row, "status": 500}]):
            with self.subTest(count=len(rows)):
                self.trace.clear()
                self.new = rows
                self.dispatch()
                self.assertNotIn("detail", self.trace)
        self.new = [self.row]
        for change in ({"responseBody": None}, {"responseBody": "{"}, {"postData": "{}"},
                       {"requestId": "prior"}, {"timestamp": 1}, {"status": 429},
                       {"url": "https://example.test/api/v1/checkout/pay/"}, {"method": "GET"}):
            with self.subTest(field=next(iter(change))), patch.dict(self.request, change):
                self.trace.clear()
                self.dispatch()
                self.assertEqual(self.trace.count("detail"), 1)

    def test_unavailable_baseline_never_reads_an_old_response(self):
        with patch.object(self.browser, "_oda_card_request_fence", side_effect=HouseholdError("unavailable")):
            self.dispatch()
        self.assertNotIn("list", self.trace)
        self.assertNotIn("detail", self.trace)

    def test_other_payments_incomplete_or_conflicting_redirects_never_supply_an_order(self):
        for change in ({"mode": {"type": "retry", "orderNumber": "order-1"}},
                       {"mode": {"type": "confirm", "orderNumber": "order-1"}},
                       {"primaryPayment": {"methodId": 12, "paymentMethodData": {}}},
                       {"primaryPayment": {"methodId": "25", "paymentMethodData": {}}},
                       {"primaryPayment": {"methodId": 25}}):
            with self.subTest(field=next(iter(change))), patch.dict(self.request, postData=json.dumps({**self.post, **change})):
                self.trace.clear()
                self.dispatch()
        for change in ({"type": "checkout-payment-retry"}, {"url": self.gateway + "-different"},
                       {"params": {"orderNumber": 123}}, {"params": {"orderNumber": "a/b"}},
                       {"params": {"orderNumber": "order-1", "orderChangeId": 2}}):
            with self.subTest(field=next(iter(change))), patch.dict(self.request, responseBody=json.dumps({**self.response, **change})):
                self.trace.clear()
                self.dispatch()
        self.trace.clear()
        self.request["responseBody"] = json.dumps(self.response).replace(
            '"orderNumber":', '"orderNumber": "other", "orderNumber":')
        self.dispatch()

    def test_changed_tab_or_gateway_during_capture_cannot_supply_an_id_or_trigger_next(self):
        for field, replacement in (("tab", "other"), ("url", self.gateway + "-other")):
            with self.subTest(field=field):
                self.trace.clear()
                self.tab, self.url = "owned", self.gateway
                self.after_lookup = lambda: setattr(self, field, replacement)
                with self.assertRaises(HouseholdError):
                    self.dispatch()
                self.assertIn("gateway", self.trace)
                self.assertNotIn("next", self.trace)

    def test_optional_reads_preserve_deadlines_and_never_retry(self):
        deadline = self.clock + VIPPS_POST_GATEWAY_MARGIN + 0.5
        self.browser._checkout_deadline = deadline
        self.dispatch()
        self.assertNotIn("list", self.trace)
        self.assertEqual(self.browser._checkout_deadline, deadline)
        self.trace.clear()
        self.browser._checkout_deadline = 100.0

        def timeout():
            self.assertLess(self.browser._checkout_deadline, 100.0 - VIPPS_POST_GATEWAY_MARGIN)
            self.clock = self.browser._checkout_deadline
            raise HouseholdError("Observation timed out")

        self.after_lookup = timeout
        self.dispatch()
        self.assertEqual(self.trace.count("detail"), 1)
        self.assertEqual(self.browser._checkout_deadline, 100.0)

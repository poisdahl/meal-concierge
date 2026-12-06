"""Mathem cancellation through the Dot's bound tab and ordinary order journal."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import time
import unittest
from unittest.mock import Mock

from core import CancellationPreconditionError, HouseholdError
import dots_mathem as native
from dots_mathem_checkout import DotsMathemBrowser, SITE
import test_dots_mathem_checkout as checkout_fixtures


def cancellation_observation(receipt, delivery):
    return {
        "receipt": deepcopy(receipt),
        "delivery_lines": [delivery],
        "openers": [{"label": "Avbryt beställningen", "haspopup": "dialog", "expanded": "false"}],
    }


def cancellation_dialog():
    return {"text": "Är du säker på att du vill avbryta din beställning? Du kan inte ångra detta Nej, avboka inte Avboka min beställning",
            "buttons": ["Nej, avboka inte", "Avboka min beställning"]}


class CancellationTests(unittest.TestCase):
    def setUp(self):
        page = checkout_fixtures.CheckoutTests()
        page.setUp()
        self.addCleanup(page.doCleanups)
        self.fixture = page.checkout_household()
        self.shop = self.fixture.shop
        self.shop.finish_browser_frame = Mock()
        self.shop.orders.append(self.fixture.order())
        self.shop.tracking = "paid_and_modifiable"
        self.receipt = page.receipt
        self.observation = cancellation_observation(self.receipt, self.fixture.order()["deliverySlotDisplay"])
        self.writes = []
        self.lose_reply = False
        self.dialog = cancellation_dialog()
        self.final_clicks = 0
        self.untrustworthy_ack = False
        self.browser = DotsMathemBrowser(self.shop, self.exchange, tab_id="original")
        self.app = native.MathemApplication(self.fixture.store, self.shop, self.browser)

    def exchange(self, operation, args, *, deadline=None, write=False):
        if operation == "mathem_cancel_review":
            self.assertFalse(write)
            self.assertIn("Leave the opener closed", args["instructions"])
            self.assertNotIn("expected_dialog", args)
            self.assertEqual(args["url"], self.receipt["url"])
            return deepcopy(self.observation)
        if operation == "mathem_receipt":
            self.assertFalse(write)
            return deepcopy(self.receipt)
        self.assertTrue(write)
        self.assertEqual(operation, "mathem_cancel_submit")
        self.assertEqual(args["order_id"], "123456")
        self.assertEqual(args["approved_observation"], self.observation)
        self.writes.append(args)
        self.assertEqual(args["expected_dialog"], cancellation_dialog())
        observed = {"before_open": deepcopy(self.observation), "dialog": deepcopy(self.dialog)}
        if self.dialog != args["expected_dialog"] and not self.untrustworthy_ack:
            return {**observed, "clicked": False, "url": self.receipt["url"],
                    "host_result": "dialog_mismatch_before_dispatch", "owner_handoff_started": False}
        self.final_clicks += 1
        self.shop.tracking = "cancelled"
        if self.lose_reply:
            raise HouseholdError("Lost cancellation click receipt")
        return {"clicked": True, **observed}

    def request(self, action, **fields):
        request = {"operation": "orders", "action": action, **fields}
        native.validate_request(request)
        return self.app.handle(request)

    def test_original_receipt_and_explicit_single_confirm(self):
        prepared = self.request("cancel_prepare", order_id="123456")
        self.assertTrue(prepared["available"])
        self.assertEqual(prepared["consequence"], "Expected Mathem warning: Är du säker på att du vill avbryta din beställning? Du kan inte ångra detta")
        self.assertFalse(self.writes)
        original = {"order_id": "123456", "confirmation_id": prepared["confirmation_id"]}
        result = self.request("cancel_confirm", **original)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["payment_resolution"], {"authorization_release": "unknown", "refund": "unknown"})
        self.assertTrue(self.request("cancel_reconcile", **original)["idempotent"])
        for action in ("cancel_confirm", "cancel_reconcile"):
            with self.assertRaises(HouseholdError):
                self.request(action, **{**original, "order_id": "987654"})
        self.assertEqual(len(self.writes), 1)

    def test_lost_reply_readback_requires_original_account_and_target(self):
        prepared = self.request("cancel_prepare", order_id="123456")
        original = {"order_id": "123456", "confirmation_id": prepared["confirmation_id"]}
        self.lose_reply = True
        with self.assertRaisesRegex(HouseholdError, "Lost cancellation"):
            self.request("cancel_confirm", **original)
        self.assertEqual(self.fixture.store.read()["pending_cancellation"]["status"], "uncertain")
        with self.assertRaises(HouseholdError):
            native.handle(self.app, {"operation": "cart", "action": "clear"}, self.shop, "unused")
        with self.fixture.store.locked() as state:
            state["dots_mathem_live_write"] = {"operation": "mathem_cancel_submit",
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()}
        self.assertFalse(self.request("cancel_reconcile", **original)["cancelled"])
        with self.fixture.store.locked() as state:
            state["dots_mathem_live_write"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with self.assertRaises(HouseholdError):
            self.request("cancel_reconcile", **{**original, "order_id": "987654"})
        links = self.receipt["address_edit_urls"]
        self.receipt["address_edit_urls"] = [SITE + "account/delivery/edit/999/"]
        with self.assertRaises(HouseholdError):
            self.request("cancel_reconcile", **original)
        self.receipt["address_edit_urls"] = links
        self.assertTrue(self.request("cancel_reconcile", **original)["cancelled"])
        self.assertEqual(len(self.writes), 1)

    def test_changed_receipt_or_delivery_never_dispatches(self):
        for field, value in (("delivery_lines", ["Lör 12. sep 12:00 - 15:00"]),
                             ("openers", [{"label": "Avbryt beställningen", "haspopup": "", "expanded": "false"}]),
                             ("receipt", {**self.receipt, "total": "12,00 kr"}),
                             ("receipt", {**self.receipt, "order_number": "987654"}),
                             ("receipt", {**self.receipt, "address": "Annan adress 2"})):
            with self.subTest(field=field, value=value):
                saved = deepcopy(self.observation)
                prepared = self.request("cancel_prepare", order_id="123456")
                self.observation[field] = value
                with self.assertRaises(CancellationPreconditionError):
                    self.request("cancel_confirm", order_id="123456", confirmation_id=prepared["confirmation_id"])
                self.assertFalse(self.writes)
                self.observation = saved

    def test_changed_dialog_stops_inside_permit_before_any_final_click(self):
        for field, value in (("buttons", ["Avboka min beställning"]), ("text", "Du kan ångra detta")):
            with self.subTest(field=field):
                self.dialog = {**cancellation_dialog(), field: value}
                prepared = self.request("cancel_prepare", order_id="123456")
                confirmation = prepared["confirmation_id"]
                with self.assertRaises(CancellationPreconditionError):
                    self.request("cancel_confirm", order_id="123456", confirmation_id=confirmation)
                result = self.request("cancel_reconcile", confirmation_id=confirmation)
                self.assertEqual(result["status"], "not_dispatched")
                self.assertEqual(self.final_clicks, 0)
                self.assertEqual(self.shop.tracking, "paid_and_modifiable")
        self.assertEqual(len(self.writes), 2)

    def test_claimed_click_with_wrong_dialog_remains_uncertain(self):
        self.untrustworthy_ack = True
        self.dialog["buttons"] = ["some other button"]
        prepared = self.request("cancel_prepare", order_id="123456")
        with self.assertRaisesRegex(HouseholdError, "uncertain"):
            self.request("cancel_confirm", order_id="123456", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(self.fixture.store.read()["pending_cancellation"]["status"], "uncertain")
        self.shop.finish_browser_frame.assert_not_called()

    def test_expanded_opener_is_not_a_before_open_observation(self):
        prepared = self.request("cancel_prepare", order_id="123456")
        def expanded(op, args, **kwargs):
            result = self.exchange(op, args, **kwargs)
            if op == "mathem_cancel_submit":
                result["before_open"]["openers"][0]["expanded"] = "true"
            return result
        self.browser.exchange = expanded
        with self.assertRaisesRegex(HouseholdError, "uncertain"):
            self.request("cancel_confirm", order_id="123456", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(self.fixture.store.read()["pending_cancellation"]["status"], "uncertain")
        self.assertEqual(self.final_clicks, 1)

    def test_cancelled_receipt_with_changed_total_requires_current_matching_order(self):
        prepared = self.request("cancel_prepare", order_id="123456")
        original = {"order_id": "123456", "confirmation_id": prepared["confirmation_id"]}
        self.lose_reply = True
        with self.assertRaises(HouseholdError):
            self.request("cancel_confirm", **original)
        self.receipt["total"] = "0,00 kr"
        with self.assertRaisesRegex(HouseholdError, "total differs"):
            self.request("cancel_reconcile", **original)
        self.shop.orders[0]["grossAmount"] = 0
        terminal = self.request("cancel_reconcile", **original)
        self.assertTrue(terminal["cancelled"])
        self.assertEqual(terminal["payment_resolution"], {"authorization_release": "unknown", "refund": "unknown"})
        self.assertEqual(self.final_clicks, 1)

    def test_lost_or_interactive_review_never_gets_a_final_click_permit(self):
        self.observation["dialog"] = cancellation_dialog()
        with self.assertRaisesRegex(HouseholdError, "observations"):
            self.request("cancel_prepare", order_id="123456")
        self.browser.exchange = Mock(side_effect=HouseholdError("lost review"))
        with self.assertRaisesRegex(HouseholdError, "lost review"):
            self.request("cancel_prepare", order_id="123456")
        self.assertIsNone(self.fixture.store.read().get("pending_cancellation"))
        self.assertFalse(self.writes)

    def test_last_fresh_app_address_check_precedes_the_guard(self):
        prepared = self.request("cancel_prepare", order_id="123456")
        call = self.shop.call
        reads = []
        def changed_account(tool, arguments, **kwargs):
            reads.append(tool)
            if tool == "get_delivery_addresses" and reads.count(tool) == 2:
                return {"result": [{"id": 777, "isSelected": True, "address": self.receipt["address"]}]}
            return call(tool, arguments, **kwargs)
        self.shop.call = changed_account
        with self.assertRaises(CancellationPreconditionError):
            self.request("cancel_confirm", order_id="123456", confirmation_id=prepared["confirmation_id"])
        self.assertEqual(reads[-2:], ["order_tracking", "get_delivery_addresses"])
        self.assertFalse(self.writes)

    def test_no_opener_does_not_issue_a_confirmation(self):
        self.observation["openers"] = []
        self.assertFalse(self.request("cancel_prepare", order_id="123456")["available"])
        self.assertIsNone(self.fixture.store.read().get("pending_cancellation"))
        self.assertFalse(self.writes)

    def test_pending_cancellation_keeps_existing_delivery_address_guard(self):
        with self.fixture.store.locked() as state:
            state["pending_cancellation"] = {"status": "uncertain"}
        self.shop.config = {"selected_address_id": 123}
        with self.assertRaisesRegex(HouseholdError, "enrolled delivery address"):
            native.handle(self.app, {"operation": "delivery", "action": "options", "address_id": 999},
                          self.shop, "unused")
        self.assertFalse(self.writes)

    def test_unmodifiable_tracking_never_offers_cancellation(self):
        self.shop.tracking = "paid_and_not_modifiable"
        self.assertFalse(self.request("cancel_prepare", order_id="123456")["available"])
        self.assertIsNone(self.fixture.store.read().get("pending_cancellation"))
        self.assertFalse(self.writes)

    def test_callback_expiry_caps_the_original_write_frame(self):
        class Seen(Exception):
            pass

        frames = []
        def emit(frame):
            frames.append(frame)
            raise Seen()
        expiry = datetime.now(timezone.utc) + timedelta(seconds=2)
        with self.fixture.store.locked() as state:
            state["pending_cancellation"] = {"status": "clicking", "order_id": "123456", "expires_at": expiry.isoformat()}
        deadline = time.monotonic() + 90
        client = native.AttachedMathem({"browser_binding": {"tab_id": "original"}}, None, "test", emit=emit, deadline=deadline)
        client.store = self.fixture.store
        with self.assertRaises(Seen):
            client.browser_exchange("mathem_cancel_submit", {"order_id": "123456"}, deadline=deadline, write=True)
        self.assertLessEqual(datetime.fromisoformat(frames[0]["expires_at"]), expiry)

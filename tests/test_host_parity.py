"""Exercise the same checkout boundaries through synthetic host adapters."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import HouseholdError
from dots_mathem import MathemApplication
from dots_mathem_checkout import DotsMathemBrowser
import test_dots_mathem_checkout as mathem
import test_dots_session as meny
import test_hosted_oda_delivery as hosted
import test_meal_concierge as managed
import test_muse_native_flow as muse


class HostParityTests(unittest.TestCase):
    def fixture(self, case):
        fixture = case()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        return fixture

    def late_rule(self, call, term):
        review = call({"operation": "checkout", "action": "prepare"})
        call({"operation": "profile", "action": "update",
              "changes": {"diet": {"rules": [{"kind": "never_buy", "term": term}]}}})
        confirm = {"operation": "checkout", "action": "confirm"}
        changed = call({**confirm, "confirmation_id": review["confirmation_id"]})
        self.assertTrue(changed["reprepared"])
        self.assertFalse(changed["confirmed"])
        self.assertNotEqual(changed["confirmation_id"], review["confirmation_id"])
        blocked = call({**confirm, "confirmation_id": changed["confirmation_id"]})
        self.assertFalse(blocked["confirmed"])
        self.assertTrue(blocked["dietary_review_required"])
        self.assertTrue(any(f["blocked"] and f["kind"] == "never_buy" for f in blocked["findings"]))

    def mathem_checkout(self):
        fixture = self.fixture(mathem.CheckoutTests)
        household = fixture.checkout_household()
        browser = DotsMathemBrowser(household.shop, fixture.exchange, tab_id="original")
        return MathemApplication(household.store, household.shop, browser), fixture.writes

    @patch("service.now", new=lambda: managed.ODA_FIXTURE_NOW)
    def test_managed_oda_rechecks_existing_goods_after_profile_change(self):
        shop = self.fixture(managed.FlowTests)
        self.late_rule(shop.app.handle, "Fullkornspasta")
        self.assertEqual(shop.browser.checkout_clicks, 0)

    @patch("service.now", new=lambda: managed.ODA_FIXTURE_NOW)
    def test_dots_mathem_rechecks_existing_goods_after_profile_change(self):
        app, writes = self.mathem_checkout()
        self.late_rule(app.handle, "Pasta Fusilli")
        self.assertEqual(writes, [])

    def test_muse_oda_rechecks_existing_goods_after_profile_change(self):
        shop = self.fixture(muse.NativeFinancialFlowTests)
        self.late_rule(shop.rpc, "squash")
        self.assertEqual(shop.effects, [])

    @patch("service.now", new=lambda: managed.ODA_FIXTURE_NOW)
    def test_managed_oda_rejects_missing_selected_window(self):
        shop = self.fixture(managed.FlowTests)
        review = shop.app.handle({"operation": "checkout", "action": "prepare"})
        shop.oda.delivery_slots["slots"].pop(0)
        with self.assertRaisesRegex(HouseholdError, "selected delivery listing disagree"):
            shop.app.handle({"operation": "checkout", "action": "confirm", "confirmation_id": review["confirmation_id"]})
        self.assertEqual(shop.browser.checkout_clicks, 0)
        self.assertNotIn("select_delivery_slot", [tool for tool, _ in shop.oda.calls])

    @patch("service.now", new=lambda: managed.ODA_FIXTURE_NOW)
    def test_dots_mathem_rejects_unavailable_selected_window(self):
        app, writes = self.mathem_checkout()
        review = app.handle({"operation": "checkout", "action": "prepare"})
        app.provider_client.slots["slots"][0]["isUnavailable"] = True
        with self.assertRaisesRegex(HouseholdError, "Selected delivery slot is unavailable"):
            app.handle({"operation": "checkout", "action": "confirm", "confirmation_id": review["confirmation_id"]})
        self.assertEqual(writes, [])
        self.assertNotIn("select_delivery_slot", [tool for tool, _ in app.provider_client.calls])

    def test_hosted_oda_rejects_unavailable_selected_window_before_permit(self):
        shop = self.fixture(hosted.HostedOdaDeliveryTest)
        start = shop.step("begin_saved_card_checkout", slot_ref=hosted.SLOT, authorized_addresses=hosted.ADDRESS)
        review = shop.step("observe_delivery", **shop.checkout_observation(start))
        ready = shop.step("approve_saved_card_checkout", review_digest=review["review_digest"], approved_total_ore=4900)
        facts = shop.checkout_observation(ready, preflight=True)
        facts["slots"]["slots"][0]["isUnavailable"] = True
        with self.assertRaisesRegex(ValueError, "delivery slot or price is unavailable"):
            shop.step("observe_delivery", **facts)
        self.assertFalse(shop.step("status")["dispatch"])

    def test_dots_meny_rejects_a_window_lost_after_review(self):
        shop = self.fixture(meny.DotsSessionTests)
        shop.quantity = 1
        slot, live, host = shop.protected_delivery_host()
        code, prepared = shop.call({"operation": "delivery", "action": "prepare", "slot_ref": slot}, host=host)
        self.assertEqual(code, 0, prepared)
        live["empty_calendar"] = "verified"
        approval = {key: prepared["result"][key] for key in ("review_id", "review_digest")}
        code, result = shop.call({"operation": "delivery", "action": "select", "reservation_approved": True,
                                  **approval}, host=host)
        self.assertEqual(code, 1)
        self.assertIn("picker scope or rendered slots changed", result["error"])
        self.assertEqual(live["writes"], 0)

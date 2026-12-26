"""Synthetic review, permit and replay boundaries for native shopping."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import DEFAULT_PROFILE, HouseholdError
import hosted_oda_menu as planning
import test_dots_meny_checkout_retry as retry
import test_dots_session as meny
import test_hosted_oda_delivery as oda
import test_hosted_oda_library_cart as library


class NativeCheckoutDietTests(unittest.TestCase):
    def fixture(self, case):
        fixture = case()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def bound_oda(self):
        fixture = self.fixture(library.OrdinaryLibraryTests)
        profile = deepcopy(DEFAULT_PROFILE)
        binding = {"home": "/synthetic"}
        local = library.cart.read_private(fixture.state / library.cart.LIBRARY_BINDING)
        journal = library.shopping.decrypt(local, local["version"], fixture.current["text"].encode())
        journal["planning_source"] = binding
        library.shopping.publish(fixture.state, local, journal, local["version"], io.BytesIO(), io.StringIO())
        source = nullcontext(({}, {}, {"profile": profile}))
        self.enterContext(patch.object(planning, "planning_household", return_value=source))
        self.enterContext(patch.object(planning, "planning_identity", return_value=binding))
        return fixture.shop, profile["diet"]

    def test_oda_existing_goods_blocked_without_menu_and_handoff_cannot_skip_rules(self):
        shop, diet = self.bound_oda()
        diet["allergies_or_sensitivities"] = ["oats"]
        start = shop.start_vipps()
        with self.assertRaisesRegex(HouseholdError, "conflicts with a saved"):
            shop.step("observe_delivery", **shop.vipps_observation(start))
        self.assertEqual(shop.step("status")["status"], "delivery_read")
        shop.step("abort")
        start = shop.step("begin_checkout", operation="01010101-1111-2222-3333-444444444444",
                          slot_ref=oda.SLOT, authorized_addresses=oda.ADDRESS, payment_method="vipps")
        with self.assertRaisesRegex(HouseholdError, "conflicts with a saved"):
            shop.step("observe_delivery", operation=start["operation_id"], **shop.observation(
                start, cart=oda.snapshot(oda.selected_slot(), fee="29.00", total="49.00"),
                slot=oda.provider_slot(isSelected=True)))

    def test_oda_review_requires_exact_acknowledgement_and_current_profile(self):
        shop, diet = self.bound_oda()
        diet["rules"] = [{"kind": "allergy", "term": "peanut"}]
        start = shop.step("begin_saved_card_checkout", slot_ref=oda.SLOT, authorized_addresses=oda.ADDRESS)
        with patch.object(planning, "planning_identity", return_value={"home": "/other"}):
            with self.assertRaisesRegex(ValueError, "planning installation"):
                shop.step("observe_delivery", **shop.checkout_observation(start))
        disagree = shop.checkout_observation(start)
        disagree["checkout"]["rows"][0]["subtitle"] = "roasted peanut"
        with self.assertRaisesRegex(HouseholdError, "conflicts with a saved"):
            shop.step("observe_delivery", **disagree)
        review = shop.step("observe_delivery", **shop.checkout_observation(start))
        check = review["checkout_review"]["dietary_check"]
        self.assertEqual(check["review_product_ids"], ["515"])
        self.assertNotIn("peanut", str(review))
        approval = dict(review_digest=review["review_digest"], approved_total_ore=4900)
        for extra in ({}, {"dietary_review_digest": "0" * 64}):
            with self.assertRaisesRegex(HouseholdError, "dietary_review_digest"):
                shop.step("approve_saved_card_checkout", **approval, **extra)
        ready = shop.step("approve_saved_card_checkout", **approval, dietary_review_digest=check["assessment_digest"])
        observation = shop.checkout_observation(ready, preflight=True)
        diet["rules"][0]["term"] = "walnut"
        with self.assertRaisesRegex(ValueError, "approved Oda checkout changed"):
            shop.step("observe_delivery", **observation)
        self.assertFalse(shop.step("status")["dispatch"])
        diet["rules"][0]["term"] = "peanut"
        self.assertTrue(shop.step("observe_delivery", **observation)["dispatch"])
        with patch.object(planning, "planning_household", side_effect=AssertionError("recovery is independent")):
            shop.clock.return_value += timedelta(minutes=2)
            read = shop.step("recheck_checkout", confirmation=shop.checkout_confirmation("new"))
            self.assertFalse(read["dispatch"])
            ending = shop.step("observe_checkout_order", **shop.receipt_observation(read, "new"))
            self.assertEqual(ending["status"], "checkout_confirmed")

    def test_oda_addition_assesses_the_added_package(self):
        shop = self.fixture(oda.HostedOdaDeliveryTest)
        profile = deepcopy(DEFAULT_PROFILE)
        with patch.object(planning, "checkout_profile", return_value=profile):
            read = shop.start_addition()
            profile["diet"]["rules"] = [{"kind": "never_buy", "term": "spaghetti"}]
            with self.assertRaisesRegex(HouseholdError, "conflicts with a saved"):
                shop.step("observe_vipps_addition", **shop.addition_observation(read))
            self.assertFalse(shop.step("status")["dispatch"])

    def test_oda_addition_cannot_replace_an_excluded_title_by_reusing_the_same_id(self):
        shop = self.fixture(oda.HostedOdaDeliveryTest)
        profile = deepcopy(DEFAULT_PROFILE)
        with patch.object(planning, "checkout_profile", return_value=profile):
            shop.submit_vipps()
            shop.clock.return_value += timedelta(minutes=2)
            read = shop.step("recheck_checkout", confirmation=shop.checkout_confirmation("new"))
            shop.step("observe_checkout_order", **shop.receipt_observation(read, "new"))
            base, shop.identifier = shop.identifier, str(uuid4())
            read = shop.step("begin_vipps_addition", base_operation_id=base, product_id=515,
                             maximum_payable_ore=2000, authorized_addresses=oda.ADDRESS)
            profile["diet"]["rules"] = [{"kind": "never_buy", "term": "oats"}]
            facts = shop.addition_observation(read)
            facts["cart"]["groups"][0]["items"][0]["product"]["id"] = 515
            facts["checkout"]["rows"][0]["product_id"] = "515"
            with self.assertRaisesRegex(ValueError, "same ID"):
                shop.step("observe_vipps_addition", **facts)
            self.assertFalse(shop.step("status")["dispatch"])

    def test_unbound_oda_discloses_missing_profile(self):
        shop = self.fixture(oda.HostedOdaDeliveryTest)
        review = shop.step("observe_delivery", **shop.vipps_observation(shop.start_vipps()))
        self.assertEqual(review["checkout_review"]["dietary_check"]["scope"], "no_verified_profile")
        self.assertIn("owner's explicit approval", review["purchase_approval"]["instructions"])
        self.assertIn("were not checked", review["purchase_approval"]["instructions"])

    def test_oda_retry_checks_current_dietary_rules_after_receipt_reads(self):
        shop, diet = self.bound_oda()
        diet["rules"] = [{"kind": "never_buy", "term": "peanut"}]
        shop.submit_vipps()
        shop.clock.return_value += timedelta(minutes=1)
        diet["rules"].append({"kind": "never_buy", "term": "oats"})
        url = "https://oda.com/no/checkout/retry/?orderNumber=new"
        confirmation = shop.checkout_confirmation("new", url=url)
        read = shop.step("recheck_checkout", confirmation=confirmation)
        failed = shop.receipt_observation(read, "new", "unpaid_order")
        failed["browser"]["payment_label"] = "Betaling feilet"
        self.assertFalse(shop.step("observe_checkout_order", **failed)["dispatch"])
        end = {"attempt_id": shop.identifier, "browser_id": "cloud", "tab_id": "dedicated",
               "origin": "https://pay.vipps.no", "cancel_control": "Cancel payment and return to the webshop",
               "returned_url": url, "observed_at": confirmation["observed_at"],
               "direct_return_observed": True, "phone_request_never_called": True}
        read = shop.step("prepare_vipps_retry", approved_total_ore=4900,
                         gateway_end=end, retirement=shop.checkout_retirement())
        facts = shop.receipt_observation(read, "new", "unpaid_order")
        facts["browser"].update(tab_id="retry-tab", original_tab_retired=True, payment_label="Betaling feilet")
        facts["retry_checkout"] = {
            "url": url, "browser_id": "cloud", "tab_id": "retry-tab", "address_label": None,
            "delivery": facts["browser"]["delivery"], "observed_at": facts["observed_at"],
            "amount_rows": [row for row in shop.checkout_amount_rows() if row["label"] != "Delsum"],
            "payment": {"method": "vipps", "selected": True},
            "submit_control": {"label": "Betal med Vipps", "enabled": True, "count": 1},
            "rows": None, "warnings": []}
        with self.assertRaisesRegex(HouseholdError, "conflicts with a saved"):
            shop.step("observe_vipps_retry", **facts)
        self.assertFalse(shop.step("status")["dispatch"])

    def meny_with_rule(self, kind, term):
        shop = self.fixture(meny.DotsSessionTests)
        code, result = shop.call({"operation": "profile", "action": "update",
                                  "changes": {"diet": {"rules": [{"kind": kind, "term": term}]}}})
        self.assertEqual(code, 0, result)
        return shop

    def test_meny_blocks_an_existing_cart_item_and_order_addition(self):
        shop = self.meny_with_rule("never_buy", "oats")
        live, host = shop.native_checkout_host()
        for action in ("prepare_native", "prepare"):
            code, result = shop.call({"operation": "checkout", "action": action}, host=host)
            self.assertEqual(code, 1, result)
            self.assertIn("conflicts with a saved", str(result))
        self.assertEqual(live["merchant_clicks"], 0)
        shop = self.meny_with_rule("allergy", "pasta")
        begin, _, host = shop.meny_edit_host()
        code, started = shop.call(begin, host=host)
        self.assertEqual(code, 0, started)
        code, result = shop.call({"operation": "orders", "action": "change_review",
                                  "edit_id": started["result"]["edit_id"]}, host=host)
        self.assertEqual(code, 1, result)
        self.assertIn("conflicts with a saved", str(result))

    def test_meny_unresolved_items_need_specific_ack_and_replay_cannot_submit_twice(self):
        shop = self.fixture(retry.StoppedCheckoutTests)
        rules = [{"kind": "allergy", "term": "peanut"}]

        def add_rule(term):
            rules.append({"kind": "allergy", "term": term})
            result = shop.call({"operation": "setup", "action": "apply", "keep_current": False,
                                "changes": {"diet": {"rules": rules}}})
            self.assertTrue(result["ok"], result)

        add_rule("walnut")
        review = shop.call(shop.prepare)["result"]
        check = review["quote"]["dietary_check"]
        self.assertEqual(check["review_product_ids"], [meny.PRODUCT])
        self.assertNotIn("peanut", str(review))
        request = {"operation": "checkout", "action": "submit_native", "checkout_id": review["checkout_id"],
                   "review_digest": review["review_digest"], "approved_reservation_ore": 6900}
        self.assertFalse(shop.call(request)["ok"])
        self.assertFalse(shop.call({**request, "dietary_review_digest": "0" * 64})["ok"])
        request.update(dietary_review_digest=check["assessment_digest"])
        add_rule("cashew")
        self.assertIn("checkout changed", shop.call(request)["error"])
        self.assertEqual(shop.live["merchant_clicks"], 0)

        def submit(review, **kwargs):
            return shop.call({**request, "checkout_id": review["checkout_id"], "review_digest": review["review_digest"],
                              "dietary_review_digest": review["quote"]["dietary_check"]["assessment_digest"]}, **kwargs)

        review = shop.call(shop.prepare)["result"]
        identifier = str(uuid4())
        result = submit(review, identifier=identifier, host=shop.stop)
        self.assertEqual(result["result"]["status"], "checkout_not_submitted")
        options = {"retry_stopped_checkout": {"original_request_id": identifier, "checkout_id": review["checkout_id"],
                                              "merchant_call_id": shop.record()["permit"]["call_id"],
                                              "original_executor_stopped": True}}
        retry_review = shop.call(shop.prepare, options=options)["result"]
        self.assertFalse(shop.submit(retry_review)["ok"])
        self.assertTrue(submit(retry_review)["ok"])
        with self.assertRaises(ValueError):
            submit(retry_review)
        self.assertEqual(shop.live["merchant_clicks"], 1)

"""Complete managed retailer history without trusting an incomplete first page."""
from copy import deepcopy
from itertools import product
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import HouseholdError
from retail_history import MAX_PAGES, PAGE_SIZE, complete_history
from retail_order_evidence import listed_ids
import test_retail_checkout_attribution as retail
import test_oda_checkout_identity as vipps


def rows(start, count):
    return [{"orderNumber": str(i), "status": "delivered"} for i in range(start, start + count)]


class RetailHistoryTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.first = {"orders": rows(1, PAGE_SIZE), "page": 1, "size": PAGE_SIZE, "hasMore": True}

    def test_short_legacy_or_explicitly_complete_first_page_needs_no_read(self):
        for first in ({"orders": []}, {"orders": rows(1, 1)}, {**self.first, "hasMore": False}):
            self.assertEqual(complete_history(self.client, first, None), first)
        self.client.call.assert_not_called()

    def test_baseline_pages_share_a_deadline_and_keep_only_later_identities(self):
        before = deepcopy(self.first)
        self.client.call.side_effect = [
            {"orders": rows(21, PAGE_SIZE), "page": 2, "has_more": True, "nextPage": 3},
            {"orders": [{"order_number": "final", "status": "delivered"}], "page": 3, "hasNext": False}]
        with patch("retail_history.time.monotonic", return_value=10):
            result = complete_history(self.client, self.first, 50, baseline=True)
        self.assertEqual(self.first, before)
        self.assertEqual(self.client.call.call_args_list, [
            call("get_orders", {"page": 2, "size": 20}, deadline=50),
            call("get_orders", {"page": 3, "size": 20}, deadline=50)])
        self.assertEqual(result["orders"][:20], before["orders"])
        self.assertEqual(result["orders"][-1], {"orderNumber": "final"})
        self.assertTrue(all(set(row) == {"orderNumber"} for row in result["orders"][20:]))
        self.assertEqual(len(listed_ids(result)), 41)

    def test_fresh_reads_preserve_all_details_and_checkpoint_before_each_next_page(self):
        second = {"orders": rows(21, PAGE_SIZE), "hasMore": True}
        third = {"orders": [{"order_number": "41", "status": "cancelled", "deliveryAddressId": 8}],
                 "hasMore": False}
        checkpoint = Mock()
        self.client.call.side_effect = [second, third]
        result = complete_history(self.client, self.first, None, before_next=checkpoint)
        self.assertEqual(result["orders"], self.first["orders"] + second["orders"] + third["orders"])
        self.assertEqual(checkpoint.call_args_list, [
            call(set(map(str, range(1, 21)))), call(set(map(str, range(1, 41))))])

    def test_failed_checkpoint_stops_before_the_next_read(self):
        checkpoint = Mock(side_effect=HouseholdError("checkout changed"))
        with self.assertRaisesRegex(HouseholdError, "checkout changed"):
            complete_history(self.client, self.first, None, before_next=checkpoint)
        self.client.call.assert_not_called()

    def test_boolean_and_fractional_order_ids_are_not_provider_identities(self):
        for key, bad in product(("orderNumber", "order_number", "id"), (True, 12.5)):
            with self.subTest(key=key, bad=bad), self.assertRaises(HouseholdError):
                listed_ids({"orders": [{key: bad}]})

    def test_invalid_or_contradictory_first_page_never_advances(self):
        for bad in ({"page": True}, {"page": 2}, {"size": 10}, {"hasMore": 1}, {"nextPage": 1},
                    {"nextPage": 3}, {"hasNext": False}, {"orders": []}, {"orders": rows(1, 21)}):
            with self.subTest(bad=bad), self.assertRaises(HouseholdError):
                complete_history(self.client, {**self.first, **bad}, None)
        with self.assertRaises(HouseholdError):
            complete_history(self.client, {"orders": rows(1, PAGE_SIZE)}, None)
        self.client.call.assert_not_called()

    def test_overlapping_nonadvancing_missing_or_inconsistent_second_page_is_incomplete(self):
        for bad in ({"orders": rows(20, 2)}, {"orders": []}, {"page": 1}, {"nextPage": 2},
                    {"hasMore": None}, {"orders": [{"orderNumber": "21", "order_number": "22"}]}):
            self.client.call.return_value = {"orders": rows(21, 1), "hasMore": False, **bad}
            with self.subTest(bad=bad), self.assertRaises(HouseholdError):
                complete_history(self.client, self.first, None)
        self.client.call.return_value = {"orders": rows(21, 1)}
        with self.assertRaises(HouseholdError):
            complete_history(self.client, self.first, None)

    def test_deadline_and_page_cap_stop_infinite_history(self):
        with patch("retail_history.time.monotonic", return_value=10), self.assertRaises(HouseholdError):
            complete_history(self.client, self.first, 10)
        self.client.call.assert_not_called()
        self.client.call.side_effect = lambda tool, args, **kw: {
            "orders": rows(args["page"] * PAGE_SIZE, PAGE_SIZE), "hasMore": True}
        with self.assertRaisesRegex(HouseholdError, "page limit"):
            complete_history(self.client, self.first, None)
        self.assertEqual(self.client.call.call_count, MAX_PAGES - 1)

    def test_new_order_pushing_one_prior_receipt_onto_page_two_still_reconciles(self):
        case = retail.RetailCheckoutAttributionTests()
        for provider, count in product(case.providers, (PAGE_SIZE, PAGE_SIZE + 1)):
            with self.subTest(provider=provider, count=count), case.shopping(provider):
                original = case.shop.call
                history = rows(1, count)

                def paged(tool, arguments, **kwargs):
                    if tool != "get_orders":
                        return original(tool, arguments, **kwargs)
                    all_rows = case.shop.orders + history
                    start = (arguments["page"] - 1) * PAGE_SIZE
                    return {"orders": deepcopy(all_rows[start:start + PAGE_SIZE]),
                            "hasMore": start + PAGE_SIZE < len(all_rows)}

                with patch.object(case.shop, "call", side_effect=paged):
                    case.dispatch()
                    before = case.app.store.read()["pending_checkout"]["orders_before"]
                    self.assertEqual(len(listed_ids(before)), count)
                    self.assertTrue(all(set(row) == {"orderNumber"} for row in before["orders"][PAGE_SIZE:]))
                    case.shop.orders.append(case.receipt)
                    case.restart()
                    case.assert_only_matching_receipt()

    def test_second_page_conflict_blocks_an_otherwise_matching_receipt(self):
        case = retail.RetailCheckoutAttributionTests()
        with case.shopping("oda"):
            original = case.shop.call
            conflict = {}

            def paged(tool, arguments, **kwargs):
                if tool != "get_orders":
                    return original(tool, arguments, **kwargs)
                if arguments["page"] == 1:
                    return {"orders": rows(1, PAGE_SIZE), "hasMore": bool(case.shop.orders)}
                return {"orders": [{**case.receipt, **conflict}], "hasMore": False}

            with patch.object(case.shop, "call", side_effect=paged):
                case.dispatch()
                case.shop.orders.append(case.receipt)
                for conflict in ({"status": "cancelled"}, {"deliveryAddressId": 8}):
                    case.assert_held()
                conflict = {}
                case.assert_only_matching_receipt()

    def test_interrupted_second_page_cannot_forget_a_competitor_after_restart(self):
        case = retail.RetailCheckoutAttributionTests()
        with case.shopping("oda"):
            case.dispatch()
            original = case.shop.call

            def interrupted(tool, arguments, **kwargs):
                if tool != "get_orders":
                    return original(tool, arguments, **kwargs)
                if arguments["page"] == 1:
                    return {"orders": [{"orderNumber": "123457"}], "hasMore": True}
                raise HouseholdError("lost second page")

            with patch.object(case.shop, "call", side_effect=interrupted):
                case.assert_held()
            case.restart()
            self.assertEqual(case.app.store.read()["pending_checkout"]["retail_candidate_ids"], ["123457"])
            case.shop.orders.append(case.receipt)
            case.assert_held()

    def test_exact_vipps_response_needs_only_the_first_page_for_reconciliation(self):
        case = vipps.OdaCheckoutIdentityTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.submit()
        case.shop.tracking = "paid_and_modifiable"
        case.browser.vipps_request_state = "unknown"  # The owner left the gateway after payment.
        original = case.shop.call

        def truncated(tool, arguments, **kwargs):
            if tool == "get_orders":
                self.assertEqual(arguments["page"], 1)
                return {"orders": deepcopy(case.shop.orders), "hasMore": True}
            return original(tool, arguments, **kwargs)

        with patch.object(case.shop, "call", side_effect=truncated):
            self.assertEqual(case.checkout()["order_id"], "new-order")
        self.assertEqual(case.phone_requests, 1)

    def test_rejected_page_cannot_hide_a_competing_order_after_restart(self):
        case = retail.RetailCheckoutAttributionTests()
        for provider, invalid in product(case.providers, ("overlap", "contradiction", "incomplete", "duplicate")):
            with self.subTest(provider=provider, invalid=invalid), case.shopping(provider):
                case.dispatch()
                target = case.receipt["orderNumber"]
                rival = {"orderNumber": "other"}
                first = {"orders": [case.receipt], "hasMore": True}
                pages = {
                    "overlap": [first, {"orders": [case.receipt, rival], "hasMore": False}],
                    "contradiction": [{"orders": [case.receipt, rival], "hasNext": False, "hasMore": True}],
                    "incomplete": [first, {"orders": [rival]}],
                    "duplicate": [{"orders": [case.receipt, rival, rival], "hasMore": False}],
                }[invalid]
                with patch.object(case.shop, "call", side_effect=pages) as read, self.assertRaises(HouseholdError):
                    case.checkout("reconcile", confirmation_id=case.token)
                self.assertEqual([c.args[0] for c in read.call_args_list], ["get_orders"] * len(pages))
                case.restart()
                pending = case.app.store.read()["pending_checkout"]
                self.assertCountEqual(pending["retail_candidate_ids"], [target, "other"])
                case.shop.orders.append(case.receipt)
                case.assert_held()
                case.shop.orders.append({**case.receipt, **rival, "deliveryDate": "2026-09-19",
                                         "deliverySlotDisplay": "2026-09-19 09:00 - 12:00"})
                case.assert_only_matching_receipt()

    def test_incomplete_legacy_baseline_cannot_attribute_an_older_identical_receipt(self):
        case = retail.RetailCheckoutAttributionTests()
        for provider, retained in product(case.providers, (True, False)):
            with self.subTest(provider=provider, retained=retained), case.shopping(provider):
                case.dispatch()
                case.shop.orders.append(case.receipt)
                for baseline in ({"orders": [], "hasMore": True}, {"orders": rows(1, PAGE_SIZE)},
                                 {"orders": [], "page": 2, "hasMore": False}, {"orders": [], "size": 1}):
                    with case.app.store.locked() as state:
                        pending = state["pending_checkout"]
                        pending["orders_before"] = baseline
                        if retained:
                            pending["unpaid_order_id"] = case.receipt["orderNumber"]
                    case.restart()
                    before = case.app.store.read()
                    result = case.checkout("reconcile", confirmation_id=case.token)
                    self.assertFalse(result["confirmed"])
                    self.assertTrue(result["payment_replacement_blocked"])
                    self.assertEqual(result["checkout_recovery"]["order_evidence"], "incomplete_baseline")
                    workflow = case.app.handle({"operation": "status"})["workflow"]
                    self.assertEqual(workflow["checkout_recovery"], result["checkout_recovery"])
                    self.assertIn("incomplete", workflow["next_action"]["reason"])
                    with self.assertRaisesRegex(HouseholdError, "Incomplete merchant history"):
                        case.checkout("prepare", recovery=True)
                    if provider == "oda":
                        held = case.checkout("review_retirement", confirmation_id=case.token)
                        self.assertFalse(held["retirement_available"])
                        self.assertEqual(held["reason"], "incomplete_baseline")
                    self.assertEqual(case.app.store.read(), before)
                    self.assertEqual(case.browser.checkout_clicks, case.clicks)

    def test_payment_response_can_resolve_incomplete_legacy_history(self):
        case = vipps.OdaCheckoutIdentityTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.submit(None)
        with case.app.store.locked() as state:
            state["pending_checkout"]["orders_before"]["hasMore"] = True
        case.shop.tracking = "delivered"
        self.assertFalse(case.checkout()["confirmed"])
        with patch.object(case.browser, "checkout_vipps_order_id", create=True, return_value="new-order"):
            self.assertEqual(case.checkout()["order_id"], "new-order")
        self.assertEqual(case.phone_requests, 1)

    def test_bare_internal_id_is_not_a_baseline_order_number(self):
        case = retail.RetailCheckoutAttributionTests()
        for provider in case.providers:
            with self.subTest(provider=provider), case.shopping(provider):
                case.shop.orders.append({"id": "internal"})
                with self.assertRaises(HouseholdError):
                    case.checkout("prepare")
                self.assertEqual(case.browser.checkout_clicks, 0)
                self.assertIsNone(case.app.store.read()["pending_checkout"])

    def test_unidentifiable_or_excess_competitors_retain_a_bounded_hold(self):
        case = retail.RetailCheckoutAttributionTests()
        for provider, invalid in product(case.providers, ("conflict", "unreadable", "internal_id", "oversize")):
            with self.subTest(provider=provider, invalid=invalid), case.shopping(provider):
                case.dispatch()
                extras = {"conflict": [{"orderNumber": "other", "order_number": "different"}],
                          "internal_id": [{"id": "internal"}],
                          "unreadable": [None, {"orderNumber": "plausible"}],
                          "oversize": rows(1, PAGE_SIZE * MAX_PAGES + 5)}[invalid]
                page = {"orders": [case.receipt, *extras], "hasMore": False}
                with patch.object(case.shop, "call", return_value=page), self.assertRaises(HouseholdError):
                    case.checkout("reconcile", confirmation_id=case.token)
                case.restart()
                pending = case.app.store.read()["pending_checkout"]
                self.assertTrue(pending["candidate_binding_ambiguous"])
                self.assertLessEqual(len(pending["retail_candidate_ids"]), PAGE_SIZE * MAX_PAGES)
                if invalid == "unreadable":
                    self.assertIn("plausible", pending["retail_candidate_ids"])
                if invalid == "internal_id":
                    self.assertEqual(pending["retail_candidate_ids"], [case.receipt["orderNumber"]])
                case.shop.orders.append(case.receipt)
                case.assert_held()
                self.assertTrue(case.app.store.read()["pending_checkout"]["candidate_binding_ambiguous"])

    def test_overlapping_baseline_stops_before_dispatch(self):
        case = retail.RetailCheckoutAttributionTests()
        with case.shopping("oda"):
            original = case.shop.call

            def repeated(tool, arguments, **kwargs):
                if tool == "get_orders":
                    return {"orders": rows(1, PAGE_SIZE), "hasMore": True}
                return original(tool, arguments, **kwargs)

            with patch.object(case.shop, "call", side_effect=repeated), self.assertRaises(HouseholdError):
                case.checkout("prepare")
            self.assertEqual(case.browser.checkout_clicks, 0)
            self.assertIsNone(case.app.store.read()["pending_checkout"])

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

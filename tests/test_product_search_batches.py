"""Native search batches preserve exact query/size identity."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import HouseholdError
from product_observations import IncompleteProductBatch, normalize_retail_product_search_batch
from retail_mcp import RetailMcpClient


def batch(query, ref):
    return {"query": query, "hasMore": True, "products": [{"id": ref, "name": query,
        "description": "500 g", "price": "10.00", "unitPrice": "20.00", "unitName": "kilogram",
        "availability": {"isAvailable": True}}]}


class ProductBatchTests(unittest.TestCase):
    def test_requested_purchase_markers_require_consistent_exact_booleans_per_returned_id(self):
        client = RetailMcpClient("/unused")
        args = {"queries": ["oats"], "size": 9}
        rows = [{"id": i, "name": "Oats", "price": "4.00"} for i in range(1, 11)]
        for row, value in zip(rows, [True, False, None, 1, 0, "false", True, True]):
            row["previously_bought"] = value
        rows.extend([{**rows[6], "previously_bought": False}, {"id": 8, "name": "Oats", "price": "4.00"}])

        def read(rows, **kwargs):
            page = {"query": "oats", "has_more": False, "products": rows}
            return client._normalize_result("product_search", args, {"result": [page]}, **kwargs)["products"]

        original = deepcopy(rows)
        marked = read(rows, include_previously_bought=True)
        self.assertEqual([p["product_id"] for p in marked], list(range(1, 10)))
        self.assertIs(marked[0].pop("previously_bought"), True)
        self.assertIs(marked[1].pop("previously_bought"), False)
        self.assertTrue(all("previously_bought" not in p for p in marked))
        self.assertEqual(rows, original)
        for product in read(rows):
            self.assertNotIn("previously_bought", product)
        for extra in ({"previouslyBought": True}, {"price": "5.00"}):
            with self.assertRaises(HouseholdError):
                read([*rows, {**rows[0], **extra}], include_previously_bought=True)

    def test_purchase_markers_cannot_change_planning_or_escape_in_provider_records(self):
        from product_planner import product_plan_digest
        client = RetailMcpClient("/unused")
        args = {"queries": ["oats"], "size": 5}
        page = batch("oats", 1)
        product = page["products"][0]
        digests = set()
        for flag in (True, False, None):
            product["previouslyBought"] = flag
            result = client._normalize_result("product_search", args, {"result": [page]})
            self.assertNotIn("previously", str(result))
            digests.add(product_plan_digest({"requirements": [{"observation": result}]}))
            shown = client._normalize_result("product_search", args, {"result": [page]},
                                             include_previously_bought=True)
            self.assertIs(shown["products"][0].get("previously_bought"), flag)
            for tool in ("get_cart", "get_order", "get_orders", "likely_to_buy"):
                reply = client._normalize_result(tool, {}, {"items": [product, {"previously_bought": flag}]})
                self.assertNotIn("previously", str(reply))
        self.assertEqual(len(digests), 1)

    def test_oda_snake_case_search_validates_then_limits_single_and_batch_pages(self):
        client = RetailMcpClient("/unused")
        product = {"id": 1, "name": "Oats", "price": "10.00", "description": "500 g",
                   "unit_price": "20.00", "unit_name": "kilogram", "availability": {"is_available": True},
                   "may_contain": ["wheat"]}
        for size, count in ((5, 12), (20, 27)):
            rows = [{**product, "id": i} for i in [1, *range(1, count)]]
            page = {"query": "oats", "has_more": False, "products": rows}
            for queries in (["oats"], ["oats", "rice"]):
                with self.subTest(size=size, queries=queries):
                    pages = [page] if len(queries) == 1 else [
                        {"query": "rice", "has_more": True, "products": []}, page]
                    reply = client._normalize_result("product_search", {"queries": queries, "size": size},
                                                     {"result": pages})
                    if len(queries) > 1:
                        self.assertEqual(reply["rice"]["products"], [])
                        reply = reply["oats"]
                    self.assertEqual([p["product_id"] for p in reply["products"]], list(range(1, size)))
                    first, scope = reply["products"][0], reply["scope"]
                    self.assertEqual(first["availability"], "available")
                    self.assertEqual(first["display"]["unit_price"], "20.00")
                    self.assertEqual(first["display"]["unit_name"], "kilogram")
                    self.assertEqual(first["dietary_evidence"]["may_contain"], ["wheat"])
                    self.assertEqual((scope["requested_size"], scope["returned"], scope["provider_returned"]),
                                     (size, size - 1, count))
                    self.assertTrue(scope["truncated"] and scope["has_more"])
                    self.assertFalse(scope["provider_has_more"])

    def test_oda_batch_preserves_valid_pages_only_after_binding_the_envelope(self):
        client = RetailMcpClient("/unused")
        args = {"queries": ["oats", "rice"], "size": 1}
        oats = {"query": "oats", "has_more": False, "products": [{"id": 1, "name": "Oats"}] * 2}
        rice = {"query": "rice", "products": []}
        for fields in ({}, {"has_more": True, "hasMore": True}, {"has_more": True, "is_error": True}):
            with self.subTest(fields=fields), self.assertRaises(IncompleteProductBatch) as failure:
                client._normalize_result("product_search", args, {"result": [{**rice, **fields}, oats]})
            self.assertEqual(list(failure.exception.observations), ["oats"])
            self.assertTrue(failure.exception.observations["oats"]["scope"]["truncated"])
        with self.assertRaises(HouseholdError) as failure:
            client._normalize_result("product_search", args, {"result": [rice, oats], "is_error": True})
        self.assertNotIsInstance(failure.exception, IncompleteProductBatch)

    def test_oda_search_rejects_ambiguous_fields_and_invalid_extra_rows(self):
        client = RetailMcpClient("/unused")
        item = {"id": 1, "name": "Oats", "price": "10.00", "availability": {"is_available": False}}
        page = {"query": "oats", "has_more": False, "products": [item]}
        args = {"queries": ["oats"], "size": 1}
        for invalid in ({**page, "hasMore": False}, {**page, "has_more": 0}, {**page, "query": "other"},
                        {**page, "products": [item] * 41},
                        {**page, "products": [item, {**item, "price": "11.00"}]},
                        {**page, "products": [item, {**item, "id": False}]},
                        {**page, "products": [item, {**item, "id": 2, "is_error": True}]},
                        {**page, "products": [{**item, "availability": {"isAvailable": True, "is_available": False}}]}):
            with self.subTest(invalid=invalid), self.assertRaises(HouseholdError):
                client._normalize_result("product_search", args, {"result": [invalid]})
        valid = client._normalize_result("product_search", args, {"result": [page]})
        self.assertFalse(valid["scope"]["has_more"])
        self.assertEqual(valid["products"][0]["availability"], "unavailable")

    def test_oda_uses_the_published_page_size_for_omitted_single_and_batch_searches(self):
        client = RetailMcpClient("/unused")
        for queries in (["spinach"], ["spinach", "beans"]):
            with self.subTest(queries=queries):
                result = {"result": [{"query": query, "hasMore": False, "products": []} for query in queries]}
                arguments = {"queries": queries}

                def normalize_reply(tool, args, timeout):
                    return client._normalize_result(tool, args, result)

                with mock.patch.object(client, "_run", side_effect=normalize_reply) as transport:
                    response = client.call("product_search", arguments)
                    self.assertEqual(transport.call_args.args[:2], ("product_search", arguments))
                    self.assertNotIn("size", transport.call_args.args[1])
                for query in queries:
                    page = response if len(queries) == 1 else response[query]
                    self.assertEqual(page["scope"]["requested_size"], 5)
                    self.assertEqual(page["scope"]["returned"], 0)

    def test_single_oda_page_binds_the_query_and_limits_raw_rows_before_deduplication(self):
        client = RetailMcpClient("/unused")
        arguments = {"queries": ["fresh  spinach"]}
        original = batch("fresh  spinach", 1)
        for size in (None, 2):
            with self.subTest(size=size):
                request = arguments if size is None else {**arguments, "size": size}
                limit = 5 if size is None else size
                page = {**original, "products": original["products"] * limit}
                accepted = client._normalize_result("product_search", request, {"result": [page]})
                self.assertEqual(accepted["scope"]["requested_size"], limit)
                for invalid in ({**page, "products": page["products"] + original["products"]},
                                {**page, "query": "different"}):
                    with self.assertRaises(HouseholdError):
                        client._normalize_result("product_search", request, {"result": [invalid]})

    def test_query_mapping_does_not_depend_on_response_order(self):
        value = normalize_retail_product_search_batch({"result": [batch("beans", 2), batch("spinach", 1)]},
                                                    ["spinach", "beans"], size=5)
        self.assertEqual(value["spinach"]["products"][0]["product_ref"], 1)
        self.assertEqual(value["beans"]["products"][0]["product_ref"], 2)
        self.assertTrue(all(row["scope"]["requested_size"] == 5 for row in value.values()))

    def test_malformed_query_and_candidate_scope_fail_closed(self):
        valid = {"result": [batch("spinach", 1), batch("beans", 2)]}
        variants = []
        for mutator in (
            lambda v: v["result"].pop(),
            lambda v: v["result"].append(batch("extra", 3)),
            lambda v: v["result"][1].update(query="spinach"),
            lambda v: v["result"][1].update(query="substitute"),
            lambda v: v["result"][1].pop("query"),
            lambda v: v["result"][1].update(products=[]),
        ):
            value = deepcopy(valid)
            mutator(value)
            variants.append(value)
        # Empty exact result is valid; it does not assert availability.
        empty = variants.pop()
        self.assertEqual(normalize_retail_product_search_batch(empty, ["spinach", "beans"], size=5)["beans"]["products"], [])
        too_many = deepcopy(valid)
        too_many["result"][0]["products"] *= 6
        variants.append(too_many)
        for value in variants:
            with self.subTest(value=value), self.assertRaises(HouseholdError):
                normalize_retail_product_search_batch(value, ["spinach", "beans"], size=5)
        for queries in (["same", "same"], list(map(str, range(9))), [], [True]):
            with self.subTest(queries=queries), self.assertRaises(HouseholdError):
                normalize_retail_product_search_batch(valid, queries, size=5)

    def test_oda_uses_one_native_call_and_mathem_keeps_single_queries(self):
        for provider, count in (("oda", 1), ("mathem", 2)):
            client = RetailMcpClient("/unused", provider=provider)
            with mock.patch.object(client, "call", return_value={}) as call:
                client.product_search_batch(["spinach", "beans"], size=5, deadline=1234)
            self.assertEqual(call.call_count, count)
            for args, kwargs in call.call_args_list:
                self.assertEqual(args[0], "product_search")
                self.assertEqual(args[1]["page"], 1)
                self.assertEqual(args[1]["size"], 5)
                self.assertEqual(kwargs["deadline"], 1234)
                self.assertEqual(len(args[1]["queries"]), 2 if provider == "oda" else 1)

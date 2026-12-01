"""Native search batches preserve exact query/size identity."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import HouseholdError
from product_observations import normalize_retail_product_search_batch
from retail_mcp import RetailMcpClient


def batch(query, ref):
    return {"query": query, "hasMore": True, "products": [{"id": ref, "name": query,
        "description": "500 g", "price": "10.00", "unitPrice": "20.00", "unitName": "kilogram",
        "availability": {"isAvailable": True}}]}


class ProductBatchTests(unittest.TestCase):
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

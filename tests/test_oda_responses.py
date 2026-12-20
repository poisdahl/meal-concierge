"""One provider fixture must survive each host's actual read boundary."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import HouseholdError, cart_summary
import duet_store
import hosted_oda
from retail_mcp import RetailMcpClient


class OdaResponses(unittest.TestCase):
    def read(self, host, operation, action, data, **options):
        request = {"operation": operation, "action": action, **options}
        if host == "managed":
            tool, args = ("get_cart", {}) if operation == "cart" else (
                "product_search", {"queries": [options["query"]], "page": 1, "size": options["limit"]})
            view = RetailMcpClient("/unused")._normalize_result(
                tool, args, data, include_previously_bought=options.get("include_previously_bought", False))
            return cart_summary(view) if operation == "cart" else view
        if host == "dots":
            tool, args = hosted_oda.tool_request({**request, "response_view": "agent"})
            frame = hosted_oda.issue("plugin_fixture", tool, args)
            frame["arguments_sha256"] = hosted_oda.arguments_digest(args)
            frame["include_previously_bought"] = options.get("include_previously_bought", False)
            reply = {key: frame[key] for key in ("read_id", "plugin_id", "tool", "arguments")}
            reply.update(observed_at=datetime.now(timezone.utc).isoformat())
            reply[operation] = data
            return hosted_oda.complete(frame, reply)["result"]
        if operation == "cart":
            request["selected_address_id"] = 9
        frame = duet_store.start({**request, "provider": "oda", "transport": "connector"})
        reply = {key: frame[key] for key in ("read_id", "provider", "tool", "transport", "origin",
                                             "arguments", "arguments_sha256")}
        if operation == "cart":
            account = {"result": [{"id": 9, "is_selected": True}]}
            reply.update(account_before=account, account_after=account)
        reply.update(observed_at=datetime.now(timezone.utc).isoformat(), result=data)
        return duet_store.complete(frame, reply)["result"]

    def test_all_routes_bind_and_bound_the_same_oda_page(self):
        for host in ("managed", "dots", "duet"):
            with self.subTest(host=host):
                rows = [{"id": i, "name": "Oats", "price": "10.00", "unit_price": "20.00",
                         "availability": {"is_available": True}, "previously_bought": i == 1}
                        for i in [1, 1, *range(2, 40)]]
                page = {"query": "oats", "has_more": False, "products": rows}

                def read(batch, **view):
                    return self.read(host, "catalog", "products", {"result": [batch]}, query="oats", limit=3, **view)

                original = deepcopy(page)
                default = read(page)
                self.assertNotIn("previously", str(default))
                marked = read(page, include_previously_bought=True)
                self.assertEqual(page, original)
                self.assertEqual([p["product_id"] for p in marked["products"]], [1, 2])
                self.assertEqual([p.pop("previously_bought") for p in marked["products"]], [True, False])
                self.assertTrue(marked["scope"]["truncated"] and marked["scope"]["has_more"])
                self.assertEqual(marked["scope"]["provider_returned"], 40)
                for result in (default, marked):
                    self.assertEqual(result["products"][0]["display"]["unit_price"], "20.00")
                    self.assertEqual(result["products"][0]["availability"], "available")
                    result.pop("observed_at")
                    for item in result["products"]:
                        item.pop("observed_at")
                self.assertEqual(marked, default)
                for bad in ({**page, "hasMore": False}, {**page, "query": "rice"},
                            {**page, "products": [*rows, rows[-1]]},
                            {**page, "products": [*rows[:-1], {**rows[-1], "is_error": True}]},
                            {**page, "products": [*rows[:-1], {**rows[0], "price": "5.00"}]}):
                    with self.assertRaises((ValueError, HouseholdError)):
                        read(bad)
                rows[1]["previously_bought"] = False
                rows[2]["previously_bought"] = "true"
                self.assertNotIn("previously", str(read(page, include_previously_bought=True)))

    def test_all_routes_accept_the_same_projected_cart_and_reject_conflicting_totals(self):
        fees = dict.fromkeys(("product_discounts", "coupon_discount", "surcharge", "bottle_deposit",
                              "packaging", "delivery_fee"), "0.00")
        item = {"product": {"id": 1, "name": "Oats", "previously_bought": True}, "quantity": 2,
                "total_gross_amount": "20.00"}
        cart = {"groups": [{"items": [item]}], "product_quantity_count": 2, "total_gross_amount": "20.00",
                "total_breakdown": {**fees, "subtotal": "20.00", "total": "20.00"}, "url": "https://oda.com/no/cart/"}
        for host in ("managed", "dots", "duet"):
            with self.subTest(host=host):
                view = self.read(host, "cart", "get", cart)
                self.assertEqual((view["count"], view["total"]), (2, 20))
                self.assertNotIn("previously", str(view))
                with self.assertRaises((ValueError, HouseholdError)):
                    self.read(host, "cart", "get", {**cart, "totalGrossAmount": "20.00"})

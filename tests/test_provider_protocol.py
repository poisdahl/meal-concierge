"""Real MCP/HTTP client negotiation against a synthetic provider transport.

Run with Python 3.12 and tests/mcp-requirements.txt, outside the fleet roots.
Only HTTP provider responses and stored credentials are synthetic; the native
OAuth and MCP code run without Hermes or external network. Both providers share RetailMcpClient's transport.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx2
from mcp.types import LATEST_PROTOCOL_VERSION

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from retail_mcp import RetailMcpClient, RetailPreDispatchError, REQUIRED_TOOLS
from core import HouseholdError, StateStore, cart_summary
from service import Application


class ProviderProtocolTests(unittest.TestCase):
    def test_purchase_markers_stop_before_an_attached_transport(self):
        class Attached(RetailMcpClient):
            def _run(self, tool, arguments, timeout):
                raise AssertionError("attached transport must not receive this request")

        with self.assertRaises(RetailPreDispatchError):
            Attached("/unused").call("product_search", {"queries": ["oats"]}, include_previously_bought=True)

    def test_previous_purchases_are_opt_in_for_direct_managed_oda_catalog_only(self):
        from test_provider_oauth import ProviderWire, seed, use_wire
        with tempfile.TemporaryDirectory() as root:
            client, _ = seed(Path(root))
            page = {"query": "oats", "has_more": False, "products": [
                {"id": 1, "name": "Oats", "previously_bought": True}]}
            wire = ProviderWire(tool_results={"product_search": {"result": [page]}})
            store = StateStore(Path(root) / "household", {"provider": "oda", "household": "Synthetic Oda"})
            request = {"operation": "catalog", "action": "products", "query": "oats"}
            with use_wire(wire):
                app = Application(store, client, None)
                before = store.read()
                for option in ({}, {"include_previously_bought": True}, {"include_previously_bought": False}, {}):
                    result = app.handle({**request, **option})
                    self.assertIs(result["products"][0].get("previously_bought"),
                                  True if option.get("include_previously_bought") else None)
                self.assertEqual(before, store.read())
                for invalid in ({"include_previously_bought": "true"}, {"include_previously_bought": 1},
                                {"include_previously_bought": True, "action": "recipes"},
                                {"include_previously_bought": True, "action": "usuals"}):
                    with self.assertRaises(HouseholdError):
                        app.handle({**request, **invalid})
                for provider, queries in (("mathem", ["oats"]), ("oda", ["oats", "rice"])):
                    with self.assertRaises(RetailPreDispatchError):
                        RetailMcpClient(root, provider=provider).call("product_search", {"queries": queries},
                                                                    include_previously_bought=True)
            self.assertEqual(len(wire.tool_calls), 4)
            for params in wire.tool_calls:
                self.assertEqual(params["arguments"], {"queries": ["oats"], "page": 1, "size": 5})

    def test_oda_cart_reads_and_write_receipts_preserve_lines_fees_and_delivery(self):
        client = RetailMcpClient("/unused")
        item = {"product": {"id": 8, "name": "Oats", "price": "10.00"}, "quantity": 2,
                "total_gross_amount": "20.00"}
        fees = {"subtotal": "20.00", "product_discounts": "-1.00", "coupon_discount": "-2.00",
                "delivery_fee": "3.00", "bottle_deposit": "1.00", "packaging": "2.00", "surcharge": "0.00",
                "total": "23.00", "surcharge_threshold_description": None}
        cart = {"groups": [{"items": [item]}], "product_quantity_count": 2, "total_gross_amount": "23.00",
                "total_breakdown": fees, "delivery_slot": {"id": 9, "name": "Morning"},
                "is_unattended_delivery": False, "delivery_address": "Synthetic"}
        normalized = client._normalize_result("get_cart", {}, cart)
        summary = cart_summary(normalized)
        self.assertEqual((summary["count"], summary["total"], summary["items"][0]["price"]), (2, 23, "20.00"))
        self.assertEqual(summary["amounts"]["discounts"], -3)
        self.assertEqual(summary["delivery"], {"slot_id": 9, "display": "Morning", "address": "Synthetic",
                                               "unattended": False})
        for envelope in (cart, {"result": cart}):
            self.assertEqual(client._normalize_result("manipulate_cart", {}, envelope), normalized)
        for invalid in ({**cart, "totalGrossAmount": "24.00"},
                        {**cart, "total_breakdown": {**fees, "deliveryFee": "3.00"}}):
            with self.assertRaises(HouseholdError):
                client._normalize_result("get_cart", {}, invalid)
        for invalid in ({**cart, "product_quantity_count": 3}, {**cart, "queued": True}):
            with self.assertRaises(HouseholdError):
                client._normalize_result("manipulate_cart", {}, invalid)
        inconsistent = {**cart, "total_breakdown": {**fees, "subtotal": "19.00"}}
        with self.assertRaisesRegex(HouseholdError, "inconsistent"):
            cart_summary(client._normalize_result("get_cart", {}, inconsistent))

    def test_oda_delivery_and_order_fields_reach_existing_validators(self):
        client = RetailMcpClient("/unused")
        slot = {"id": 1, "open_datetime": "2026-03-01T08:00:00Z", "close_datetime": "2026-03-01T10:00:00Z",
                "is_selected": True, "is_full": False, "is_unavailable": False, "price": None,
                "cutoff_time": "2026-02-28T12:00:00Z"}
        slots = client._normalize_result("get_delivery_slots", {}, {"delivery_date": "2026-03-01", "slots": [slot]})
        self.assertTrue(slots["slots"][0]["selected"])
        self.assertEqual(slots["booking_cutoffs"], {"oda:2026-03-01:1": slot["cutoff_time"]})
        orders = {"orders": [{"order_number": "123", "delivery_slot_display": "Morning", "gross_amount": 23}],
                  "has_more": True}
        self.assertEqual(client._normalize_result("get_orders", {}, orders),
                         {"orders": [{"orderNumber": "123", "deliverySlotDisplay": "Morning", "grossAmount": 23}],
                          "hasMore": True})
        for field in ("delivery_window", "deliveryWindow"):
            tracking = client._normalize_result("order_tracking", {}, {field: "Morning"})
            self.assertEqual(tracking["delivery_window"], "Morning")

    def test_direct_oda_catalog_and_order_page_sizes_stop_before_transport(self):
        with tempfile.TemporaryDirectory() as root:
            store = StateStore(root, {"provider": "oda", "household": "Synthetic Oda"})
            client = RetailMcpClient("/unused")
            with patch.object(client, "_run", return_value={}) as transport:
                app = Application(store, client, None)
                for request, tool, default in (({"operation": "catalog", "action": "recipes", "query": "soup"}, "recipe_search", 5),
                                               ({"operation": "orders"}, "get_orders", 10)):
                    with self.subTest(tool=tool):
                        page = {"hasMore": True, "recipes" if tool == "recipe_search" else "orders": []}
                        transport.return_value = page
                        for limit in (None, 1, 20):
                            transport.reset_mock()
                            self.assertEqual(app.handle(request if limit is None else {**request, "limit": limit}), page)
                            transport.assert_called_once()
                            self.assertEqual(transport.call_args.args[:2], (tool, {
                                **({"query": "soup"} if tool == "recipe_search" else {}),
                                "page": 1, "size": default if limit is None else limit,
                            }))
                        transport.reset_mock()
                        for size in (21, 100):
                            with self.assertRaisesRegex(RetailPreDispatchError, "1 to 20"):
                                app.handle({**request, "limit": size})
                        transport.assert_not_called()

    def test_oda_page_size_validation_preserves_defaults_and_mathem_reads(self):
        oda = RetailMcpClient("/unused")
        mathem = RetailMcpClient("/unused", provider="mathem")
        for tool, arguments in (("product_search", {"queries": ["soup"]}), ("recipe_search", {"query": "soup"}),
                                ("get_orders", {})):
            with self.subTest(tool=tool), patch.object(oda, "_run", return_value={}) as transport:
                oda.call(tool, arguments)
                self.assertEqual(transport.call_args.args[:2], (tool, arguments))
                transport.reset_mock()
                for size in (True, 0, 21, 100, None, 3.5, "20"):
                    with self.assertRaisesRegex(RetailPreDispatchError, "1 to 20"):
                        oda.call(tool, {**arguments, "size": size})
                transport.assert_not_called()
            with patch.object(mathem, "_run", return_value={}) as transport:
                page = {**arguments, "page": 1, "size": 20}
                mathem.call(tool, page)
                self.assertEqual(transport.call_args.args[:2], (tool, page))

    def test_cart_tool_distinguishes_terminal_cart_from_queue_admission(self):
        for merchant in ("oda", "mathem"):
            client = RetailMcpClient("/unused", provider=merchant)
            for reply in ({}, {"queued": True}, {"status": "pending", "items": []},
                          {"success": True}, {"status": "success"}, {"groups": []},
                          {"success": True, "accepted": True}, {"status": "unknown"}):
                with self.subTest(merchant=merchant, reply=reply), self.assertRaises(HouseholdError):
                    client._normalize_result("manipulate_cart", {}, reply)
            terminal = {"groups": [], "productQuantityCount": 0, "totalGrossAmount": "0.00",
                        "totalBreakdown": {}, "url": "https://example.invalid/cart"}
            for payload in (terminal, {"result": terminal}):
                self.assertEqual(client._normalize_result("manipulate_cart", {}, payload), terminal)
            for invalid in ({**terminal, "productQuantityCount": 1}, {**terminal, "status": "queued"}):
                with self.assertRaises(HouseholdError):
                    client._normalize_result("manipulate_cart", {}, invalid)

    def test_handshake_and_negotiated_headers_reach_provider(self):
        negotiated = "2025-11-25"
        self.assertNotEqual(LATEST_PROTOCOL_VERSION, negotiated)

        real_client = httpx2.AsyncClient
        for provider in ("oda", "mathem"):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as root:
                client_instance = RetailMcpClient(root, provider=provider)
                Path(root, client_instance.server_name + ".json").write_text(json.dumps({"access_token": "synthetic-access"}))
                Path(root, client_instance.server_name + ".client.json").write_text(json.dumps({"client_id": "synthetic-client"}))
                calls = []

                def respond(request):
                    self.assertEqual(request.method, "POST")
                    self.assertEqual(request.headers["authorization"], "Bearer synthetic-access")
                    message = json.loads(request.content)
                    method = message["method"]
                    calls.append(method)
                    header = request.headers.get("mcp-protocol-version")
                    if method == "initialize":
                        self.assertEqual(message["params"]["protocolVersion"], negotiated)
                        # The transport owns negotiation; no incompatible
                        # client-wide default may override its handshake.
                        self.assertIn(header, (None, negotiated))
                        result = {
                            "protocolVersion": negotiated,
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "synthetic-provider", "version": "1"},
                        }
                    else:
                        self.assertEqual(header, negotiated)
                        if method == "notifications/initialized":
                            return httpx2.Response(202)
                        if method == "tools/list":
                            result = {"tools": [
                                {"name": name, "inputSchema": {"type": "object"}}
                                for name in sorted(REQUIRED_TOOLS)
                            ]}
                        else:
                            self.assertEqual(method, "tools/call")
                            self.assertIn(message["params"]["name"], {"get_cart", "product_search"})
                            result = {"content": [], "structuredContent": {"synthetic": True}}
                    return httpx2.Response(200, json={
                        "jsonrpc": "2.0", "id": message["id"], "result": result,
                    })

                def client(**kwargs):
                    return real_client(transport=httpx2.MockTransport(respond), **kwargs)

                with patch.object(httpx2, "AsyncClient", client):
                    client_instance = RetailMcpClient(root, provider=provider)
                    result = client_instance.call("get_cart", {})
                    with self.assertRaisesRegex(HouseholdError, "Product search result changed"):
                        client_instance.call("product_search", {"queries": ["synthetic"]})
                self.assertEqual(result, {"synthetic": True})
                self.assertEqual(calls, [
                    "initialize", "notifications/initialized", "tools/list", "tools/call",
                ] * 2)


if __name__ == "__main__":
    unittest.main()

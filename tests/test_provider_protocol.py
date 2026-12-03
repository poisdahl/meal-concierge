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
from core import HouseholdError, StateStore
from service import Application


class ProviderProtocolTests(unittest.TestCase):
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

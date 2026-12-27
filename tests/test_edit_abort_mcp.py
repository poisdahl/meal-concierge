"""Synthetic agent-side review and explicit local acceptance of interrupted edits."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_views import project_agent_result
import mcp_server


TOOL = "meal_concierge_cart"
IDS = {"operation_id": "c" * 32, "order_id": "fixture-order"}
REVIEW = {"action": "review_edit_abort", **IDS}
DIGESTS = {"cart_digest": "a" * 64, "edit_review_digest": "b" * 64}
OWNER = {"source": "explicit_owner_instruction", "reference": "fixture",
         "instruction": "Keep this cart and abandon the local order edit."}
ACCEPT = {"action": "accept_edit_abort", **IDS, **DIGESTS, "owner_authorization": OWNER}
OFFER = {**IDS, **DIGESTS, "edit_abort_available": True, "tracking_status": "delivered",
         "cart_write_pending": True, "dispatch_outcome": "unknown", "retry_allowed": False,
         "next": "Review the ordinary cart and decide whether to abandon the edit."}


class EditAbortToolTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, arguments):
        result = await mcp_server.server.call_tool(TOOL, arguments)
        return json.loads(result.content[0].text)

    async def test_review_schema_and_every_page_of_a_cart_without_a_total(self):
        tool = next(tool for tool in await mcp_server.server.list_tools() if tool.name == TOOL)
        props = tool.input_schema["properties"]
        self.assertTrue({REVIEW["action"], ACCEPT["action"]} <= set(props["action"]["enum"]))
        self.assertTrue(ACCEPT.keys() <= props.keys())
        rows = [{"product": {"id": i, "name": f"Food {i}"}, "quantity": i} for i in range(1, 6)]
        offer = {**OFFER, "cart": {"groups": [{"items": rows}], "provider_internal": "omit"}}

        def project(operation, action, view_offset, view_limit, view_section, **kwargs):
            return project_agent_result(operation, action, offer, offset=view_offset,
                                        limit=view_limit, section=view_section)

        seen, offset = [], 0
        with patch.object(mcp_server, "service_rpc", side_effect=project) as rpc:
            for expected in (2, 4, None):
                arguments = {**REVIEW, "view_offset": offset, "view_limit": 2, "view_section": "items"}
                page = await self.call(arguments)
                rpc.assert_called_once_with("cart", **arguments, response_view="agent")
                rpc.reset_mock()
                self.assertEqual({key: page[key] for key in OFFER}, OFFER)
                self.assertEqual(page["cart_normalization"], "quantities_only")
                self.assertNotIn("total", page)
                self.assertNotIn("provider_internal", json.dumps(page))
                self.assertEqual(page["lines"]["total"], len(rows))
                seen.extend((row["product_id"], row["name"], row["quantity"]) for row in page["lines"]["items"])
                offset = page["lines"].get("next_offset")
                self.assertEqual(offset, expected)
        self.assertEqual(seen, [(str(i), f"Food {i}", i) for i in range(1, 6)])

    async def test_empty_cart_and_exact_receipt_on_acceptance_and_replay(self):
        observed = {**OFFER, "cart": {"items": [], "count": 0, "subtotal": 0}}
        view = project_agent_result("cart", REVIEW["action"], observed)
        with patch.object(mcp_server, "service_rpc", return_value=view) as rpc:
            result = await self.call(REVIEW)
            rpc.assert_called_once_with("cart", **REVIEW, view_offset=0, view_limit=10,
                                        view_section="summary", response_view="agent")
            self.assertEqual(result["lines"]["items"], [])
            self.assertEqual(result["total"], 0)
            self.assertTrue(result["edit_abort_available"])
        for replay in (False, True):
            receipt = {**IDS, "status": "edit_abandoned", "editing_aborted": True, "cart_retained": True,
                       "cart_digest": DIGESTS["cart_digest"], "cart_write_pending": False,
                       "retry_allowed": False, "dispatch_outcome": "unknown", "tracking_status": "delivered",
                       **({"idempotent": True} if replay else {})}
            view = project_agent_result("cart", ACCEPT["action"], {**receipt, "owner_authorization": OWNER})
            with patch.object(mcp_server, "service_rpc", return_value=view) as rpc:
                result = await self.call(ACCEPT)
                rpc.assert_called_once_with("cart", **ACCEPT, response_view="agent")
                self.assertEqual(result, {"projection": "agent", "operation": "cart",
                                          "action": ACCEPT["action"], **receipt})

    async def test_missing_or_mixed_evidence_does_not_reach_rpc(self):
        invalid = [{k: v for k, v in args.items() if k != key}
                   for args in (REVIEW, ACCEPT) for key in args if key != "action"]
        invalid.extend({**args, **extra} for args in (REVIEW, ACCEPT) for extra in (
            {"operations": []}, {"requirements": []}, {"decision": "keep_current"}, {"cart_only": True},
            {"adopt_quantities": {}}, {"order_id": " "}, {"operation_id": ""}))
        invalid.extend([{**REVIEW, **DIGESTS}, {**REVIEW, "owner_authorization": OWNER},
                        {**ACCEPT, "view_offset": 2}, {**ACCEPT, "edit_review_digest": "wrong"},
                        {**ACCEPT, "cart_digest": "wrong"}])
        invalid.extend({**ACCEPT, "owner_authorization": {**OWNER, **bad}} for bad in (
            {"source": "standing"}, {"reference": ""}, {"instruction": " "}, {"other": "ignored"}))
        with patch.object(mcp_server, "service_rpc") as rpc:
            for arguments in invalid:
                with self.subTest(arguments=arguments):
                    self.assertEqual((await self.call(arguments))["status"], "rejected")
            rpc.assert_not_called()

    async def test_new_arguments_cannot_leak_into_old_actions_or_change_accept_current(self):
        tool = next(tool for tool in await mcp_server.server.list_tools() if tool.name == TOOL)
        with patch.object(mcp_server, "service_rpc", return_value={"reconciled": True}) as rpc:
            for action in set(tool.input_schema["properties"]["action"]["enum"]) - {REVIEW["action"], ACCEPT["action"]}:
                for field in ("order_id", "edit_review_digest", "owner_authorization"):
                    with self.subTest(action=action, field=field):
                        result = await self.call({"action": action, field: ACCEPT[field]})
                        self.assertEqual(result["status"], "rejected")
            rpc.assert_not_called()
            arguments = {"action": "accept_current", "operation_id": IDS["operation_id"],
                         "cart_digest": DIGESTS["cart_digest"]}
            self.assertTrue((await self.call(arguments))["reconciled"])
            rpc.assert_called_once_with("cart", **arguments, view_offset=0, view_limit=10, view_section="summary",
                                        menu_ref=None, operations=[], requirements=[], start_as_extra_product_ids=None,
                                        decision=None, exclude_product_ids=[], accept_missing_product_ids=[],
                                        adopt_quantities={}, response_view="agent")

    def test_incomplete_cart_cannot_default_to_one_even_with_a_total(self):
        offer = {**OFFER, "cart": {"items": [{"id": "1", "name": "Food"}], "total": 10}}
        view = project_agent_result("cart", REVIEW["action"], offer)
        self.assertFalse(view["edit_abort_available"])
        self.assertFalse(DIGESTS.keys() & view.keys())
        self.assertNotIn("lines", view)

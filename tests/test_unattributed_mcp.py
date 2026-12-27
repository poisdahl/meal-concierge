"""Exercise the registered checkout tool without a live service or merchant."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mcp_server


TOOL = "meal_concierge_checkout"
REVIEW = {"action": "review_unattributed_closure", "confirmation_id": "synthetic"}
CLOSE = {
    "action": "close_unattributed", "confirmation_id": "synthetic",
    "expected_checkout_digest": "a" * 64, "closure_review_digest": "b" * 64,
    "owner_authorization": {
        "source": "explicit_owner_instruction", "reference": "fixture",
        "instruction": "Close this local attempt without assigning an order.",
    },
}


class UnattributedCheckoutToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_schema_and_exact_service_requests(self):
        tool = next(tool for tool in await mcp_server.server.list_tools() if tool.name == TOOL)
        properties = tool.input_schema["properties"]
        self.assertTrue({REVIEW["action"], CLOSE["action"]} <= set(properties["action"]["enum"]))
        self.assertTrue(CLOSE.keys() <= properties.keys())
        response = {"confirmed": False, "retry_allowed": False, "candidate_count": 2, "excluded_count": 1,
                    "payment_outcome": "unknown"}
        review = {**response, "closure_available": True,
                  "expected_checkout_digest": CLOSE["expected_checkout_digest"],
                  "closure_review_digest": CLOSE["closure_review_digest"]}
        for arguments, reply in ((REVIEW, review), (CLOSE, {**response, "closed_unattributed": True})):
            with self.subTest(action=arguments["action"]), patch.object(mcp_server, "service_rpc", return_value=reply) as rpc:
                result = await mcp_server.server.call_tool(TOOL, arguments)
                rpc.assert_called_once_with("checkout", **arguments, response_view="agent")
                self.assertEqual(result.structured_content, reply)

    async def test_missing_evidence_and_mixed_actions_never_reach_the_service(self):
        invalid = [
            {**arguments, **extra} for arguments in (REVIEW, CLOSE)
            for extra in ({"order_id": "example"}, {"occurrence": "scheduled"}, {"meny_retry_authorized": False},
                          {"retirement_review_digest": "c" * 64}, {"repeat_purchase_approved": True})
        ]
        invalid.extend({k: v for k, v in CLOSE.items() if k != field} for field in CLOSE if field != "action")
        invalid.append({**REVIEW, "owner_authorization": CLOSE["owner_authorization"]})
        with patch.object(mcp_server, "service_rpc") as rpc:
            for arguments in invalid:
                with self.subTest(arguments=arguments):
                    result = await mcp_server.server.call_tool(TOOL, arguments)
                    self.assertEqual(result.structured_content["status"], "rejected")
            rpc.assert_not_called()

    async def test_closure_digest_cannot_be_used_for_other_actions(self):
        tool = next(tool for tool in await mcp_server.server.list_tools() if tool.name == TOOL)
        with patch.object(mcp_server, "service_rpc") as rpc:
            for action in set(tool.input_schema["properties"]["action"]["enum"]) - {CLOSE["action"]}:
                with self.subTest(action=action):
                    reply = await mcp_server.server.call_tool(TOOL, {**CLOSE, "action": action})
                    self.assertEqual(reply.structured_content["status"], "rejected")
            rpc.assert_not_called()

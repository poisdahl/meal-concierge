"""Local closure preserves uncertainty and the original checkout's replay keys."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_oda_checkout_identity as identity
from core import HouseholdError
from retail_order_evidence import prior_ids


REVIEW = "review_unattributed_closure"
CLOSE = "close_unattributed"
SUBMIT = {"operation": "checkout", "action": "submit", "idempotency_key": "original-submit"}
OWNER = {"source": "explicit_owner_instruction", "reference": "synthetic-message",
         "instruction": "Close this local checkout without assigning either order."}


class UnattributedClosureTests(unittest.TestCase):
    def delivered(self, terminal="ACCEPTED", *, keyed=False):
        flow = identity.OdaCheckoutIdentityTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        if keyed:
            flow.app.confirmation_policy = "standing"
            sent = flow.app.handle(SUBMIT)
            self.assertTrue(sent["payment_request_sent"])
            flow.token = sent["confirmation_id"]
        else:
            flow.submit(None)
        self.flow = flow
        flow.shop.orders.append({**deepcopy(flow.shop.orders[0]), "order_number": "other"})
        flow.shop.tracking = "delivered"
        flow.browser.checkout_vipps_order_id = Mock(return_value=None)
        flow.browser.checkout_vipps_request_state = Mock(return_value={
            "status": "sent" if terminal == "ACCEPTED" else "expired", "terminal_status": terminal})
        self.restart()
        held = flow.checkout()
        self.assertFalse(held["confirmed"])
        self.assertTrue(flow.app.store.read()["pending_checkout"]["candidate_binding_ambiguous"])
        flow.shop.calls.clear()
        flow.browser.checkout_vipps_request_state.reset_mock()
        return flow

    def restart(self):
        self.flow.restart()
        self.flow.app._now = lambda: identity.oda.ODA_FIXTURE_NOW + timedelta(days=3)

    def review(self):
        flow = self.flow
        before = flow.app.store.read()
        result = flow.checkout(REVIEW)
        self.assertTrue(result["closure_available"])
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["excluded_count"], 0)
        self.assertEqual(flow.app.store.read(), before)
        self.assertEqual(flow.browser.checkout_clicks, 1)
        return {"expected_checkout_digest": result["expected_checkout_digest"],
                "closure_review_digest": result["closure_review_digest"],
                "owner_authorization": deepcopy(OWNER)}

    def assert_closed(self, result):
        self.assertTrue(result["closed_unattributed"])
        self.assertIs(result["confirmed"], False)
        self.assertIs(result["retry_allowed"], False)
        self.assertEqual(result["payment_outcome"], "unknown")
        self.assertNotIn("order_id", result)
        self.assertFalse(result.get("recovery_preparation_available"))

    def test_close_rechecks_both_orders_and_preserves_the_unattributed_journal(self):
        for terminal in ("ACCEPTED", "TIMEOUT"):
            with self.subTest(terminal=terminal):
                flow = self.delivered(terminal)
                before = flow.app.store.read()
                order_reads = [("get_orders", {"page": 1, "size": 20})]
                for order in ("new-order", "other"):
                    order_reads.extend((tool, {"order_number": order}) for tool in ("get_order", "order_tracking"))
                with patch.object(flow.browser, "read_order_binding", wraps=flow.browser.read_order_binding) as binding:
                    request = self.review()
                    self.assertCountEqual(flow.shop.calls, order_reads)
                    flow.shop.calls.clear()
                    self.restart()
                    result = flow.checkout(CLOSE, **request)
                    self.assert_closed(result)
                    self.assertCountEqual(flow.shop.calls, order_reads)
                    self.assertCountEqual([call.args[0] for call in binding.call_args_list],
                                          ["new-order", "other"] * 2)
                self.assertGreaterEqual(flow.browser.checkout_vipps_request_state.call_count, 2)
                self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))
                after = flow.app.store.read()
                self.assertIsNone(after["pending_checkout"])
                changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
                self.assertEqual(changed, {"pending_checkout", "protected_results", "last_checkout_confirmation_id"})
                record = after["protected_results"][flow.token]
                self.assertIsNone(record["target_id"])
                self.assertEqual(record["unattributed_attempt"], before["pending_checkout"])
                self.assertEqual(set(record["closure_evidence"]["orders"]), {"new-order", "other"})
                self.assertEqual(record["closure_evidence"]["terminal_status"], terminal)
                for key, value in request.items():
                    self.assertEqual(record[key], value)
                self.assertEqual(prior_ids(after, {}), {"new-order", "other"})
                self.assertEqual(record["result"], result)

    def test_restart_replays_original_and_owner_operations_without_reads_or_writes(self):
        flow = self.delivered(keyed=True)
        request = self.review()
        result = flow.checkout(CLOSE, **request)
        self.restart()
        saved = flow.app.store.read()
        self.assertEqual(saved["protected_requests"]["checkout:original-submit"]["result"], result)
        flow.shop.calls.clear()
        flow.browser.checkout_vipps_request_state.reset_mock()
        flow.browser.checkout_vipps_order_id.reset_mock()
        for replay in (flow.checkout(CLOSE, **request), flow.checkout("confirm"), flow.checkout(),
                       flow.app.handle(SUBMIT)):
            self.assertEqual(replay, {**result, "idempotent": True})
        for change in ({"owner_authorization": {**OWNER, "reference": "different"}},
                       {"closure_review_digest": "a" * 64}, {"expected_checkout_digest": "b" * 64}):
            with self.assertRaises(HouseholdError):
                flow.checkout(CLOSE, **{**request, **change})
        self.assertEqual(flow.app.store.read(), saved)
        self.assertEqual(flow.shop.calls, [])
        flow.browser.checkout_vipps_request_state.assert_not_called()
        flow.browser.checkout_vipps_order_id.assert_not_called()
        self.assertEqual(flow.browser.checkout_clicks, 1)

    def test_only_exact_interactive_evidence_and_owner_instruction_can_close(self):
        flow = self.delivered()
        request = self.review()
        before = flow.app.store.read()
        invalid = [{key: value for key, value in request.items() if key != missing} for missing in request]
        invalid.extend({**request, "owner_authorization": invalid_owner} for invalid_owner in (
            None, {}, {**OWNER, "source": "standing"}, {**OWNER, "reference": " "},
            {**OWNER, "instruction": ""}, {**OWNER, "unexpected": True}))
        invalid.extend({**request, **extra} for extra in (
            {"expected_checkout_digest": True}, {"closure_review_digest": "short"},
            {"order_id": "new-order"}, {"repeat_purchase_approved": True},
            {"weekly": True}, {"idempotency_key": "another"}))
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(HouseholdError):
                flow.checkout(CLOSE, **fields)
        for fields in ({"order_id": "other"}, {"owner_authorization": OWNER}, request):
            with self.assertRaises(HouseholdError):
                flow.checkout(REVIEW, **fields)
        with self.assertRaises(HouseholdError):
            flow.app.handle({"operation": "checkout", "action": CLOSE, "confirmation_id": "other", **request})
        self.assertEqual(flow.app.store.read(), before)
        self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))

    def test_changed_journal_or_changed_receipt_cannot_use_an_earlier_review(self):
        flow = self.delivered()
        request = self.review()
        before = flow.app.store.read()
        flow.shop.tracking = "shipped"
        with self.assertRaises(HouseholdError):
            flow.checkout(CLOSE, **request)
        self.assertEqual(flow.app.store.read(), before)
        flow.shop.tracking = "delivered"
        with flow.app.store.locked() as state:
            state["pending_checkout"]["expires_at"] = "2026-09-03T13:32:00+00:00"
        changed = flow.app.store.read()
        self.assertNotEqual(changed, before)
        with self.assertRaises(HouseholdError):
            flow.checkout(CLOSE, **request)
        self.assertEqual(flow.app.store.read(), changed)
        self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))

    def test_concurrent_journal_change_during_final_read_cannot_be_overwritten(self):
        flow = self.delivered()
        request = self.review()
        original = flow.shop.call
        changed = []

        def observe(tool, arguments, **kwargs):
            result = original(tool, arguments, **kwargs)
            if tool == "order_tracking" and not changed:
                with flow.app.store.locked() as state:
                    state["pending_checkout"]["closure_history"]["incomplete"] = True
                changed.append(flow.app.store.read())
            return result

        with patch.object(flow.shop, "call", side_effect=observe), self.assertRaises(HouseholdError):
            flow.checkout(CLOSE, **request)
        self.assertEqual(changed, [flow.app.store.read()])
        self.assertEqual((flow.browser.checkout_clicks, flow.phone_requests), (1, 1))

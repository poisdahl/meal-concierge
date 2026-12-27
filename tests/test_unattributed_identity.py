"""A conflicting detail or tracking response outlives the read that exposed it."""
from contextlib import contextmanager
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_unattributed_holds as fixtures
from core import HouseholdError


class UnattributedIdentityTests(unittest.TestCase):
    def fixture(self):
        case = fixtures.UnattributedHolds()
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    @contextmanager
    def mismatched_identity(self, case, tool, requested="other"):
        original = case.shop.call
        observed = []

        def read(name, arguments, **kwargs):
            response = original(name, arguments, **kwargs)
            if name == tool and arguments.get("order_number") == requested:
                observed.append(name)
                field = "order_number" if name == "get_order" else "order_id"
                response[field] = "unexpected-order"
            return response

        with patch.object(case.shop, "call", side_effect=read):
            yield
        self.assertIn(tool, observed)
        case.flow.restart()
        pending = case.flow.app.store.read()["pending_checkout"]
        self.assertTrue(pending["closure_history"]["incomplete"])
        self.assertEqual(pending["confirmation_id"], case.flow.token)

    def reconcile_held(self, case):
        try:
            result = case.flow.checkout()
        except HouseholdError:
            return
        self.assertFalse(result["confirmed"])
        self.assertFalse(result.get("retry_allowed"))

    def test_reconcile_cannot_forget_an_identity_missing_from_the_list(self):
        for tool in ("get_order", "order_tracking"):
            with self.subTest(tool=tool):
                case = self.fixture()
                case.mobile.return_value = {"status": "expired", "terminal_status": "TIMEOUT"}
                with self.mismatched_identity(case, tool):
                    self.reconcile_held(case)
                # Both listed receipts now look right. The third identity was
                # only visible during the previous detail or tracking read.
                self.reconcile_held(case)
                case.assert_held()

    def test_shrinking_list_cannot_hide_the_conflict_behind_two_matching_receipts(self):
        for tool in ("get_order", "order_tracking"):
            with self.subTest(tool=tool):
                case = self.fixture()
                case.add_order("transient")
                with self.mismatched_identity(case, tool, requested="transient"):
                    self.reconcile_held(case)
                case.shop.orders.pop()
                self.reconcile_held(case)
                case.assert_held()

    def test_contradiction_during_close_invalidates_owner_replay_after_restart(self):
        for tool in ("get_order", "order_tracking"):
            with self.subTest(tool=tool):
                case = self.fixture()
                approval = case.review()
                with self.mismatched_identity(case, tool):
                    case.assert_held(approval)
                # Restore the exact data in the approved review. Even matching
                # digests from that review must no longer allow closure.
                case.assert_held(approval)
                self.reconcile_held(case)
                case.assert_held()

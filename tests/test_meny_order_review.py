"""Managed MENY owner decisions on expired attempts, using synthetic orders only."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_meny_changed_receipts as receipts
from core import HouseholdError


class MenyOrderReviewTests(unittest.TestCase):
    def held(self, *, released=False, menu_bound=False):
        case = receipts.ManagedMenyReceipts()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.case = case
        self.shop = case.shop
        self.store = case.app.store
        self.token = case.request["confirmation_id"]
        self.review = {**case.request, "action": "review_meny_order", "order_id": "99990002"}
        self.submit = {"operation": "checkout", "action": "submit", "idempotency_key": "original-meny"}
        # Align the shared test calendar with the MENY checkout's dated display.
        slot = self.shop.delivery_slots["slots"][0]
        slot.update(slot_ref="meny:2026-09-03T09:00/12:00", provider_slot_id=None,
                    start_at="2026-09-03T09:00:00+02:00", end_at="2026-09-03T12:00:00+02:00")
        with self.store.locked() as state:
            state["pending_checkout"]["summary"]["delivery"]["slot"] = deepcopy(slot)
            if menu_bound:
                state["menu"] = receipts.fixture.CartPlanTests.menu()
                state["pending_checkout"].update(menu=deepcopy(state["menu"]), cart_only=False,
                                                 menu_ref=case.app._cart_menu_ref(state["menu"]))
                state["pending_checkout"]["summary"]["menu_attribution"] = "menu_bound"
            case.app._bind_protected_request(state, "checkout", "original-meny", self.token)
        if released:
            self.assertTrue(case.app.handle(case.request)["retry_allowed"])
        self.shop.orders.append(receipts.changed_order(merchant_created_at="2026-09-01T10:01:00+00:00"))
        case.assert_held(case.app.handle(case.request))
        self.assertEqual(self.store.read()["pending_checkout"] is None, released)
        case.restart()

    def decision(self, relation="this_purchase"):
        before = self.store.read()
        with patch.object(self.shop, "call", wraps=self.shop.call) as reads:
            review = self.case.app.handle(self.review)
        self.assertEqual(self.store.read(), before)
        self.assertFalse(review["confirmed"])
        self.assertFalse(review["retry_allowed"])
        self.assertEqual(review["order_id"], self.review["order_id"])
        self.assertEqual((review["original_total_ore"], review["observed_total_ore"]), (4000, 4100))
        self.assertEqual(review["observed_items"], self.shop.orders[0]["products"])
        self.assertEqual(review["tracking_status"], "confirmed")
        for name in ("get_order", "order_tracking"):
            self.assertIn((name, {"order_number": self.review["order_id"]}),
                          [call.args for call in reads.call_args_list])
        decision = {**self.review, "action": "resolve_meny_order", "meny_order_relation": relation,
                    "owner_authorization": {"source": "explicit_owner_instruction", "reference": "owner-message",
                                            "instruction": "Record the reviewed relation " + relation}}
        for field in ("expected_checkout_digest", "retirement_review_digest"):
            self.assertRegex(review[field], r"^[0-9a-f]{64}$")
            decision[field] = review[field]
        return decision

    def check_closed(self, decision):
        result = self.case.app.handle(decision)
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["retry_allowed"])
        self.assertEqual(result["payment_outcome"], "unknown")
        self.assertTrue(result["resolved_locally"])
        self.assertEqual(result["meny_order_relation"], decision["meny_order_relation"])
        saved = self.store.read()
        self.assertIsNone(saved["pending_checkout"])
        self.assertFalse(saved["order_snapshots"])
        resolution = saved["protected_results"][self.token]["meny_attempt"]["owner_resolution"]
        self.assertEqual(resolution["owner_authorization"], decision["owner_authorization"])
        self.assertEqual(resolution["observation"]["order"], self.shop.orders[0])
        self.case.restart()
        self.case.app.confirmation_policy = "standing"
        for request in (decision, self.submit, {**self.case.request, "action": "confirm"}, self.case.request):
            replay = self.case.app.handle(request)
            self.assertTrue(replay["idempotent"])
            self.assertFalse(replay["confirmed"])
            self.assertFalse(replay["retry_allowed"])
            self.assertEqual(replay["payment_outcome"], "unknown")
        self.assertEqual(self.shop.checkout_clicks, 1)
        self.assertIsNone(self.store.read()["pending_checkout"])
        self.case.app.confirmation_policy = "fresh"

    def fresh_confirmation(self):
        fresh = self.case.app.handle({"operation": "checkout", "action": "prepare"})
        self.assertNotEqual(fresh["confirmation_id"], self.token)
        return {"operation": "checkout", "action": "confirm", "confirmation_id": fresh["confirmation_id"]}

    def assert_blocked(self, request):
        try:
            stopped = self.case.app.handle(request)
        except HouseholdError:
            pass
        else:
            self.assertFalse(stopped.get("confirmed"))
            self.assertFalse(stopped.get("resolved_locally"))
            self.assertFalse(stopped.get("awaiting_user_payment"))
            self.assertFalse(stopped.get("retry_allowed"))
            self.assertNotIn("retirement_review_digest", stopped)
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_this_purchase_preserves_duplicate_barrier_after_restart(self):
        for released in (False, True):
            with self.subTest(released=released):
                self.held(released=released)
                decision = self.decision()
                self.check_closed(decision)
                self.assert_blocked({**decision, "meny_order_relation": "another_order"})
                self.shop.orders.clear()
                fresh = self.fresh_confirmation()
                self.assert_blocked({**fresh, "meny_retry_authorized": True})

    def test_owner_linked_menu_survives_revision_and_release_without_marking_it_ordered(self):
        for released in (False, True):
            with self.subTest(released=released):
                self.held(released=released, menu_bound=True)
                original = self.store.read()["menu"]
                self.check_closed(self.decision())
                state = self.store.read()
                self.assertEqual(state["menu"], original)
                attempt = state["protected_results"][self.token]["meny_attempt"]
                self.assertEqual(attempt["menu_ref"]["menu_id"], original["menu_id"])
                with self.store.locked() as state:
                    state["menu"].update(revision=2, digest="b" * 64)
                self.case.restart()
                status = self.case.app.handle({"operation": "status"})["workflow"]
                self.assertEqual(status["checkout_status"], "resolved_locally")
                self.assertFalse(status["settled"]["order_confirmed"])
                self.assertEqual(status["next_action"]["arguments"],
                                 {"action": "get", "order_id": self.review["order_id"]})
                self.shop.calls.clear()
                with self.assertRaisesRegex(HouseholdError, "existing MENY order"):
                    self.case.app.handle({"operation": "checkout", "action": "prepare"})
                self.assertFalse(self.shop.calls)
                self.assertEqual(self.shop.checkout_clicks, 1)

    def test_supplied_creation_time_must_establish_this_attempt(self):
        for released in (False, True):
            self.held(released=released)
            before = self.store.read()
            for timestamp in ("2026-08-31T10:00:00+00:00", "2026-09-01T10:12:00+00:00",
                              "2026-09-01T10:01:00", "unknown", None):
                with self.subTest(released=released, timestamp=timestamp):
                    with patch.dict(self.shop.orders[0], merchant_created_at=timestamp):
                        with self.assertRaisesRegex(HouseholdError, "creation time"):
                            self.case.app.handle(self.review)
                    self.assertEqual(self.store.read(), before)
            self.assertEqual(self.shop.checkout_clicks, 1)

    def test_another_order_still_needs_fresh_interactive_duplicate_risk_approval(self):
        for released in (False, True):
            with self.subTest(released=released):
                self.held(released=released)
                self.check_closed(self.decision("another_order"))
                fresh = self.fresh_confirmation()
                self.assert_blocked(fresh)
                self.case.restart()
                result = self.case.app.handle({**fresh, "meny_retry_authorized": True})
                self.assertTrue(result["awaiting_user_payment"])
                self.assertEqual(self.shop.checkout_clicks, 2)

    def test_another_order_does_not_dismiss_a_second_candidate(self):
        self.held()
        self.check_closed(self.decision("another_order"))
        fresh = self.fresh_confirmation()
        self.shop.orders.append(receipts.changed_order(orderNumber="99990003"))
        self.assert_blocked({**fresh, "meny_retry_authorized": True})

    def test_authenticated_checkout_receipt_cannot_be_set_aside_as_another_order(self):
        self.held()
        old = self.decision("another_order")
        self.shop.confirmation_order_id = self.review["order_id"]
        self.assert_blocked(old)
        self.case.assert_held(self.case.app.handle(self.case.request))
        self.shop.confirmation_order_id = None
        self.case.restart()
        self.assertEqual(self.case.app.handle(self.review)["allowed_relations"], ["this_purchase"])
        decision = self.decision()
        self.assert_blocked({**decision, "meny_order_relation": "another_order"})
        self.check_closed(decision)

    def test_missing_history_or_detail_is_not_authority_to_resolve(self):
        self.held()
        decision = self.decision()
        before = self.store.read()
        original = self.shop.call

        def missing(tool, *args, **kwargs):
            if tool == "get_orders":
                return {"orders": []}
            return original(tool, *args, **kwargs)

        with patch.object(self.shop, "call", side_effect=missing):
            self.assert_blocked(decision)
        with patch.dict(self.shop.orders[0], products=[]):
            self.assert_blocked(decision)
        with patch.dict(self.shop.orders[0], grossAmount=40.0):
            self.assert_blocked(decision)
        with patch.object(self.shop, "orders", self.shop.orders + [receipts.changed_order(orderNumber="99990003")]):
            self.assert_blocked(decision)
        self.assertEqual(self.store.read(), before)

    def test_intervening_journal_change_stops_resolution_at_commit(self):
        self.held()
        decision = self.decision()
        original = self.shop.call

        def change_during_read(tool, *args, **kwargs):
            if tool == "order_tracking":
                with self.store.locked() as state:
                    state["pending_checkout"]["meny_possible_order_ids"].append("99990003")
            return original(tool, *args, **kwargs)

        with patch.object(self.shop, "call", side_effect=change_during_read):
            self.assert_blocked(decision)
        state = self.store.read()
        self.assertEqual(state["pending_checkout"]["meny_possible_order_ids"], ["99990002", "99990003"])
        self.assertNotIn(self.token, state["protected_results"])

    def test_resolution_needs_the_exact_owner_review_without_retry_flags(self):
        self.held()
        decision = self.decision()
        saved = self.store.read()
        for changed in ({"order_id": "99990003"}, {"confirmation_id": "other"},
                        {"meny_order_relation": "ignore"}, {"owner_authorization": None},
                        {"owner_authorization": {**decision["owner_authorization"], "source": "standing"}},
                        {"expected_checkout_digest": "a" * 64}, {"retirement_review_digest": "b" * 64},
                        {"meny_retry_authorized": True}, {"occurrence": "2026-W36"}):
            with self.subTest(changed=changed):
                self.assert_blocked({**decision, **changed})
                self.assertEqual(self.store.read(), saved)

    def test_fresh_order_and_tracking_must_still_match_after_review(self):
        for released in (False, True):
            with self.subTest(released=released):
                self.held(released=released)
                decision = self.decision()
                saved = self.store.read()
                with patch.dict(self.shop.orders[0], grossAmount=44.0):
                    self.assert_blocked(decision)
                with patch.object(self.shop, "tracking", "cancelled"):
                    self.assert_blocked(decision)
                with patch.object(self.shop, "call", side_effect=HouseholdError("merchant unavailable")):
                    self.assert_blocked(decision)
                with patch.object(self.shop, "payment_waiting", True):
                    self.assert_blocked(decision)
                self.assertEqual(self.store.read(), saved)

    def test_only_managed_expired_payment_holds_without_a_handoff_are_reviewable(self):
        self.held()
        before = self.store.read()
        with patch.object(self.case.app, "_now", return_value=datetime(2026, 9, 1, 10, 1, tzinfo=timezone.utc)):
            self.assert_blocked(self.review)
        with patch.object(self.case.app, "managed_recovery", False):
            self.assert_blocked(self.review)
        with patch.object(self.shop, "payment_waiting", True):
            self.assert_blocked(self.review)
        self.assertEqual(self.store.read(), before)
        for patch_fields in ({"payment_expires_at": None}, {"payment_expires_at": "2026-09-01T10:01:00"},
                             {"occurrence": "2026-W36"}, {"order_change": {"order_id": "another"}},
                             {"meny_possible_order_ids": ["99990002", "99990003"]}):
            with self.store.locked() as state:
                state["pending_checkout"] = {**before["pending_checkout"], **patch_fields}
            self.assert_blocked(self.review)
            self.assertIsNotNone(self.store.read()["pending_checkout"])

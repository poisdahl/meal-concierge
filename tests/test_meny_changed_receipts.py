"""Managed MENY duplicate barriers around expired Vipps checkouts."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_meal_concierge as fixture
from service_common import meny_checkout_duplicate_risk, meny_order_matches_checkout


def changed_order(**values):
    return {
        "orderNumber": "99990002", "status": "confirmed", "grossAmount": 41.0,
        "deliverySlotDisplay": "torsdag 3. sep. kl. 09:00-12:00",
        "productQuantityCount": 1, "products": [{"identity": "Brokkoli 400g", "quantity": 1}],
        **values,
    }


class ManagedMenyReceipts(unittest.TestCase):
    def setUp(self):
        flow = fixture.FlowTests()
        flow.setUp()
        self.addCleanup(flow.tearDown)
        self.addCleanup(flow.doCleanups)
        self.app, self.shop, self.request = flow._meny_timeout()
        self.browser = flow.browser
        self.summary = self.app.store.read()["pending_checkout"]["summary"]

    def restart(self):
        self.app = fixture.Application(self.app.store, self.shop, self.browser)

    def assert_held(self, result):
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["retry_allowed"])
        self.assertFalse(result.get("owner_retry_available"))
        self.assertEqual(result["payment_outcome"], "unknown")
        self.assertEqual(result["possible_order_ids"], ["99990002"])
        self.assertNotIn("matching_order_ids", result)
        self.assertIn("Do not reorder", result["next"])
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_changed_or_partial_evidence_only_warns(self):
        for change in (
            {},
            {"deliverySlotDisplay": "torsdag 3. september kl. 13:00-15:00"},
            {"products": [{"identity": "Blomkål 400g", "quantity": 1}]},
            {"products": [{"identity": "Brokkoli 400g", "quantity": 2}], "productQuantityCount": 2},
            {"products": [{"identity": "Brokkoli 400g"}], "deliverySlotDisplay": "3. sep."},
            {"products": [], "deliverySlotDisplay": None},
        ):
            with self.subTest(change=change):
                order = changed_order(**change)
                self.assertIn(meny_checkout_duplicate_risk(order, self.summary), {"possible", "incomplete"})
                self.assertFalse(meny_order_matches_checkout(order, self.summary))
        other_day = changed_order(deliverySlotDisplay="fredag 4. sep. kl. 09:00-12:00")
        self.assertEqual(meny_checkout_duplicate_risk(other_day, self.summary), "unrelated")

    def test_expired_changed_order_survives_owner_retry_and_vanished_history(self):
        self.shop.payment_waiting = True
        self.assertTrue(self.app.handle(self.request)["owner_retry_available"])
        self.shop.payment_waiting = False
        self.shop.orders.append(changed_order())
        retry = {**self.request, "meny_retry_authorized": True}
        self.assert_held(self.app.handle(retry))
        self.shop.orders.clear()
        self.restart()
        self.assert_held(self.app.handle(retry))
        self.assertEqual(self.app.store.read()["pending_checkout"]["status"], "uncertain")
        self.shop.orders.append(changed_order(grossAmount=40.0))
        self.shop.confirmation_order_id = "99990002"
        self.assertTrue(self.app.handle(self.request)["confirmed"])
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_interrupted_read_can_later_establish_a_different_day(self):
        other = changed_order(deliverySlotDisplay="fredag 4. sep. kl. 09:00-12:00")
        self.shop.orders.append(other)
        original = self.shop.call

        def interrupt(tool, *args, **kwargs):
            if tool == "get_order":
                raise fixture.HouseholdError("detail unavailable")
            return original(tool, *args, **kwargs)

        with patch.object(self.shop, "call", side_effect=interrupt):
            with self.assertRaisesRegex(fixture.HouseholdError, "detail unavailable"):
                self.app.handle(self.request)
        self.shop.orders.clear()
        self.restart()
        self.assert_held(self.app.handle(self.request))
        self.shop.orders.append(other)
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        self.assertIsNone(self.app.store.read()["pending_checkout"])
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_changed_order_after_release_blocks_new_confirmation_and_replay(self):
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        fresh = self.app.handle({"operation": "checkout", "action": "prepare"})
        confirm = {**self.request, "action": "confirm", "confirmation_id": fresh["confirmation_id"]}
        self.shop.orders.append(changed_order())
        with self.assertRaisesRegex(fixture.HouseholdError, "possible MENY order"):
            self.app.handle(confirm)
        self.shop.orders.clear()
        self.restart()
        self.assert_held(self.app.handle(self.request))
        with self.assertRaisesRegex(fixture.HouseholdError, "possible MENY order"):
            self.app.handle({**confirm, "meny_retry_authorized": True})
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_standing_submit_rechecks_a_late_partial_order(self):
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        self.app.confirmation_policy = "standing"
        self.shop.orders.append(changed_order(products=[]))
        submit = {"operation": "checkout", "action": "submit", "idempotency_key": "late-receipt"}
        with self.assertRaisesRegex(fixture.HouseholdError, "possible MENY order"):
            self.app.handle(submit)
        self.shop.orders.clear()
        self.assert_held(self.app.handle(self.request))

    def test_incomplete_late_receipt_can_be_rechecked_without_forgetting_it(self):
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        self.shop.orders.append(changed_order(products=[], deliverySlotDisplay=None))
        self.assert_held(self.app.handle(self.request))
        self.shop.orders.clear()
        self.restart()
        self.assert_held(self.app.handle(self.request))
        self.shop.orders.append(changed_order(deliverySlotDisplay="fredag 4. sep. kl. 09:00-12:00"))
        result = self.app.handle(self.request)
        self.assertTrue(result["fresh_review_required"])
        self.assertFalse(result["retry_allowed"])
        self.assertNotIn("possible_order_ids", result)
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_positive_order_detail_cannot_disappear_into_a_retry(self):
        self.shop.checkout_order_detail_hint = lambda **kwargs: "99990002"
        self.shop.orders.append(changed_order(merchant_created_at="2026-09-01T10:01:00+00:00"))
        self.assertFalse(self.app.handle(self.request)["retry_allowed"])
        self.shop.orders.clear()
        del self.shop.checkout_order_detail_hint
        self.restart()
        self.assert_held(self.app.handle(self.request))

    def detail_only(self, **values):
        self.shop.checkout_order_detail_hint = lambda **kwargs: "99990002"
        self.shop.orders.append(changed_order(**values))
        original = self.shop.call

        def hide_history(tool, *args, **kwargs):
            if tool == "get_orders":
                return {"orders": []}
            return original(tool, *args, **kwargs)

        self.shop.call = hide_history

    def lose_hint(self):
        self.shop.orders.clear()
        del self.shop.checkout_order_detail_hint
        self.restart()

    def test_undated_detail_prevents_release_after_the_page_is_lost(self):
        self.detail_only()
        self.assert_held(self.app.handle(self.request))
        self.lose_hint()
        self.assert_held(self.app.handle({**self.request, "meny_retry_authorized": True}))

    def test_incomplete_detail_remains_checkable_across_restart(self):
        self.detail_only(deliverySlotDisplay=None)
        self.assert_held(self.app.handle(self.request))
        self.lose_hint()
        self.assert_held(self.app.handle(self.request))
        self.detail_only(deliverySlotDisplay="fredag 4. sep. kl. 09:00-12:00")
        self.assertFalse(self.app.handle(self.request)["retry_allowed"])
        self.lose_hint()
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_interrupted_detail_read_keeps_an_unchecked_id(self):
        self.detail_only()
        with patch.object(self.shop, "call", side_effect=fixture.HouseholdError("detail unavailable")):
            with self.assertRaisesRegex(fixture.HouseholdError, "detail unavailable"):
                self.app.handle(self.request)
        self.lose_hint()
        self.assert_held(self.app.handle(self.request))

    def test_released_detail_hidden_from_order_history_blocks_confirmation(self):
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        fresh = self.app.handle({"operation": "checkout", "action": "prepare"})
        self.detail_only()
        with self.assertRaisesRegex(fixture.HouseholdError, "possible MENY order"):
            self.app.handle({**self.request, "action": "confirm", "confirmation_id": fresh["confirmation_id"]})
        self.lose_hint()
        self.assert_held(self.app.handle(self.request))

    def test_interrupted_late_detail_keeps_an_unchecked_id(self):
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        self.detail_only()
        with patch.object(self.shop, "call", side_effect=fixture.HouseholdError("history unavailable")):
            with self.assertRaisesRegex(fixture.HouseholdError, "history unavailable"):
                self.app.handle(self.request)
        self.lose_hint()
        self.assert_held(self.app.handle(self.request))

    def test_previous_detail_does_not_block_a_released_review(self):
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        self.detail_only(merchant_created_at="2026-08-31T10:01:00+00:00")
        self.assertTrue(self.app.handle(self.request)["fresh_review_required"])
        self.lose_hint()
        self.assertTrue(self.app.handle(self.request)["fresh_review_required"])
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_changed_authenticated_receipt_is_not_confirmation_or_retry_authority(self):
        self.shop.orders.append(changed_order())
        self.shop.confirmation_order_id = "99990002"
        self.assert_held(self.app.handle(self.request))
        self.assertEqual(self.app.store.read()["pending_checkout"]["meny_confirmation_order_id"], "99990002")

    def test_released_receipt_survives_failed_history_navigation(self):
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        self.shop.confirmation_order_id = "99990002"
        with patch.object(self.shop, "call", side_effect=fixture.HouseholdError("history unavailable")):
            with self.assertRaisesRegex(fixture.HouseholdError, "history unavailable"):
                self.app.handle(self.request)
        self.shop.confirmation_order_id = None
        self.restart()
        self.assert_held(self.app.handle(self.request))
        self.app.confirmation_policy = "standing"
        with self.assertRaisesRegex(fixture.HouseholdError, "possible MENY order"):
            self.app.handle({"operation": "checkout", "action": "submit", "idempotency_key": "lost-history"})
        self.assertEqual(self.shop.checkout_clicks, 1)

    def test_unrelated_day_does_not_block_standing_submit(self):
        self.assertTrue(self.app.handle(self.request)["retry_allowed"])
        self.app.confirmation_policy = "standing"
        self.shop.orders.append(changed_order(deliverySlotDisplay="fredag 4. sep. kl. 09:00-12:00"))
        result = self.app.handle({"operation": "checkout", "action": "submit", "idempotency_key": "later-day"})
        self.assertTrue(result["awaiting_user_payment"])
        self.assertEqual(self.shop.checkout_clicks, 2)

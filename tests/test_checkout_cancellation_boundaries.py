"""A cancellation preview must not strand a dispatched checkout or change replay identity."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import HouseholdError, StateStore
from service import Application
from test_meal_concierge import CONFIG, FakeBrowser, MutableFakeOda, ODA_FIXTURE_NOW


class CheckoutCancellationBoundaries(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        clock = patch("service.now", return_value=ODA_FIXTURE_NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.oda = MutableFakeOda()
        self.browser = FakeBrowser()
        self.browser.oda = self.oda
        self.restart()

    def restart(self):
        self.store = StateStore(self.directory.name, CONFIG)
        self.app = Application(self.store, self.oda, self.browser)

    def checkout(self, action, **kwargs):
        return self.app.handle({"operation": "checkout", "action": action, **kwargs})

    def cancel(self, action, **kwargs):
        return self.app.handle({"operation": "orders", "action": "cancel_" + action, **kwargs})

    def test_preview_first_is_retired_in_the_checkout_claim_and_replays_without_a_click(self):
        token = self.cancel("prepare", order_id="old")["confirmation_id"]
        with self.store.locked() as state:
            self.app._bind_protected_request(state, "cancellation", "one-intent", token, target_id="old")
        purchase = self.checkout("prepare")["confirmation_id"]
        self.assertEqual(self.store.read()["pending_cancellation"]["confirmation_id"], token)
        submit = self.browser.submit_checkout

        def inspect_claim(*args, **kwargs):
            state = self.store.read()
            self.assertEqual(state["pending_checkout"]["status"], "clicking")
            self.assertIsNone(state["pending_cancellation"])
            self.assertEqual(state["protected_results"][token]["result"]["status"], "not_dispatched")
            return submit(*args, **kwargs)

        with patch.object(self.browser, "submit_checkout", inspect_claim):
            self.assertTrue(self.checkout("confirm", confirmation_id=purchase)["confirmed"])
        self.restart()
        self.app.confirmation_policy = "standing"
        for action, kwargs in (("confirm", {"confirmation_id": token}),
                               ("reconcile", {"confirmation_id": token}),
                               ("submit", {"idempotency_key": "one-intent"})):
            receipt = self.cancel(action, order_id="old", **kwargs)
            self.assertFalse(receipt["cancelled"])
            self.assertFalse(receipt["retry_allowed"])
            self.assertEqual(receipt["status"], "not_dispatched")
        self.assertEqual((self.browser.checkout_clicks, self.browser.cancel_clicks), (1, 0))

    def test_preview_created_after_checkout_prepare_cannot_strand_one_purchase(self):
        purchase = self.checkout("prepare")["confirmation_id"]
        self.cancel("prepare", order_id="old")
        self.assertTrue(self.checkout("confirm", confirmation_id=purchase)["confirmed"])
        self.assertTrue(self.checkout("reconcile", confirmation_id=purchase)["confirmed"])
        self.assertIsNone(self.store.read()["pending_cancellation"])
        self.assertEqual((self.browser.checkout_clicks, self.browser.cancel_clicks), (1, 0))

    def test_previous_build_stuck_after_click_recovers_only_the_original_purchase(self):
        purchase = self.checkout("prepare")["confirmation_id"]
        token = self.cancel("prepare", order_id="old")["confirmation_id"]
        with self.store.locked() as state:
            pending = state["pending_checkout"]
            pending["status"] = "uncertain"
            self.browser.submit_checkout(pending["cart"], pending["browser_review"])
        self.clock.return_value += timedelta(hours=1)
        self.restart()
        before = self.store.read()
        with self.assertRaises(HouseholdError):
            self.checkout("reconcile", confirmation_id="stale")
        self.assertEqual(self.store.read(), before)
        action = self.app.handle({"operation": "status"})["workflow"]["next_action"]
        self.assertEqual(action["arguments"], {"action": "reconcile", "confirmation_id": purchase})
        self.assertTrue(self.checkout(**action["arguments"])["confirmed"])
        self.assertTrue(self.checkout("reconcile", confirmation_id=purchase)["idempotent"])
        self.assertFalse(self.cancel("confirm", order_id="old", confirmation_id=token)["cancelled"])
        self.assertEqual((self.browser.checkout_clicks, self.browser.cancel_clicks), (1, 0))

    def test_dispatched_bound_or_incomplete_cancellation_blocks_claim_and_reconciliation(self):
        purchase = self.checkout("prepare")["confirmation_id"]
        self.cancel("prepare", order_id="old")
        original = self.store.read()
        for change in ({"status": "clicking"}, {"status": "uncertain"}, {"checkout_digest": "bound"},
                       {"checkout_confirmation_id": purchase}, {"order_change_digest": "bound"},
                       {"expires_at": "invalid"}, {"before": {}}, {"confirmation_id": purchase}):
            for action, status in (("confirm", "awaiting_confirmation"), ("reconcile", "uncertain")):
                with self.subTest(change=change, action=action):
                    with self.store.locked() as state:
                        state["pending_checkout"] = {**deepcopy(original["pending_checkout"]), "status": status}
                        state["pending_cancellation"] = {**deepcopy(original["pending_cancellation"]), **change}
                    before = self.store.read()
                    with self.assertRaisesRegex(HouseholdError, "cancellation"):
                        self.checkout(action, confirmation_id=purchase)
                    self.assertEqual(self.store.read(), before)
        self.assertEqual((self.browser.checkout_clicks, self.browser.cancel_clicks), (0, 0))

    def test_wrong_target_cannot_read_or_settle_a_pending_or_completed_cancellation(self):
        token = self.cancel("prepare", order_id="old")["confirmation_id"]
        with self.store.locked() as state:
            state["pending_cancellation"]["status"] = "uncertain"
        self.oda.tracking = "cancelled"
        for stage in ("uncertain", "completed", "legacy"):
            with self.subTest(stage=stage):
                self.restart()
                before = self.store.read()
                with patch.object(self.oda, "call", side_effect=AssertionError("wrong order lookup")):
                    for action in ("confirm", "reconcile"):
                        with self.assertRaisesRegex(HouseholdError, "does not match"):
                            self.cancel(action, order_id="different", confirmation_id=token)
                self.assertEqual(self.store.read(), before)
                self.assertTrue(self.cancel("reconcile", confirmation_id=token)["cancelled"])
                self.assertTrue(self.cancel("confirm", order_id="old", confirmation_id=token)["idempotent"])
                if stage == "completed":
                    with self.store.locked() as state:
                        state["protected_results"][token].pop("target_id")
        self.assertEqual(self.browser.cancel_clicks, 0)

    def test_completed_checkout_replay_checks_the_requested_occurrence(self):
        self.app.handle({"operation": "schedule", "action": "update", "changes": {
            "enabled": True, "auto_checkout": True, "delivery": {"weekday": "Saturday"}}})
        self.app.handle({"operation": "schedule", "action": "set_cron_job", "cron_job_id": "test-cron"})
        token = self.checkout("auto", occurrence="2026-W36")["confirmation_id"]
        self.app.confirmation_policy = "standing"
        self.assertTrue(self.checkout("submit", occurrence="2026-W36", idempotency_key="week")["confirmed"])
        self.restart()
        before = self.store.read()
        for action, kwargs in (("confirm", {"confirmation_id": token}), ("reconcile", {"confirmation_id": token}),
                               ("submit", {"idempotency_key": "week"})):
            with self.assertRaisesRegex(HouseholdError, "different purchase occurrence"):
                self.checkout(action, occurrence="2026-W37", **kwargs)
            self.assertTrue(self.checkout(action, occurrence="2026-W36", **kwargs)["idempotent"])
            self.assertTrue(self.checkout(action, **kwargs)["idempotent"])
        self.assertEqual(self.store.read(), before)
        self.assertEqual(self.browser.checkout_clicks, 1)


if __name__ == "__main__":
    unittest.main()

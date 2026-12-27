"""A managed journal and its minimum reader are published together."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import core
import history_retention as history
import test_history_retention as retention
import test_manual_delivery as delivery
from retail_mcp import RetailPreDispatchError


class ManagedRecoveryReaderTests(unittest.TestCase):
    def fixture(self, provider="oda"):
        flow = delivery.DeliveryRecoveryTests()
        self.addCleanup(flow.doCleanups)
        flow.fixture(provider)
        return flow

    def assert_requires_current_reader(self, store):
        before = store.path.read_bytes()
        saved = store.read()
        self.assertEqual(saved["version"], 16)
        self.assertIs(saved["requires_managed_recovery"], True)
        # Simulate the previous reader's v15 ceiling with the same store
        # constructor and migration path, without loading an old checkout.
        with patch.object(core, "MANAGED_RECOVERY_STATE_VERSION", 15):
            with self.assertRaisesRegex(core.HouseholdError, "newer than"):
                core.StateStore(store.directory, store.config)
        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(core.StateStore(store.directory, store.config).read(), saved)

    def test_prior_reader_refuses_pending_and_resolved_journals(self):
        for provider in ("oda", "mathem", "meny"):
            with self.subTest(provider=provider):
                flow = self.fixture(provider)
                self.assertEqual(flow.store.read()["version"], 15)
                flow.lose()
                self.assert_requires_current_reader(flow.store)
                self.assertTrue(flow.app.handle(flow.reconcile)["reconciled"])
                self.assert_requires_current_reader(flow.store)
                flow.restart()
                self.assertTrue(flow.app.handle(flow.selected)["historical"])
                self.assertEqual(flow.writes(), 1)

    def test_unpublished_claim_does_not_promote_or_dispatch(self):
        flow = self.fixture()
        before = flow.store.path.read_bytes()
        original = core._atomic_json

        def fail_claim(path, state):
            if path == flow.store.path and state.get("pending_delivery_selection"):
                self.assertEqual(state["version"], 16)
                self.assertIs(state["requires_managed_recovery"], True)
                raise OSError("failed claim publication")
            return original(path, state)

        with patch.object(core, "_atomic_json", side_effect=fail_claim):
            with self.assertRaisesRegex(OSError, "failed claim publication"):
                flow.app.handle(flow.selected)
        self.assertEqual(flow.store.path.read_bytes(), before)
        self.assertEqual(flow.writes(), 0)

    def test_release_of_a_published_unsent_claim_keeps_the_minimum_reader(self):
        flow = self.fixture()
        original = flow.shop.call

        def stopped(tool, arguments, **options):
            if tool == "select_delivery_slot":
                self.assert_requires_current_reader(flow.store)
                raise RetailPreDispatchError("stopped before dispatch")
            return original(tool, arguments, **options)

        with patch.object(flow.shop, "call", side_effect=stopped):
            with self.assertRaisesRegex(RetailPreDispatchError, "stopped before dispatch"):
                flow.app.handle(flow.selected)
        self.assertNotIn("pending_delivery_selection", flow.store.read())
        self.assert_requires_current_reader(flow.store)
        self.assertEqual(flow.writes(), 0)

    def test_unmanaged_delivery_and_plain_households_keep_the_common_format(self):
        flow = self.fixture()
        flow.lose_reply = False
        flow.app.managed_recovery = False
        # The fixture wraps managed dispatch to require its durable claim.
        flow.shop.call = delivery.FakeOda.call.__get__(flow.shop)
        self.assertTrue(flow.app.handle(flow.selected)["selected"])
        self.assertEqual(flow.store.read()["version"], 15)
        self.assertNotIn("requires_managed_recovery", flow.store.read())
        plain = core.initial_state({"provider": "none", "household": "Synthetic"})
        with self.assertRaises(core.HouseholdError):
            core.require_managed_recovery_reader(plain)
        self.assertEqual(plain["version"], 15)

    def test_retention_and_recovery_preserve_the_current_journal_and_version(self):
        state = retention.populated()
        preview = history.plan(state, today=retention.TODAY)
        archive = history.archive(state, preview)
        current = history.compact(state, preview)
        core.require_managed_recovery_reader(current)
        current["pending_delivery_selection"] = {"operation_id": "example"}
        history.track_changes(current)
        self.assertIsNotNone(history.snapshot_activity(current))
        restored = history.recover(current, archive)
        self.assertEqual(restored["pending_delivery_selection"], current["pending_delivery_selection"])
        self.assertEqual(restored["recipe_usage"], state["recipe_usage"])
        self.assertEqual(restored["version"], 16)
        self.assertIs(restored["requires_managed_recovery"], True)
        history.plan(restored, today=retention.TODAY)

    def test_inconsistent_and_future_formats_fail_before_migration_or_maintenance(self):
        config = {"provider": "oda", "household": "Synthetic"}
        with tempfile.TemporaryDirectory() as directory:
            store = core.StateStore(directory, config)
            ordinary = store.read()
            for fields in ({"version": 16}, {"version": 16, "requires_managed_recovery": 1},
                           {"version": 15, "requires_managed_recovery": True},
                           {"version": 17, "requires_managed_recovery": True}):
                with self.subTest(fields=fields):
                    state = {**deepcopy(ordinary), **fields}
                    core._atomic_json(store.path, state)
                    before = store.path.read_bytes()
                    with self.assertRaises(core.HouseholdError):
                        core.StateStore(directory, config)
                    self.assertEqual(store.path.read_bytes(), before)
                    self.assertIsNone(history.snapshot_activity(state))
                    with self.assertRaises(ValueError):
                        history.plan(state)

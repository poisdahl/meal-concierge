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
import install
import runtime_rollback
import test_history_retention as retention
import test_manual_delivery as delivery
import test_oda_checkout_identity as identity
import test_retail_checkout_attribution as checkout
from retail_mcp import RetailPreDispatchError


class ManagedRecoveryReaderTests(unittest.TestCase):
    def fixture(self, provider="oda"):
        flow = delivery.DeliveryRecoveryTests()
        self.addCleanup(flow.doCleanups)
        flow.fixture(provider)
        return flow

    def assert_requires_current_reader(self, store, version=16):
        before = store.path.read_bytes()
        saved = store.read()
        self.assertEqual(saved["version"], version)
        self.assertIs(saved["requires_managed_recovery"], True)
        # Exercise the previous reader's ceiling through the same constructor.
        feature = {16: "MANAGED_RECOVERY_STATE_VERSION", 17: "CHECKOUT_EVIDENCE_STATE_VERSION",
                   18: "UNATTRIBUTED_CLOSURE_STATE_VERSION"}[version]
        with patch.object(core, feature, version - 1):
            with self.assertRaisesRegex(core.HouseholdError, "newer than"):
                core.StateStore(store.directory, store.config)
        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(core.StateStore(store.directory, store.config).read(), saved)

    def test_unbound_oda_mobile_dispatch_requires_v18_before_a_lost_response(self):
        flow = identity.OdaCheckoutIdentityTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        with self.assertRaisesRegex(core.HouseholdError, "lost synthetic"):
            flow.submit(None, lose_ack=True)
        self.assertEqual(flow.phone_requests, 1)
        self.assert_requires_current_reader(flow.app.store, 18)
        flow.restart()
        self.assertEqual(flow.app.store.read()["pending_checkout"]["closure_history"],
                         {"seen": [], "incomplete": False})
        flow.shop.tracking = "unpaid_order"
        with patch.object(flow.browser, "checkout_vipps_order_id", create=True, return_value="new-order"):
            flow.checkout()
        self.assertEqual(flow.app.store.read()["pending_checkout"]["vipps_request_context"]["pay_response_order_id"],
                         "new-order")
        self.assertEqual(flow.phone_requests, 1)
        self.assert_requires_current_reader(flow.app.store, 18)

    def test_only_oda_can_publish_v18_and_earlier_features_cannot_lower_it(self):
        for provider in ("mathem", "meny", "none"):
            with self.subTest(provider=provider):
                state = core.initial_state({"provider": provider, "household": "Synthetic"})
                original = deepcopy(state)
                with self.assertRaises(core.HouseholdError):
                    core.require_unattributed_closure_reader(state)
                self.assertEqual(state, original)
                self.assertFalse(core.current_household_format(
                    {**state, "version": 18, "requires_managed_recovery": True}))
        flow = self.fixture()
        with flow.store.locked() as state:
            core.require_unattributed_closure_reader(state)
        flow.restart()
        with flow.store.locked() as state:
            core.require_checkout_evidence_reader(state)
            core.require_managed_recovery_reader(state)
        self.assert_requires_current_reader(flow.store, 18)

    def test_failed_v18_publication_keeps_v17_and_stops_mobile_dispatch(self):
        flow = identity.OdaCheckoutIdentityTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        store = flow.app.store
        with store.locked() as state:
            core.require_checkout_evidence_reader(state)
        original = core._atomic_json

        def fail_publication(path, state):
            if path == store.path and state["version"] == 18:
                self.assertIn("closure_history", state["pending_checkout"])
                raise OSError("failed mobile checkpoint")
            return original(path, state)

        with patch.object(core, "_atomic_json", side_effect=fail_publication):
            with self.assertRaisesRegex(OSError, "failed mobile checkpoint"):
                flow.submit(None)
        self.assertEqual(flow.phone_requests, 0)
        self.assertNotIn("closure_history", store.read()["pending_checkout"])
        self.assert_requires_current_reader(store, 17)

    def test_retail_evidence_requires_v17_through_restart_resolution_and_replay(self):
        flow = checkout.RetailCheckoutAttributionTests()
        for provider, original in (("oda", 15), ("mathem", 16)):
            with self.subTest(provider=provider), flow.shopping(provider):
                if original == 16:
                    with flow.app.store.locked() as state:
                        core.require_managed_recovery_reader(state)
                flow.dispatch()
                self.assertEqual(flow.app.store.read()["version"], original)
                other = {**deepcopy(flow.receipt), "orderNumber": "123457"}
                products = other.pop("products")
                flow.shop.orders.extend([flow.receipt, other])
                flow.assert_held()
                self.assert_requires_current_reader(flow.app.store, 17)
                flow.restart()
                pending = flow.app.store.read()["pending_checkout"]
                self.assertIn(other["orderNumber"], pending["retail_candidate_ids"])
                other.update(products=products, deliveryDate="2026-09-19",
                             deliverySlotDisplay="2026-09-19 09:00 - 12:00")
                flow.assert_only_matching_receipt()
                self.assert_requires_current_reader(flow.app.store, 17)

    def test_v16_delivery_journal_cannot_lower_the_v17_reader_after_checkout(self):
        for provider in ("oda", "mathem"):
            with self.subTest(provider=provider):
                flow = self.fixture(provider)
                with flow.store.locked() as state:
                    core.require_checkout_evidence_reader(state)
                flow.lose()
                self.assert_requires_current_reader(flow.store, 17)
                self.assertTrue(flow.app.handle(flow.reconcile)["reconciled"])
                flow.restart()
                self.assertTrue(flow.app.handle(flow.selected)["historical"])
                self.assert_requires_current_reader(flow.store, 17)
                self.assertEqual(flow.writes(), 1)

    def test_failed_evidence_publication_leaves_the_complete_v16_journal(self):
        flow = checkout.RetailCheckoutAttributionTests()
        with flow.shopping("oda"):
            flow.dispatch()
            store = flow.app.store
            with store.locked() as state:
                core.require_managed_recovery_reader(state)
            before = store.path.read_bytes()
            pending = store.read()["pending_checkout"]
            with patch.object(core, "_flush_drive_cache", side_effect=OSError("failed evidence sync")):
                with self.assertRaisesRegex(OSError, "failed evidence sync"):
                    flow.app._remember_checkout_candidates(pending, {flow.receipt["orderNumber"]})
            self.assertNotIn("retail_candidate_ids", pending)
            self.assertEqual(store.path.read_bytes(), before)
            self.assert_requires_current_reader(store)
            flow.shop.orders.append(flow.receipt)
            flow.assert_only_matching_receipt()
            self.assert_requires_current_reader(flow.app.store, 17)

    def test_native_checkout_and_other_providers_do_not_adopt_v17(self):
        flow = checkout.RetailCheckoutAttributionTests()
        for provider in ("oda", "mathem"):
            with self.subTest(provider=provider), flow.shopping(provider):
                flow.app.managed_recovery = False
                flow.dispatch(lost=False)
                state = flow.app.store.read()
                self.assertEqual(state["version"], 15)
                self.assertNotIn("requires_managed_recovery", state)
        for provider in ("meny", "none"):
            with self.subTest(provider=provider):
                state = core.initial_state({"provider": provider, "household": "Synthetic"})
                original = deepcopy(state)
                with self.assertRaises(core.HouseholdError):
                    core.require_checkout_evidence_reader(state)
                self.assertEqual(state, original)
                self.assertFalse(core.current_household_format(
                    {**state, "version": 17, "requires_managed_recovery": True}))

    def test_pre_use_rollback_cannot_discard_new_v17_evidence(self):
        self.check_rollback_after_promotion(core.require_managed_recovery_reader,
                                            core.require_checkout_evidence_reader, 17)

    def test_pre_use_rollback_cannot_discard_new_v18_evidence(self):
        self.check_rollback_after_promotion(core.require_checkout_evidence_reader,
                                            core.require_unattributed_closure_reader, 18)

    def check_rollback_after_promotion(self, prior, promote, version):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        code = home / "code"
        previous = code / ("release-" + "a" * 32)
        current = code / ("release-" + "b" * 32)
        previous.mkdir(parents=True)
        current.mkdir()
        (code / "current").symlink_to(current.name)
        config = {"household": "Synthetic", "provider": "oda"}
        install.write_json(home / "config.json", config)
        store = core.StateStore(home / "state", config)
        with store.locked() as state:
            prior(state)
        meta = {"code_root": str(code), "release": str(current),
                "paths": {"state": str(store.directory), "config": str(home / "config.json")}}
        old = {**meta, "release": str(previous)}
        backup = home / "backups" / ("before-" + "c" * 32)
        install.backup(old, backup)
        with patch.object(install, "offline"), patch.object(runtime_rollback, "old_identity", return_value=[]):
            runtime_rollback.arm(home, meta, old, backup, current, "upgrade", [])
            store = core.StateStore(store.directory, config, compact_writes=True)
            with store.locked() as state:
                promote(state)
                state["pending_checkout"] = {"confirmation_id": "synthetic", "retail_candidate_ids": ["one", "two"]}
            saved = store.path.read_bytes()
            with self.assertRaisesRegex(RuntimeError, "may have started"):
                runtime_rollback.rollback(home, meta)
        self.assertEqual(store.path.read_bytes(), saved)
        self.assertEqual((code / "current").resolve(), current)
        self.assert_requires_current_reader(store, version)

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

    def test_restoring_v16_history_preserves_later_checkout_evidence(self):
        state = retention.populated()
        core.require_managed_recovery_reader(state)
        preview = history.plan(state, today=retention.TODAY)
        archive = history.archive(state, preview)
        current = history.compact(state, preview)
        core.require_checkout_evidence_reader(current)
        current["pending_checkout"] = {"confirmation_id": "example", "retail_candidate_ids": ["one", "two"]}
        restored = history.recover(current, archive)
        self.assertEqual(restored["pending_checkout"], current["pending_checkout"])
        self.assertEqual(restored["recipe_usage"], state["recipe_usage"])
        self.assertEqual(restored["version"], 17)
        self.assertTrue(core.current_household_format(restored))
        history.plan(restored, today=retention.TODAY)

    def test_inconsistent_and_future_formats_fail_before_migration_or_maintenance(self):
        config = {"provider": "oda", "household": "Synthetic"}
        with tempfile.TemporaryDirectory() as directory:
            store = core.StateStore(directory, config)
            ordinary = store.read()
            for fields in ({"version": 16}, {"version": 16, "requires_managed_recovery": 1},
                           {"version": 15, "requires_managed_recovery": True},
                           {"version": 17}, {"version": 17, "requires_managed_recovery": 1},
                           {"version": 18}, {"version": 18, "requires_managed_recovery": 1},
                           {"version": 19, "requires_managed_recovery": True}):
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

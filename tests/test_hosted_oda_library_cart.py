"""Ordinary Oda shopping uses the same transitions against a synthetic versioned file."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
import io
import json
from pathlib import Path
import secrets
import sys
import tempfile
from threading import Barrier, Lock
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import hosted_oda_cart as cart
import hosted_oda_library as legacy
import hosted_oda_library_cart as shopping
from foreground import library_shopping_discovery, receipt_directory
import test_hosted_oda_delivery as delivery
import test_hosted_oda_library as single
import test_hosted_oda_menu as menu_fixture


class OrdinaryLibraryTests(unittest.TestCase):
    # Reuse the original provider's compare-and-swap and native observations.
    exchange = single.LibraryCartTest.exchange

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.home("original")
        self.plugin = "fixture"
        self.file = "libfile_synthetic_full_shopping"
        self.current = {"library_file_id": self.file, "version_id": "0", "text": shopping.SEED}
        self.lock = Lock()
        self.build = {"source_commit": "a" * 40, "source_sha256": "b" * 64, "installed_runtime_sha256": "c" * 64,
                      "source_modified": False, "dependencies_sha256": "d" * 64, "python": "3.12.12", "interface_version": 1}
        self.enterContext(patch.object(legacy, "exchange", self.exchange))
        self.bound = self.bind()
        self.secret = Path(self.bound["registration_file"]).read_text().strip()
        self.shop = delivery.HostedOdaDeliveryTest()
        self.shop.setUp()
        self.addCleanup(self.shop.doCleanups)
        self.operation = self.shop.identifier
        self.shop.step = self.step

    def home(self, name):
        path = self.root / name
        path.mkdir(mode=0o700)
        return path

    def bind(self, *, registration=None, state=None, build=None, checkpoint_file=None):
        return shopping.bind(state or self.state, self.file, registration, self.plugin, build or self.build,
                             io.BytesIO(), io.StringIO(), checkpoint_file=checkpoint_file)

    def step(self, action, *, state=None, operation=None, **fields):
        return shopping.run(state or self.state, operation or self.operation, {"action": action, **fields},
                            self.plugin, self.build, io.BytesIO(), io.StringIO())

    def upgrade(self, *, state=None, build=None, file_id=None, registration=None, checkpoint_file=None):
        return shopping.upgrade(state or self.state, file_id, registration, self.plugin,
                                build or self.next_build(), io.BytesIO(), io.StringIO(), checkpoint_file=checkpoint_file)

    def next_build(self):
        return {**self.build, "source_commit": "f" * 40, "source_sha256": "e" * 64}

    def test_upgrade_preserves_receipt_account_file_and_key_and_fences_old_client(self):
        self.shop.begin()
        receipt = self.step("abort")
        old_home = self.home("old-client")
        self.bind(registration=self.secret, state=old_home)
        original = cart.read_private(self.state / cart.LIBRARY_BINDING)
        journal = shopping.decrypt(original, original["version"], self.current["text"].encode())
        result = self.upgrade()
        self.assertFalse(result["dispatch"])
        self.assertEqual(result["library_version"], receipt["library_version"] + 1)
        self.assertEqual(result["registration_file"], self.bound["registration_file"])
        self.assertEqual(Path(result["registration_file"]).read_text().strip(), self.secret)
        latest = cart.read_private(self.state / cart.LIBRARY_BINDING)
        after = shopping.decrypt(latest, latest["version"], self.current["text"].encode())
        self.assertTrue(after.pop("previous_programs"))
        self.assertEqual(after, journal)
        self.assertEqual(self.upgrade(), result)
        with self.assertRaisesRegex(ValueError, "original Oda shopping file"):
            self.step("status", state=old_home)
        with self.assertRaisesRegex(ValueError, "superseded program"):
            self.upgrade(build=self.build)
        self.build = self.next_build()
        self.assertEqual(self.step("status")["status"], receipt["status"])
        self.assertEqual(self.step("begin_delivery", operation=str(uuid.uuid4()), slot_ref=delivery.SLOT,
                                   authorized_addresses=delivery.ADDRESS)["dispatch"], False)

    def test_upgrade_refuses_unreadable_historical_receipt_before_publication(self):
        self.shop.begin()
        self.step("abort")
        binding = cart.read_private(self.state / cart.LIBRARY_BINDING)
        journal = shopping.decrypt(binding, binding["version"], self.current["text"].encode())
        del journal["history"][self.operation]["delivery"]["slot_id"]
        shopping.publish(self.state, binding, journal, binding["version"], io.BytesIO(), io.StringIO())
        original = self.current.copy()
        with self.assertRaisesRegex(ValueError, "cannot reopen an original Oda shopping receipt"):
            self.upgrade()
        self.assertEqual(self.current, original)
        self.assertEqual(binding, cart.read_private(self.state / cart.LIBRARY_BINDING))

    def test_upgrade_recovers_lost_confirmation_without_another_replacement(self):
        original = cart.read_private(self.state / cart.LIBRARY_BINDING)
        with patch.object(shopping, "remember", side_effect=OSError("lost local confirmation")), self.assertRaises(OSError):
            self.upgrade()
        self.assertEqual(cart.read_private(self.state / cart.LIBRARY_BINDING), original)
        committed = self.current.copy()
        self.assertEqual(self.upgrade()["library_version"], int(committed["version_id"]))
        proof = self.root / "prior-checkpoint"
        shopping.write_json(proof, self.bound["library_checkpoint"])
        recovered = self.upgrade(state=self.home("fresh"), file_id=self.file, registration=self.secret, checkpoint_file=proof)
        self.assertEqual(recovered["library_checkpoint"], self.upgrade()["library_checkpoint"])
        self.assertEqual(self.current, committed)

    def test_upgrade_refuses_active_retired_mismatched_or_unwitnessed_registrations(self):
        fresh = self.home("fresh")
        with self.assertRaisesRegex(ValueError, "confirmed checkpoint"):
            self.upgrade(state=fresh, file_id=self.file, registration=self.secret)
        proof = self.root / "checkpoint"
        shopping.write_json(proof, self.bound["library_checkpoint"])
        with self.assertRaises(ValueError):
            self.upgrade(state=fresh, file_id=self.file, registration="2" * 64, checkpoint_file=proof)
        with patch.object(self, "plugin", "unrelated"), self.assertRaises(ValueError):
            self.upgrade(state=fresh, file_id=self.file, registration=self.secret, checkpoint_file=proof)
        active = self.shop.begin()
        with self.assertRaisesRegex(ValueError, "settle the original"):
            self.upgrade()
        self.assertEqual(int(self.current["version_id"]), active["library_version"])
        self.step("abort")
        with self.assertRaisesRegex(ValueError, "latest confirmed"):
            self.upgrade(state=fresh, file_id=self.file, registration=self.secret, checkpoint_file=proof)
        end = self.step("retire")
        shopping.write_json(proof, end["library_checkpoint"])
        with self.assertRaisesRegex(ValueError, "retired"):
            self.upgrade(state=fresh, file_id=self.file, registration=self.secret, checkpoint_file=proof)
        self.assertEqual(list(fresh.iterdir()), [])
        self.assertEqual(int(self.current["version_id"]), end["library_version"])

    def test_concurrent_old_begin_or_upgrade_wins_exclusively(self):
        old_home = self.home("competing-build")
        self.bind(registration=self.secret, state=old_home)
        barrier = Barrier(2)

        def racing(frame, stdin, stdout):
            if frame["kind"] == "replace_library_file":
                barrier.wait(timeout=5)
            return self.exchange(frame, stdin, stdout)

        with patch.object(legacy, "exchange", racing), ThreadPoolExecutor(2) as pool:
            begin = pool.submit(self.step, "begin_delivery", state=old_home, slot_ref=delivery.SLOT,
                                authorized_addresses=delivery.ADDRESS)
            upgrade = pool.submit(self.upgrade)
            self.assertEqual(sum(call.exception() is None for call in (begin, upgrade)), 1)
            self.assertEqual(int(self.current["version_id"]), 2)
        if begin.exception() is None:
            with self.assertRaisesRegex(ValueError, "settle the original"):
                self.upgrade()
        else:
            with self.assertRaisesRegex(ValueError, "original Oda shopping file"):
                self.step("status", state=old_home)

    def test_missing_enrolled_planning_home_reports_the_available_recovery_path(self):
        binding = cart.read_private(self.state / cart.LIBRARY_BINDING)
        journal = shopping.decrypt(binding, binding["version"], self.current["text"].encode())
        journal["planning_source"] = {"home": str(self.root / "missing-planner")}
        for proof, stale, recovery in ((None, False, "recover the original planning installation"),
                                       ({"format": 1}, False, "run restore_planning"),
                                       ({"format": 1}, True, "recover the original planning installation")):
            with self.subTest(proof=proof, stale=stale):
                journal.update(planning_checkpoint=proof, planning_checkpoint_stale=stale)
                shopping.publish(self.state, binding, journal, binding["version"], io.BytesIO(), io.StringIO())
                before = self.current.copy()
                with self.assertRaisesRegex(ValueError, recovery):
                    self.upgrade()
                self.assertEqual(self.current, before)

    def test_upgrade_enrolled_pre_checkpoint_menu_after_proven_in_place_planner_update(self):
        menu = menu_fixture.HostedOdaMenuTests()
        self.addCleanup(menu.doCleanups)
        menu.setUp()
        planner = shopping.hosted_oda_menu
        previous = cart.read_private(menu.home / "runtime.json")
        previous["paths"]["socket"] = str(menu.home / "socket")
        previous["runtime_identity"] = self.build
        shopping.write_json(menu.home / "runtime.json", previous)
        shopping.write_json(menu.home / "config.json", {"provider": "none", "household": "Fixture"})
        shopping.write_json(menu.planning_file, {**menu.planning, "household": "Fixture"})
        (menu.planning_file.parent / "recipes.sqlite3").touch(mode=0o600)
        planning_state = menu.planning_file.parent
        receipt_directory(planning_state, create=True)
        published = {name: legacy.digest((planning_state / name).read_bytes())
                     for name in (".foreground-receipts.json", "foreground-calls/ledger.json")}
        target = self.next_build()
        self.enterContext(patch.object(planner.install, "candidate_identity",
                                       side_effect=lambda path: self.build if path.name == "release" else target))
        self.file = "libfile_synthetic_enrolled_planner"
        self.current = {"library_file_id": self.file, "version_id": "0", "text": shopping.SEED}
        self.state = self.home("enrolled")
        shopping.bind(self.state, self.file, None, self.plugin, self.build, io.BytesIO(), io.StringIO(),
                      planning_home=str(menu.home))
        self.upgrade(build=target)
        program = Path(previous["code_root"])
        candidate = program / "release-next"
        candidate.mkdir()
        (program / "current").unlink()
        (program / "current").symlink_to(candidate)
        meta = {**previous, "previous_release": previous["release"], "release": str(candidate), "runtime_identity": target}
        shopping.write_json(menu.home / "runtime.json", meta)
        receipt = {"format": 1, "status": "armed", "release": str(candidate), "previous_manifest": previous,
                   "before": published, "after": published}
        original = self.current.copy()
        with self.assertRaisesRegex(ValueError, "recover its installer records"):
            self.upgrade(build=target)
        self.assertEqual(self.current, original)
        shopping.write_json(menu.home / "rollback.json", {**receipt, "previous_manifest": {**previous, "name": "another"}})
        with self.assertRaisesRegex(ValueError, "original enrolled"):
            self.upgrade(build=target)
        self.assertEqual(self.current, original)
        shopping.write_json(menu.home / "rollback.json", receipt)
        upgraded = self.upgrade(build=target)
        self.assertTrue(upgraded["planning_source_bound"])
        self.assertEqual(upgraded["library_version"], int(original["version_id"]) + 1)
        self.build = target
        quote = self.step("begin_menu", planning_home=str(menu.home), mode="compare", authorized_addresses=menu.addresses,
                          **{key: menu.source[key] for key in ("menu_ref", "list_ref", "stock_ref")})
        self.assertFalse(quote["dispatch"])
        self.assertIn("product_search", {row["tool"] for row in quote["hosted_request"]["tools"]})

    def test_discovery_requires_the_published_register_connection_program_and_digest(self):
        path = self.state / cart.LIBRARY_BINDING
        original = cart.read_private(path)
        self.assertEqual(library_shopping_discovery(self.state)["cart_write_command"], "library-shopping")

        for field, damaged in (("connection", "invalid"), ("program", {**original["program"], "interface_version": True}),
                               ("digest", "invalid")):
            for present in (False, True):
                with self.subTest(field=field, present=present):
                    binding = original.copy()
                    if present:
                        binding[field] = damaged
                    else:
                        del binding[field]
                    shopping.write_json(path, binding)
                    discovered = library_shopping_discovery(self.state)
                    self.assertEqual(discovered["library_shopping_recovery"], "library-shopping-bind")
                    self.assertNotIn("cart_write_command", discovered)
                    self.assertNotIn("checkout_vipps_start", discovered)

    def test_unpublished_first_bind_resumes_from_original_local_registration(self):
        self.file = "libfile_pending_first_bind"
        self.current = {"library_file_id": self.file, "version_id": "0", "text": shopping.SEED}
        state = self.home("initial-bind")
        planning = self.home("planning")

        def bind_original():
            return shopping.bind(state, self.file, None, self.plugin, self.build,
                                 io.BytesIO(), io.StringIO(), planning_home=planning)

        with patch.object(shopping.hosted_oda_menu, "bind_registered_source", return_value={"home": str(planning)}) as source:
            with patch.object(legacy, "replace_current", side_effect=OSError("interrupted before publication")), \
                    self.assertRaises(OSError):
                bind_original()
            self.assertEqual(self.current["version_id"], "0")
            path = state / cart.LIBRARY_BINDING
            saved = cart.read_private(path)
            self.assertEqual(cart.read_private(state / cart.GENERATION_NAME), shopping.ownership_marker(saved))
            self.assertTrue(library_shopping_discovery(state)["library_shopping_interrupted"])
            path.unlink()
            with self.assertRaisesRegex(ValueError, "first use requires"):
                self.bind(state=self.home("seed-with-key"), registration=saved["registration"])
            shopping.write_json(path, saved)
            bound = bind_original()
            self.assertEqual(source.call_count, 2)
        self.assertTrue(bound["planning_source_bound"])
        self.assertEqual(bound["registration_sha256"], shopping.ownership_marker(saved)["private_registration_sha256"])
        self.assertEqual(bound["library_version"], 1)

    def test_published_register_with_conflicting_local_marker_reopens_in_clean_home(self):
        marker = self.state / cart.GENERATION_NAME
        shopping.write_json(marker, {"library_shopping_file": "libfile_other", "private_registration_sha256": "e"*64})
        with self.assertRaisesRegex(ValueError, "recover the original household"):
            self.bind(registration=self.secret)
        checkpoint = self.root / "original-checkpoint.json"
        shopping.write_json(checkpoint, self.bound["library_checkpoint"])
        original = self.current.copy()
        result = self.bind(state=self.home("clean-scratch"), registration=self.secret, checkpoint_file=checkpoint)
        self.assertEqual(result["library_checkpoint"], self.bound["library_checkpoint"])
        self.assertFalse(result["planning_source_bound"])
        self.assertIn("Rebinding this file cannot add a planning home", result["next"])
        self.assertEqual(self.current, original)

    def test_registered_reservation_survives_cold_ack_and_archives_original_receipt(self):
        write = self.shop.step("observe_delivery", **self.shop.observation(self.shop.preflight()))
        self.assertEqual(write["hosted_request"]["tool"], "select_delivery_slot")
        self.assertTrue(write["dispatch"])
        self.state = self.home("cold")
        self.build["installed_runtime_sha256"] = "e" * 64
        self.bind(registration=self.secret)
        self.assertNotIn("hosted_request", self.step("status"))
        end = self.shop.verify(self.shop.acknowledge(write, slot=delivery.selected_slot()))
        self.assertEqual(end["status"], "delivery_reserved")
        other = str(uuid.uuid4())
        self.step("begin_delivery", operation=other, slot_ref=delivery.SLOT, authorized_addresses=delivery.ADDRESS)
        self.assertEqual(self.step("status")["status"], "delivery_reserved")
        self.step("abort", operation=other)
        with self.assertRaisesRegex(ValueError, "account"):
            self.step("begin_delivery", operation=str(uuid.uuid4()), slot_ref=delivery.SLOT,
                      authorized_addresses=[{"id": 19, "isSelected": True}])
        self.step("retire", operation=other)
        self.assertTrue(self.step("status")["library_retired"])
        with self.assertRaisesRegex(ValueError, "retired"):
            self.step("begin_delivery", operation=str(uuid.uuid4()), slot_ref=delivery.SLOT, authorized_addresses=delivery.ADDRESS)

    def test_cold_file_requires_original_key_program_connection_and_revision(self):
        self.assertNotIn(self.secret, json.dumps(self.bound))
        self.assertEqual(Path(self.bound["registration_file"]).stat().st_mode & 0o777, 0o600)
        initial = dict(self.current)
        self.shop.begin()
        for value in (self.secret, self.operation, "delivery_read", "address_id"):
            self.assertNotIn(value, self.current["text"])
        home = self.home("cold")
        for key, program in ((None, self.build), ("c" * 64, self.build), (self.secret, {**self.build, "source_sha256": "1" * 64})):
            with self.assertRaises(ValueError):
                self.bind(state=home, registration=key, build=program)
        with patch.object(self, "plugin", "other"), self.assertRaises(ValueError):
            self.bind(state=home, registration=self.secret)
        self.bind(state=home, registration=self.secret)
        latest = self.current
        self.current = initial
        with self.assertRaisesRegex(ValueError, "rolled back"):
            self.step("status", state=home)
        self.current["version_id"] = latest["version_id"]
        with self.assertRaises(ValueError):
            self.bind(state=self.home("new-cache"), registration=self.secret)
        self.current = latest
        envelope = json.loads(latest["text"])
        envelope["sealed"] = "a" * len(envelope["sealed"])
        self.current = {**latest, "text": json.dumps(envelope)}
        with self.assertRaisesRegex(ValueError, "authentication"):
            self.bind(state=self.home("tampered"), registration=self.secret)

    def test_saved_checkpoint_rejects_an_authentic_older_version_after_complete_scratch_loss(self):
        first = self.current.copy()
        expected = self.shop.begin()["library_checkpoint"]
        latest = self.current.copy()
        proof = self.root / "saved-checkpoint.json"
        proof.write_text(json.dumps(expected))
        cold = self.home("cold-with-checkpoint")
        self.current = first
        with self.assertRaisesRegex(ValueError, "last confirmed checkpoint"):
            self.bind(state=cold, registration=self.secret, checkpoint_file=proof)
        self.assertEqual(list(cold.iterdir()), [])
        self.current = latest
        proof.write_text(json.dumps({**expected, "sha256": "0" * 64}))
        with self.assertRaisesRegex(ValueError, "last confirmed checkpoint"):
            self.bind(state=cold, registration=self.secret, checkpoint_file=proof)
        proof.write_text(json.dumps(expected))
        self.assertEqual(self.bind(state=cold, registration=self.secret, checkpoint_file=proof)["library_checkpoint"], expected)
        proof.write_text(json.dumps(self.bound["library_checkpoint"]))
        self.assertEqual(self.bind(state=cold, registration=self.secret, checkpoint_file=proof)["library_checkpoint"], expected)

    def test_two_scratch_installations_racing_same_financial_observation_release_once(self):
        started = self.step("begin_vipps_checkout", slot_ref=delivery.SLOT,
                            authorized_addresses=delivery.ADDRESS, maximum_payable_ore=4900)
        review = self.step("observe_delivery", **self.shop.vipps_observation(started))
        preflight = self.step("approve_vipps_checkout", review_digest=review["review_digest"], approved_total_ore=4900)
        observation = self.shop.vipps_observation(preflight, preflight=True)
        homes = [self.home("first"), self.home("second")]
        for path in homes:
            self.bind(registration=self.secret, state=path)
        barrier = Barrier(2)

        def racing(frame, stdin, stdout):
            if frame["kind"] == "replace_library_file":
                barrier.wait(timeout=5)
            return self.exchange(frame, stdin, stdout)

        with patch.object(legacy, "exchange", racing), ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(self.step, "observe_delivery", state=path, **observation) for path in homes]
            outcomes = [call.exception() or call.result() for call in calls]
        writes = [result for result in outcomes if isinstance(result, dict) and result["dispatch"]]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["hosted_request"]["native_browser"]["action"], "submit_vipps_checkout")
        self.assertEqual(sum(isinstance(outcome, ValueError) for outcome in outcomes), 1)
        self.assertNotIn("hosted_request", self.step("status"))
        with self.assertRaises(ValueError):
            self.step("observe_delivery", **observation)

    def test_expired_owner_handoff_never_returns_actionable_ending(self):
        started = self.step("begin_checkout", slot_ref=delivery.SLOT, authorized_addresses=delivery.ADDRESS,
                            payment_method="vipps", owner_handoff=True)
        facts = self.shop.checkout_observation(started, preflight=True)
        facts.pop("checkout")
        original = self.shop.clock.return_value

        def delayed(frame, stdin, stdout):
            reply = self.exchange(frame, stdin, stdout)
            if frame["kind"] == "replace_library_file":
                self.shop.clock.return_value = original + timedelta(minutes=4)
            return reply

        with patch.object(legacy, "exchange", delayed):
            out = self.step("observe_delivery", **facts)
        self.assertEqual(out["notice"], "permit_expired_before_release")
        self.assertFalse(out["dispatch"])
        self.assertNotIn("owner_handoff_ready", out)
        self.assertFalse(out["handoff"]["owner_completion_current"])
        historical = self.step("status")
        self.assertEqual(historical["status"], "checkout_owner_pending")
        self.assertFalse(historical["handoff"]["owner_completion_current"])
        self.assertNotIn("hosted_request", historical)

    def test_vipps_handoff_followup_and_original_purchase_receipt_survive_reopen(self):
        submitted = self.shop.submit_vipps()
        guidance = submitted["checkout_followup"]
        for step in ("Return control", "Waiting for you", "Ferdig", "recheck_checkout",
                     "observe_checkout_order", "before a planned cancellation"):
            self.assertIn(step, guidance)

        fresh = self.home("after-handoff")
        self.bind(registration=self.secret, state=fresh)
        pending = self.step("status", state=fresh)
        self.assertEqual(pending["checkout_followup"], guidance)
        self.assertFalse(pending["dispatch"])
        self.assertNotIn("hosted_request", pending)
        self.assertNotIn("checkout_order", pending)

        read = self.step("recheck_checkout", state=fresh, confirmation=self.shop.checkout_confirmation("new"))
        self.assertIn("checkout_followup", read)
        receipt = self.shop.receipt_observation(read, "new")
        receipt["browser"]["payment_label"] = "Betalt med Vipps"
        early = self.step("observe_checkout_order", state=fresh, **receipt)
        self.assertEqual(early["status"], "checkout_readback")
        self.assertEqual(self.step("status")["checkout_order"]["order_id"], "new")

        self.shop.clock.return_value += timedelta(minutes=1)
        read = self.step("recheck_checkout", state=fresh)
        receipt = self.shop.receipt_observation(read, "new")
        receipt["browser"]["payment_label"] = "Betalt med Vipps"
        recorded = self.step("observe_checkout_order", state=fresh, **receipt)
        self.assertEqual(recorded["status"], "checkout_confirmed")
        reopened = self.step("status")
        self.assertEqual(reopened["checkout_order"]["order_id"], "new")
        self.assertEqual(reopened["checkout_order"]["payment_observation"], "paid")
        self.assertNotIn("checkout_followup", reopened)

    def test_lost_checkout_publication_ack_keeps_original_fenced(self):
        start = self.step("begin_saved_card_checkout", slot_ref=delivery.SLOT, authorized_addresses=delivery.ADDRESS)
        review = self.step("observe_delivery", **self.shop.checkout_observation(start))
        preflight = self.step("approve_saved_card_checkout", review_digest=review["review_digest"], approved_total_ore=4900)
        observation = self.shop.checkout_observation(preflight, preflight=True)

        def lost(frame, stdin, stdout):
            reply = self.exchange(frame, stdin, stdout)
            if frame["kind"] == "replace_library_file":
                raise EOFError("simulated lost acknowledgement")
            return reply

        with patch.object(legacy, "exchange", lost), self.assertRaises(EOFError):
            self.step("observe_delivery", **observation)
        self.assertNotIn("masked_card", self.current["text"])
        self.assertNotIn("•••• 4321", self.current["text"])
        fresh = self.home("fresh")
        self.bind(registration=self.secret, state=fresh)
        result = self.step("status", state=fresh)
        self.assertEqual(result["status"], "checkout_dispatched")
        self.assertFalse(result["dispatch"])
        self.assertNotIn("hosted_request", result)
        with self.assertRaises(ValueError):
            self.step("observe_delivery", state=fresh, **observation)

    def test_only_the_live_publisher_can_withdraw_its_unreleased_single_unit_frames(self):
        self.addresses = delivery.ADDRESS
        observe = lambda frame, quantity: single.LibraryCartTest.observe(self, frame, quantity)
        self.step("begin", isolated_new_cart=True, product_id=single.PRODUCT, authorized_addresses=self.addresses)
        checking = self.step("retry_read")["hosted_request"]
        self.step(**observe(checking, 0))
        for action, quantity, expected in (("add", 0, "baseline_verified"), ("remove", 1, "added")):
            checking = self.step(action)["hosted_request"]
            before = int(self.current["version_id"])
            original_time = self.shop.clock.return_value

            def delay(frame, stdin, stdout):
                answer = self.exchange(frame, stdin, stdout)
                if frame["kind"] == "replace_library_file":
                    self.shop.clock.return_value = original_time + timedelta(minutes=3)
                return answer

            with patch.object(legacy, "exchange", delay):
                withdrawn = self.step(**observe(checking, quantity))
            self.assertEqual((withdrawn["status"], withdrawn["notice"], withdrawn["library_version"]),
                             (expected, "permit_expired_before_release", before + 2))
            self.assertNotIn("hosted_request", withdrawn)
            self.assertFalse(withdrawn["dispatch"])
            fresh = self.step(action)["hosted_request"]
            write = self.step(**observe(fresh, quantity))
            self.assertTrue(write["dispatch"])
            self.assertNotEqual(checking["frame_id"], fresh["frame_id"])
            readback = self.step(**single.LibraryCartTest.ack(self, write["hosted_request"], 1 - quantity))
            end = self.step(**observe(readback["hosted_request"], 1 - quantity))
        self.assertEqual(end["status"], "restored")

    def test_reserved_cart_menu_comparison_reopens_from_private_library_without_a_write_permit(self):
        menu = menu_fixture.HostedOdaMenuTests()
        self.addCleanup(menu.doCleanups)
        menu.setUp()
        self.enterContext(patch.object(shopping.hosted_oda_menu, "registered_source",
                                       side_effect=lambda *args: nullcontext()))
        first = self.step("begin_menu", planning_home=str(menu.home), mode="compare", authorized_addresses=menu.addresses,
                          **{key: menu.source[key] for key in ("menu_ref", "list_ref", "stock_ref")})
        baseline = menu_fixture.cart_data({menu_fixture.TOMATO: 1}, grouped=True)
        baseline["deliverySlot"] = {"id": 123}
        self.step("observe_menu_search", **menu.reads(first, data=baseline))
        self.step("select_menu", choices=menu.choices)
        cold = self.home("reopened-menu-comparison")
        self.bind(state=cold, registration=self.secret)
        result = self.step("status", state=cold)
        self.assertEqual(result["cart_evidence_scope"], "menu_cart_comparison")
        self.assertTrue(result["delivery_slot_selected"])
        self.assertFalse(result["dispatch"])
        self.assertNotIn("review_digest", result)

    def test_accepted_menu_prices_survive_cold_rebind_and_release_delivery(self):
        menu = menu_fixture.HostedOdaMenuTests()
        self.addCleanup(menu.doCleanups)
        menu.setUp()
        menu.step = self.step
        self.enterContext(patch.object(shopping.hosted_oda_menu, "registered_source",
                                       side_effect=lambda *args: nullcontext()))
        filled = menu.added_at_changed_prices()
        result = self.step("observe_cart_prices", **menu.reads(self.step("review_cart_prices"), data=filled))
        review = result["cart_price_review"]
        self.state = self.home("cold-price-review")
        self.build["installed_runtime_sha256"] = "e" * 64
        self.bind(registration=self.secret)
        self.assertEqual(self.step("status")["cart_price_review"], review)
        approved = self.step("approve_cart_prices", review_digest=review["review_digest"],
                             approved_cart_total_ore=review["cart_payable_ore"])
        self.assertFalse(approved["dispatch"])
        self.state = self.home("cold-price-confirmation")
        self.bind(registration=self.secret)
        self.assertTrue(self.step("status")["cart_price_review"]["approved"])
        retried = self.step("retry_read")
        self.assertNotEqual(retried["hosted_request"]["frame_id"], approved["hosted_request"]["frame_id"])
        self.assertEqual(retried["hosted_request"]["expires_at"], approved["hosted_request"]["expires_at"])
        verified = self.step("observe_cart_prices", **menu.reads(retried, data=filled))
        self.assertEqual(verified["status"], "applied")
        self.assertFalse(verified["dispatch"])
        binding = cart.read_private(self.state / cart.LIBRARY_BINDING)
        journal = shopping.decrypt(binding, binding["version"], self.current["text"].encode())
        self.assertEqual(journal["ledger"]["write_generation"], 1)
        self.assertIsNone(journal["ledger"]["current"])
        self.assertEqual(journal["history"][self.operation]["menu"]["cart_price_review"]["cart_payable_ore"],
                         review["cart_payable_ore"])
        ready = self.step("begin_delivery", operation=str(uuid.uuid4()), slot_ref=delivery.SLOT,
                          authorized_addresses=menu.addresses)
        self.assertEqual(ready["status"], "delivery_read")

    def test_unreleased_menu_add_and_linked_restoration_both_require_fresh_checks(self):
        menu = menu_fixture.HostedOdaMenuTests()
        self.addCleanup(menu.doCleanups)
        menu.setUp()
        menu.step = self.step
        # This fixture already provides its own independent, locked planning home.
        self.enterContext(patch.object(shopping.hosted_oda_menu, "registered_source",
                                       side_effect=lambda *args: nullcontext()))
        baseline = menu_fixture.cart_data({menu_fixture.TOMATO: 1, menu_fixture.OATS: 2})
        filled = menu_fixture.cart_data({menu_fixture.TOMATO: 2, menu_fixture.OATS: 2, menu_fixture.PASTA: 1})

        def withdraw(preflight, quantities, expected):
            original = self.shop.clock.return_value

            def slow_permit(frame, stdin, stdout):
                answer = self.exchange(frame, stdin, stdout)
                if frame["kind"] == "replace_library_file":
                    self.shop.clock.return_value = original + timedelta(minutes=3)
                return answer
            with patch.object(legacy, "exchange", slow_permit):
                result = self.step("observe", **menu.reads(preflight, data=quantities))
            self.assertEqual((result["status"], result["notice"], result["dispatch"]),
                             (expected, "permit_expired_before_release", False))
            self.assertNotIn("hosted_request", result)

        withdraw(menu.pre_add_existing(baseline), baseline, "baseline_verified")
        addition = self.step("observe", **menu.reads(self.step("add"), data=baseline))
        self.assertTrue(addition["dispatch"])
        application = self.step("observe", **menu.reads(menu.ack(addition, filled), data=filled))
        self.assertEqual(application["status"], "applied")

        applied_id, self.operation = self.operation, str(uuid.uuid4())
        withdraw(self.step("restore_menu", applied_operation_id=applied_id), filled, "added")
        removal = self.step("observe", **menu.reads(self.step("remove"), data=filled))
        self.assertTrue(removal["dispatch"])
        restored = self.step("observe", **menu.reads(menu.ack(removal, baseline), data=baseline))
        self.assertEqual((restored["status"], restored["restoration_amounts_match"]), ("restored", True))
        binding = cart.read_private(self.state / cart.LIBRARY_BINDING)
        journal = shopping.decrypt(binding, binding["version"], self.current["text"].encode())
        self.assertEqual(journal["ledger"]["write_generation"], 4)
        self.assertEqual(journal["history"][applied_id]["add_write_generation"], 2)

    def test_order_eligibility_checks_same_account_order_and_drift_without_owner_handoff(self):
        order = "SYNTHETIC"
        open_read = lambda operation: self.step("begin_order_eligibility", operation=operation, order_id=order,
                                                authorized_addresses=delivery.ADDRESS)["hosted_request"]
        frame = open_read(self.operation)
        stamp = self.shop.clock.return_value.isoformat()
        args = {"frame_id": frame["frame_id"], "plugin_id": self.plugin, "addresses": delivery.ADDRESS,
                "address_observed_at": stamp, "order_observed_at": stamp, "order": self.shop.order_fixture(order),
                "tracking": {"orderNumber": order, "status": "paid_and_modifiable"},
                "browser": {"url": f"https://oda.com/no/account/orders/{order}/", "order_number": order,
                            "browser_id": "synthetic", "tab_id": "original", "address_edit_path": "/no/account/delivery/edit/7/",
                            "total_ore": 4900, "delivery_date": delivery.DATE, "available_changes": ["items"]}}
        with self.assertRaisesRegex(ValueError, "context changed"):
            self.step("observe_order_eligibility", **{**args, "addresses": [{"id": 9, "isSelected": True}]})
        with self.assertRaisesRegex(ValueError, "exact order"):
            self.step("observe_order_eligibility", **{**args, "browser": {**args["browser"], "order_number": "OTHER"}})
        report = self.step("observe_order_eligibility", **args)
        self.assertEqual((report["status"], report["eligible_changes"], report["dispatch"]), ("order_eligibility_observed", ["items"], False))
        for field in ("owner_handoff_ready", "handoff", "handoff_ready", "completion", "order_url"):
            self.assertNotIn(field, report)
        self.assertNotIn("eligible_changes", self.step("status"))
        with self.assertRaisesRegex(ValueError, "undisturbed"):
            self.step("observe_order_eligibility", **args)
        reader = str(uuid.uuid4())
        later = open_read(reader)
        ordinary = str(uuid.uuid4())
        self.step("begin_delivery", operation=ordinary, slot_ref=delivery.SLOT, authorized_addresses=delivery.ADDRESS)
        args["frame_id"] = later["frame_id"]
        with self.assertRaisesRegex(ValueError, "settle"):
            self.step("observe_order_eligibility", operation=reader, **args)
        self.step("abort", operation=ordinary)
        with self.assertRaisesRegex(ValueError, "undisturbed"):
            self.step("observe_order_eligibility", operation=reader, **args)

    def test_cancelled_tracking_reopens_without_change_controls_or_a_new_observation(self):
        order = "SYNTHETIC"
        start = self.step("begin_order_eligibility", order_id=order, authorized_addresses=delivery.ADDRESS)
        frame = start["hosted_request"]
        self.assertEqual([read["tool"] for read in frame["tools"]], ["get_delivery_addresses", "order_tracking", "get_order"])
        issued = self.shop.clock.return_value
        address_observed_at = (issued + timedelta(seconds=1)).isoformat()
        order_observed_at = (issued + timedelta(seconds=2)).isoformat()
        self.shop.clock.return_value = issued + timedelta(seconds=3)
        report = self.step("observe_order_eligibility", frame_id=frame["frame_id"],
                           plugin_id=self.plugin, addresses=delivery.ADDRESS, address_observed_at=address_observed_at,
                           tracking={"orderNumber": order, "status": "cancelled"}, order=None, browser=None,
                           order_observed_at=order_observed_at)
        self.assertEqual(report["observed_at"], order_observed_at)
        self.shop.clock.return_value += timedelta(days=1)
        cold = self.home("reopened-cancellation")
        self.bind(state=cold, registration=self.secret)
        receipt = self.step("status", state=cold)
        self.assertEqual(receipt, {
            "ok": True, "status": "historical_order_eligibility", "operation_id": self.operation,
            "dispatch": False, "library_version": report["library_version"], "library_checkpoint": report["library_checkpoint"],
            "order_id": order, "tracking": "cancelled", "observed_at": order_observed_at,
        })

    def test_historical_terminal_tracking_uses_only_evidence_stored_for_that_order(self):
        order = "SYNTHETIC"
        binding = cart.read_private(self.state / cart.LIBRARY_BINDING)
        journal = shopping.decrypt(binding, binding["version"], self.current["text"].encode())
        # Reopen records in the existing format, including ones without full observation details.
        reports = [
            ({"order_id": order, "tracking": "cancelled"}, {"order_id": order, "tracking": "cancelled"}),
            ({"order_id": order, "tracking": "delivered"}, {"order_id": order, "tracking": "delivered"}),
            ({"order_id": order, "tracking": "failed"}, {"order_id": order, "tracking": "failed"}),
            ({"order_id": order, "eligible_changes": ["cancel"]}, {}),
            ({"order_id": "OTHER", "tracking": "cancelled"}, {}),
        ]
        records = {str(uuid.uuid4()): (report, expected) for report, expected in reports}
        journal["order_reports"] = {key: {"order_id": order, "result": report} for key, (report, _) in records.items()}
        shopping.publish(self.state, binding, journal, binding["version"], io.BytesIO(), io.StringIO())
        cold = self.home("reopened-eligibility")
        self.bind(state=cold, registration=self.secret)
        for operation, (_, expected) in records.items():
            with self.subTest(operation=operation):
                receipt = self.step("status", state=cold, operation=operation)
                self.assertEqual(receipt["status"], "historical_order_eligibility")
                self.assertFalse(receipt["dispatch"])
                self.assertEqual({k: receipt[k] for k in ("order_id", "tracking", "observed_at") if k in receipt}, expected)
                self.assertNotIn("eligible_changes", receipt)

    def test_existing_v1_or_canonical_registration_cannot_change_storage(self):
        for filename, value in ((cart.LIBRARY_BINDING, {"file": "libfile_prior", "retired": False}),
                                (cart.BINDING_NAME, {"registry": "original"}), (cart.GENERATION_NAME, {"key": "old"})):
            with self.subTest(filename=filename):
                home = self.home(filename)
                shopping.write_json(home / filename, value)
                with self.assertRaises(ValueError):
                    self.bind(state=home, registration=self.secret)
        with self.assertRaisesRegex(ValueError, "ordinary"):
            legacy.bind(self.state, self.file, None, self.plugin, io.BytesIO(), io.StringIO())
        with self.assertRaisesRegex(ValueError, "ordinary"):
            legacy.run(self.state, self.operation, {"action": "retire"}, self.plugin, self.build, io.BytesIO(), io.StringIO())


class SameFileTransferTests(unittest.TestCase):
    def setUp(self):
        self.v1 = single.LibraryCartTest()
        self.v1.setUp()
        self.addCleanup(self.v1.doCleanups)
        self.enterContext(patch.object(legacy, "exchange", self.v1.exchange))
        self.new_key = secrets.token_hex(32)

    def restored(self):
        write = self.v1.step(self.v1.ready())
        read = self.v1.step(self.v1.ack(write["hosted_request"], 1))
        self.v1.step(self.v1.observe(read["hosted_request"], 1))
        deleting = self.v1.step({"action": "remove"})["hosted_request"]
        removal = self.v1.step(self.v1.observe(deleting, 1))
        verify = self.v1.step(self.v1.ack(removal["hosted_request"], 0))
        return self.v1.step(self.v1.observe(verify["hosted_request"]))

    def transfer(self, key=None):
        return shopping.bind(self.v1.state, self.v1.file, key or self.new_key, self.v1.plugin, self.v1.build,
                             io.BytesIO(), io.StringIO(), transfer_one_product=True)

    def shopping(self, action, *, home=None, operation=None, **fields):
        return shopping.run(home or self.v1.state, operation or self.v1.operation, {"action": action, **fields},
                            self.v1.plugin, self.v1.build, io.BytesIO(), io.StringIO())

    def test_original_receipts_account_and_uuids_survive_exact_one_revision(self):
        previous = self.restored()
        old = cart.read_private(self.v1.state / cart.LIBRARY_BINDING)
        old_data = self.v1.current["text"].encode()
        with self.assertRaisesRegex(ValueError, "separate new"):
            self.transfer(self.v1.enrolled["registration"])
        with self.assertRaises(ValueError):
            shopping.bind(self.v1.state, self.v1.file, self.new_key, self.v1.plugin, self.v1.build, None, None)
        receipt = self.transfer()
        self.assertEqual(receipt["library_version"], old["version"] + 1)
        self.assertEqual(receipt["one_product_source_version"], old["version"])
        self.assertNotIn(self.v1.enrolled["registration"], self.v1.current["text"])
        with self.assertRaises(ValueError):
            legacy.open_checkpoint(old, receipt["library_version"], self.v1.current["text"].encode())
        historical = self.shopping("status")
        self.assertTrue(historical["add_acknowledged"] and historical["remove_acknowledged"])
        self.assertEqual(historical["source_commit"], previous["source_commit"])
        self.assertEqual(historical["one_product_source_sha256"], legacy.digest(old_data))
        self.assertNotIn("hosted_request", historical)
        self.assertEqual(self.transfer()["library_version"], receipt["library_version"])
        with self.assertRaisesRegex(ValueError, "historical one-product"):
            self.shopping("begin", **{k: v for k, v in self.v1.begin.items() if k != "action"})
        fresh = self.v1.fresh_home("cold-v2")
        shopping.bind(fresh, self.v1.file, self.new_key, self.v1.plugin, self.v1.build, None, None)
        self.assertEqual(self.shopping("status", home=fresh), historical)
        with self.assertRaisesRegex(ValueError, "account"):
            self.shopping("begin_delivery", operation=str(uuid.uuid4()), home=fresh, slot_ref=delivery.SLOT,
                          authorized_addresses=[{"id": 29, "isSelected": True}])
        start = self.shopping("begin_delivery", operation=str(uuid.uuid4()), home=fresh,
                              slot_ref=delivery.SLOT, authorized_addresses=self.v1.addresses)
        self.assertEqual(start["status"], "delivery_read")
        self.assertFalse(start["dispatch"])

    def test_upgrade_verifies_transferred_one_product_receipts_before_publication(self):
        archived = self.v1.operation
        self.v1.step(self.v1.begin)
        self.v1.step({"action": "abort"})
        self.v1.operation = str(uuid.uuid4())
        self.restored()
        self.transfer()
        self.v1.build = {**self.v1.build, "source_commit": "f" * 40, "source_sha256": "e" * 64}
        binding = cart.read_private(self.v1.state / cart.LIBRARY_BINDING)
        journal = shopping.decrypt(binding, binding["version"], self.v1.current["text"].encode())
        source = journal["one_product_transfer"]["journal"]
        for record in (source["current"], source["history"][archived]):
            product = record.pop("product_id")
            shopping.publish(self.v1.state, binding, journal, binding["version"], io.BytesIO(), io.StringIO())
            before = self.v1.current.copy()
            with self.assertRaisesRegex(ValueError, "cannot reopen an original Oda shopping receipt"):
                shopping.upgrade(self.v1.state, None, None, self.v1.plugin, self.v1.build, io.BytesIO(), io.StringIO())
            self.assertEqual(self.v1.current, before)
            record["product_id"] = product
        shopping.publish(self.v1.state, binding, journal, binding["version"], io.BytesIO(), io.StringIO())
        shopping.upgrade(self.v1.state, None, None, self.v1.plugin, self.v1.build, io.BytesIO(), io.StringIO())
        self.assertEqual(self.shopping("status", operation=archived)["status"], "aborted")
        self.assertEqual(self.shopping("status")["receipt_scope"], "historical_one_product")

    def test_lost_confirmation_and_partial_local_marker_repair_without_second_upload(self):
        self.restored()
        original_version = int(self.v1.current["version_id"])
        def withheld(frame, stdin, stdout):
            result = self.v1.exchange(frame, stdin, stdout)
            if frame["kind"] == "replace_library_file":
                raise EOFError("simulated lost finalization")
            return result

        with patch.object(legacy, "exchange", withheld), self.assertRaises(EOFError):
            self.transfer()
        self.assertEqual(int(self.v1.current["version_id"]), original_version + 1)
        with self.assertRaises(ValueError):
            self.v1.step({"action": "status"})
        with self.assertRaises(ValueError):
            self.transfer(secrets.token_hex(32))
        with patch.object(shopping, "remember", side_effect=OSError("interrupted local pin")), self.assertRaises(OSError):
            self.transfer()
        self.assertNotIn("format", cart.read_private(self.v1.state / cart.LIBRARY_BINDING))
        repair = self.transfer()
        self.assertEqual(repair["library_version"], original_version + 1)
        self.assertEqual(self.shopping("status")["status"], "restored")

    def test_pending_reconciled_empty_retired_and_stale_sources_cannot_move(self):
        with self.assertRaisesRegex(ValueError, "restored cart"):
            self.transfer()
        permit = self.v1.step(self.v1.ready())
        with self.assertRaisesRegex(ValueError, "restored cart"):
            self.transfer()
        self.v1.step(self.v1.ack(permit["hosted_request"], 1))
        inspection = self.v1.step({"action": "recheck"})["hosted_request"]
        end = self.v1.step(self.v1.observe(inspection, 0, action="observe_recovery"))
        self.assertEqual(end["status"], "reconciled_empty")
        with self.assertRaisesRegex(ValueError, "restored cart"):
            self.transfer()
        self.assertNotIn("format", cart.read_private(self.v1.state / cart.LIBRARY_BINDING))

    def test_a_retired_or_stale_local_receipt_cannot_authorize_transfer(self):
        self.restored()
        current = cart.read_private(self.v1.state / cart.LIBRARY_BINDING)
        cart.write_json(self.v1.state / cart.LIBRARY_BINDING, {**current, "version": current["version"] - 1})
        with self.assertRaisesRegex(ValueError, "latest original"):
            self.transfer()
        cart.write_json(self.v1.state / cart.LIBRARY_BINDING, current)
        self.v1.step({"action": "retire"})
        with self.assertRaisesRegex(ValueError, "active one-product"):
            self.transfer()

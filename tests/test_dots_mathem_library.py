"""Cold scratch recovery and compare-and-swap at the Mathem merchant boundary."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import tempfile
from threading import Barrier, Lock
import unittest
from unittest.mock import patch
import uuid

from clients import dots
from core import HouseholdError
import dots_mathem as native
import dots_mathem_library as portable
from dots_onboarding import mathem_readiness
from test_dots_mathem import Host
from test_meal_concierge_planner import recipe


class TaskLost(BaseException):
    pass


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.fresh("first")
        self.host = Host()
        self.env = self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch("dots_mathem_planning.seed_planning_state"))
        self.file = "libfile_mathem_synthetic"
        self.version, self.data = 0, portable.SEED.encode()
        self.lock = Lock()
        self.hook = None
        self.enterContext(patch.object(portable.library, "exchange", self.exchange))
        self.build = {"source_commit": "a"*40, "source_sha256": "b"*64, "installed_runtime_sha256": "c"*64,
                      "source_modified": False, "dependencies_sha256": "d"*64, "python": "3.12.12", "interface_version": 1}
        self.config = {"household": "Swedish test kitchen", "plugin_id": "plugin_mathem_fixture",
                       "selected_address_id": 7, "target_registry": str(self.home / ".meal-concierge-dots-targets"),
                       "browser_binding": {"origin": native.ORIGIN, "browser_id": "browser", "tab_id": "tab",
                                           "account_sha256": "f"*64, "cart_context_sha256": "e"*64}}
        self.host.first = deepcopy(self.config)
        native.run(self.home, "init", self.host, emit=self.host.emit)

    def fresh(self, label):
        path = self.temp / label
        path.mkdir(mode=0o700)
        return path

    def exchange(self, frame, _input, _output):
        self.assertEqual(frame["library_file_id"], self.file)
        if self.hook:
            self.hook(frame)
        with self.lock:
            if frame["kind"] == "read_current_library_file":
                Path(frame["download_path"]).write_bytes(self.data)
                return {"library_file_id": self.file, "version_id": str(self.version),
                        "sha256": hashlib.sha256(self.data).hexdigest()}
            self.assertEqual(frame["kind"], "replace_library_file")
            if self.version != frame["expected_current_version"]:
                return {"status": "version_conflict"}
            self.data = Path(frame["upload_path"]).read_bytes()
            self.version += 1
            return {"status": "succeeded", "library_file_id": self.file, "current_version_number": self.version}

    def run_at(self, home, action, value, *, host=None):
        host = host or self.host
        return portable.run(home, action, value, self.build, host, io.BytesIO(), io.StringIO(), host.emit)

    def enroll(self):
        return self.run_at(self.home, "library-bind", {"library_file_id": self.file})

    def test_discovery_distinguishes_first_use_pending_cold_and_corrupt_registration(self):
        missing = self.temp / "never-created"
        self.assertEqual(portable.discovery(missing)["workspace_status"], "not_enrolled")
        self.assertFalse(missing.exists())
        fresh = self.fresh("empty")
        self.assertEqual(portable.discovery(fresh)["call_command"], "init")
        self.assertEqual(portable.discovery(self.home)["call_command"], "call")
        bound = self.enroll()
        self.reopen(fresh, bound)
        self.assertFalse((fresh / "native-mathem/config.json").exists())
        self.assertEqual(portable.discovery(fresh)["call_command"], "library-call")
        self.assertTrue(portable.discovery(fresh)["enrolled"])
        other_build = {**self.build, "source_commit": "c" * 40}
        self.assertEqual(portable.discovery(fresh, other_build)["library_status"], "original_build_required")
        self.assertIsNone(portable.discovery(fresh, other_build)["call_command"])
        pointer = fresh / portable.POINTER
        header = native.read_record(pointer)
        del header["checkpoint"]
        pointer.write_bytes(dots.encoded(header))
        self.assertEqual(portable.discovery(fresh)["library_status"], "finish_or_recover_enrollment")
        self.assertEqual(portable.discovery(fresh)["call_command"], "library-bind")

    def test_damaged_pointer_directs_to_original_registration_in_a_clean_home(self):
        bound = self.enroll()
        pointer = self.home / portable.POINTER
        header = native.read_record(pointer)
        invalid_programs = (None, {}, "broken", {**header["program"], "source_commit": "broken"})
        damaged_pointers = [b"invalid JSON", b"null", b"{}", dots.encoded({**header, "checkpoint": None})]
        damaged_pointers.append(dots.encoded({key: value for key, value in header.items() if key != "program"}))
        damaged_pointers.extend(dots.encoded({**header, "program": program}) for program in invalid_programs)
        for damaged in damaged_pointers:
            with self.subTest(damaged=damaged):
                pointer.write_bytes(damaged)
                status = portable.discovery(self.home, self.build)
                self.assertEqual(status["library_status"], "restore_original_registration")
                self.assertFalse(status["enrolled"])
                self.assertIsNone(status["call_command"])
                guidance = mathem_readiness(status)["connection_check"]["next_action"]
                for detail in ("clean planning home", "original build", "library_file_id",
                               "registration_file", "checkpoint_file"):
                    self.assertIn(detail, guidance)
                with patch.object(portable.library, "exchange", side_effect=AssertionError), \
                        self.assertRaisesRegex(ValueError, "clean planning home"):
                    self.enroll()
                self.assertEqual(pointer.read_bytes(), damaged)
        fresh = self.fresh("recovery")
        checkpoint = fresh / "saved-checkpoint.json"
        checkpoint.write_bytes(dots.encoded(bound["library_checkpoint"]))
        with patch.dict(os.environ, HOME=str(fresh)):
            recovered = self.run_at(fresh, "library-bind", {"library_file_id": self.file,
                                  "registration_file": bound["registration_file"], "checkpoint_file": str(checkpoint),
                                  "target_registry": str(fresh / ".meal-concierge-dots-targets")})
        self.assertEqual(recovered["library_checkpoint"], bound["library_checkpoint"])
        self.assertEqual(portable.discovery(fresh, self.build)["call_command"], "library-call")

    def test_discovery_and_native_init_respect_the_library_marker_after_loss_of_local_pointer(self):
        self.enroll()
        marker = portable.marker(Path(self.config["target_registry"]), self.config)
        claim = marker.read_bytes()
        pointer = self.home / portable.POINTER
        pointer.unlink()
        status = portable.discovery(self.home, self.build)
        self.assertEqual(status["library_status"], "restore_original_registration")
        self.assertIsNone(status["call_command"])
        self.assertFalse(status["enrolled"])
        retry = Host()
        retry.first = deepcopy(self.config)
        with self.assertRaisesRegex(HouseholdError, "clean planning home") as stopped:
            native.run(self.home, "init", retry, emit=retry.emit)
        self.assertEqual(str(stopped.exception), status["next_action"])
        self.assertEqual(retry.frames, [])
        self.assertFalse(pointer.exists())
        self.assertEqual(marker.read_bytes(), claim)

    def test_workspace_discovery_checks_ownership_and_preserves_unpublished_or_missing_roots(self):
        root = self.home / "native-mathem"
        anchor = self.home / "native-mathem-enrollment.json"
        original = anchor.read_bytes()
        anchor.write_text("{}")
        self.assertIsNone(portable.discovery(self.home)["call_command"])
        self.assertEqual(anchor.read_bytes(), b"{}")
        anchor.write_bytes(original)
        root.rename(self.home / ".native-mathem-prepared")
        interrupted = portable.discovery(self.home)
        self.assertEqual(interrupted["workspace_status"], "finish_enrollment")
        self.assertFalse(interrupted["enrolled"])
        (self.home / ".native-mathem-prepared").rename(self.home / "original")
        self.assertIsNone(portable.discovery(self.home)["call_command"])
        self.assertFalse(root.exists())

    def test_anchored_workspace_with_only_its_retained_key_cannot_bypass_the_original_library(self):
        bound = self.enroll()
        identifier = str(uuid.uuid4())
        old = self.call(self.home, {"operation": "cart", "action": "get"}, identifier)
        (self.home / portable.POINTER).unlink()
        portable.marker(Path(self.config["target_registry"]), self.config).unlink()
        for filename in ("native-meny-program.json", "dots-oda-recipe-source.json"):
            (self.home / filename).write_bytes(b'{"fixture": true}')

        def retained_files():
            return {p.relative_to(self.home): hashlib.sha256(p.read_bytes()).digest()
                    for p in self.home.rglob("*") if p.is_file()}

        before = retained_files()
        journal = self.version, self.data
        host = Host()
        status = portable.discovery(self.home, self.build)
        self.assertEqual(status["library_status"], "restore_original_registration")
        self.assertIsNone(status["call_command"])
        with patch.object(portable.library, "exchange", side_effect=AssertionError):
            for action, value in (("init", self.config), ("call", {"request_id": str(uuid.uuid4()),
                                     "request": {"operation": "cart", "action": "get"}})):
                host.first = value
                with self.assertRaisesRegex(HouseholdError, "clean planning home"):
                    native.run(self.home, action, host, emit=host.emit)
            with self.assertRaisesRegex(ValueError, "clean planning home"):
                self.run_at(self.home, "library-bind", {"library_file_id": "libfile_unrelated"}, host=host)
        self.assertEqual(host.frames, [])
        self.assertEqual(retained_files(), before)
        self.assertEqual((self.version, self.data), journal)
        fresh = self.fresh("recovered-original")
        self.reopen(fresh, bound)
        receipt = self.run_at(fresh, "library-receipt", {"request_id": identifier}, host=host)
        self.assertTrue(receipt["historical"])
        self.assertEqual(receipt["result"], old["result"])
        self.assertEqual(host.frames, [])

    def test_direct_receipt_read_remains_available_with_a_retained_library_key(self):
        identifier = str(uuid.uuid4())
        self.host.first = {"request_id": identifier, "request": {"operation": "cart", "action": "get"}}
        recorded = native.run(self.home, "call", self.host, emit=self.host.emit)
        portable.retain_key(self.home, b"k"*32)
        host = Host()
        host.first = {"request_id": identifier}
        receipt = native.run(self.home, "receipt", host, emit=host.emit)
        self.assertEqual(receipt, {**recorded, "historical": True})
        self.assertEqual(host.frames, [])

    def reopen(self, home, bound):
        value = {"library_file_id": self.file, "registration_file": bound["registration_file"],
                 "target_registry": str(home / ".meal-concierge-dots-targets")}
        with patch.dict(os.environ, HOME=str(home)):
            return self.run_at(home, "library-bind", value)

    def test_cold_library_registration_rejects_new_account_before_reading_the_store(self):
        home = self.fresh("restored")
        self.reopen(home, self.enroll())
        self.assertFalse((home / "native-mathem-enrollment.json").exists())
        registry = home / ".meal-concierge-dots-targets"
        claims = {p.name: p.read_bytes() for p in registry.iterdir()}
        pointer = home / portable.POINTER
        original = pointer.read_bytes()
        other = Host()
        other.address_id = 11
        config = {**self.config, "plugin_id": "plugin_other", "target_registry": str(registry),
                  "selected_address_id": other.address_id,
                  "browser_binding": {**self.config["browser_binding"], "tab_id": "other-tab",
                                      "account_sha256": "d"*64, "cart_context_sha256": "a"*64}}
        for data in (original, b"broken"):
            pointer.write_bytes(data)
            other.first = config
            with patch.dict(os.environ, HOME=str(home)), self.assertRaisesRegex(HouseholdError, "Library"):
                native.run(home, "init", other, emit=other.emit)
            self.assertEqual(other.frames, [])
            self.assertEqual(pointer.read_bytes(), data)
            self.assertEqual({p.name: p.read_bytes() for p in registry.iterdir()}, claims)
            self.assertFalse((home / "native-mathem").exists())
            self.assertFalse((home / "native-mathem-enrollment.json").exists())
        pointer.write_bytes(original)
        with patch.dict(os.environ, HOME=str(home)):
            self.assertTrue(self.call(home, {"operation": "cart", "action": "get"})["ok"])

    def call(self, home, request, command_id=None, **kw):
        return self.run_at(home, "library-call", {"request_id": command_id or str(uuid.uuid4()), "request": request}, **kw)

    def test_cold_restore_with_lost_pointer_detects_its_retained_registration_key(self):
        bound = self.enroll()
        home = self.fresh("restored")
        recovered = self.reopen(home, bound)
        pointer = home / portable.POINTER
        pointer.unlink()
        self.assertTrue(Path(recovered["registration_file"]).is_file())
        self.assertFalse((home / "native-mathem").exists())
        self.assertFalse((home / "native-mathem-enrollment.json").exists())
        retry = Host()
        retry.first = {**self.config, "plugin_id": "plugin_other", "target_registry": str(home / ".meal-concierge-dots-targets"),
                       "browser_binding": {**self.config["browser_binding"], "account_sha256": "1"*64,
                                           "cart_context_sha256": "2"*64, "tab_id": "different-account"}}
        with patch.dict(os.environ, HOME=str(home)):
            self.assertEqual(portable.discovery(home, self.build)["library_status"], "restore_original_registration")
            with self.assertRaisesRegex(HouseholdError, "clean planning home"):
                native.run(home, "init", retry, emit=retry.emit)
            with self.assertRaisesRegex(ValueError, "clean planning home"):
                self.call(home, {"operation": "status"}, host=retry)
        self.assertEqual(retry.frames, [])
        self.assertFalse(pointer.exists())
        self.assertEqual(self.reopen(home, bound)["library_checkpoint"], bound["library_checkpoint"])

    def test_fresh_home_checks_only_the_requested_cart_marker_before_provider_reads(self):
        self.enroll()
        home = self.fresh("new")
        host = Host()
        host.first = deepcopy(self.config)
        self.assertEqual(portable.discovery(home, self.build)["workspace_status"], "not_enrolled")
        with self.assertRaisesRegex(ValueError, "For first-time Library setup, use native-mathem library-bind"):
            self.call(home, {"operation": "status"}, host=host)
        with self.assertRaisesRegex(HouseholdError, "clean planning home"):
            native.run(home, "init", host, emit=host.emit)
        self.assertEqual(host.frames, [])
        self.assertFalse((home / "native-mathem").exists())
        host.first = {**self.config, "browser_binding": {**self.config["browser_binding"], "account_sha256": "1"*64,
                                        "cart_context_sha256": "2"*64, "tab_id": "different-account"}}
        self.assertTrue(native.run(home, "init", host, emit=host.emit)["ok"])
        self.assertEqual([f.get("tool", f.get("operation")) for f in host.frames],
                         ["get_delivery_addresses", "get_cart", "mathem_connect"])

    def test_entire_bank_asset_and_receipt_survive_new_scratch(self):
        photos = self.home / "native-mathem/state/recipe-assets"
        photos.mkdir(exist_ok=True, mode=0o700)
        blob = b"fixture cover bytes"
        name = hashlib.sha256(blob).hexdigest() + ".jpg"
        (photos / name).write_bytes(blob)
        enrolled = self.enroll()
        self.assertNotIn(self.config["plugin_id"].encode(), self.data)
        version_one = self.data
        saved = self.call(self.home, {"operation": "recipes", "action": "save",
                         "recipe": recipe("Fixture rice", "rice", ingredient="ris"),
                         "idempotency_key": "mathem-library-recipe"})
        self.assertTrue(saved["ok"], saved)
        command = str(uuid.uuid4())
        q = {"operation": "cart", "action": "change", "operations": [{"productId": 12, "quantity": 2}]}
        result = self.call(self.home, q, command)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["library_pending"])
        self.assertEqual(self.host.quantity, 2)
        new = self.fresh("next")
        self.reopen(new, enrolled)
        replay = self.call(new, q, command)
        self.assertTrue(replay["historical"], replay)
        self.assertEqual(self.host.quantity, 2)
        retained = self.call(new, {"operation": "recipes", "action": "get", "recipe_id": saved["result"]["recipe"]["id"]})
        self.assertTrue(retained["ok"], retained)
        for field in ("id", "revision", "name", "ingredients", "steps"):
            self.assertEqual(retained["result"]["recipe"][field], saved["result"]["recipe"][field])
        key = portable.read_key(enrolled["registration_file"])
        state = portable.unseal(self.data, key, portable.envelope(self.file, portable.program_identity(self.build), self.version))
        self.assertIn(name, state["snapshot"]["assets"])
        self.assertGreater(len(state["snapshot"]["bank"]), 100)
        self.host.first = {"request_id": str(uuid.uuid4()), "request": q}
        with self.assertRaisesRegex(HouseholdError, "Library"):
            native.run(self.home, "call", self.host, emit=self.host.emit)
        self.version, self.data = 1, version_one
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.call(new, q)

    def test_unconfirmed_publication_never_dispatches_the_cart_write(self):
        self.enroll()
        def fail(frame):
            if frame["kind"] == "replace_library_file":
                raise ValueError("Library write lost")
        self.hook = fail
        with self.assertRaisesRegex(ValueError, "not confirmed"):
            self.call(self.home, {"operation": "cart", "action": "change", "operations": [{"productId": 12, "quantity": 1}]})
        self.assertFalse(any(f["effect"] == "write" for f in self.host.frames))
        self.assertEqual(self.host.quantity, 0)

    def test_initial_seal_and_capacity_failure_preserve_normal_enrollment(self):
        for failure in (patch.object(portable, "MAX_WIRE", 100),
                        patch.object(portable, "WRITE_HEADROOM", portable.MAX_BUNDLE),
                        patch.object(portable, "seal", side_effect=ImportError)):
            with failure, self.assertRaises((ValueError, ImportError)):
                self.enroll()
            self.assertFalse((self.home / portable.POINTER).exists())
            self.assertEqual(self.version, 0)
            self.assertEqual(portable.discovery(self.home)["call_command"], "call")
            registry = Path(self.config["target_registry"])
            self.assertFalse(portable.marker(registry, self.config).exists())
        self.host.first = {"request_id": str(uuid.uuid4()), "request": {"operation": "cart", "action": "get"}}
        self.assertTrue(native.run(self.home, "call", self.host, emit=self.host.emit)["ok"])

    def test_initial_lost_publication_ack_into_accepted_library_fences_workspace(self):
        exchange = self.exchange
        def lost(frame, *streams):
            reply = exchange(frame, *streams)
            if frame["kind"] == "replace_library_file":
                raise OSError("response lost after commit")
            return reply
        with patch.object(portable.library, "exchange", lost), self.assertRaises(OSError):
            self.enroll()
        self.assertEqual(self.version, 1)
        self.assertEqual(portable.discovery(self.home)["call_command"], "library-bind")
        self.host.first = {"request_id": str(uuid.uuid4()), "request": {"operation": "cart", "action": "get"}}
        with self.assertRaisesRegex(HouseholdError, "Library"):
            native.run(self.home, "call", self.host, emit=self.host.emit)
        self.assertEqual(self.enroll()["library_checkpoint"]["version"], 1)

    def test_first_bind_retries_across_staged_key_pointer_and_retained_key_publication(self):
        pointer, staged = self.home / portable.POINTER, self.home / portable.STAGED_KEY
        frames = list(self.host.frames)

        def lose_after(write):
            def interrupt(*args, **kwargs):
                write(*args, **kwargs)
                raise TaskLost
            return interrupt

        with patch.object(portable, "publish_key", side_effect=TaskLost), self.assertRaises(TaskLost):
            self.enroll()
        self.assertFalse(staged.exists() or pointer.exists())
        with patch.object(portable, "write_json", side_effect=TaskLost), self.assertRaises(TaskLost):
            self.enroll()
        original = portable.read_key(staged)
        self.assertFalse(pointer.exists() or native.has_retained_library_key(self.home))
        self.assertEqual(portable.discovery(self.home)["call_command"], "call")

        with patch.object(portable, "write_json", side_effect=lose_after(portable.write_json)), self.assertRaises(TaskLost):
            self.enroll()
        binding = native.read_record(pointer)
        self.assertEqual(binding["key_sha256"], portable.library.digest(original))
        self.assertFalse(native.has_retained_library_key(self.home))
        self.assertEqual(portable.discovery(self.home)["call_command"], "library-bind")
        with patch.object(portable.library, "exchange", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "original Mathem file"):
                self.run_at(self.home, "library-bind", {"library_file_id": "libfile_other"})
            with self.assertRaisesRegex(ValueError, "finish native-mathem library-bind"):
                self.call(self.home, {"operation": "status"})
            staged.write_text("1" * 64)
            with self.assertRaisesRegex(ValueError, "original Mathem registration"):
                self.enroll()
            self.assertIsNone(portable.discovery(self.home)["call_command"])
            staged.write_text(original.hex())

        with patch.object(portable, "retain_key", side_effect=lose_after(portable.retain_key)), self.assertRaises(TaskLost):
            self.enroll()
        self.assertEqual(portable.read_key(portable.key_path(self.home, binding)), original)
        self.assertEqual(portable.discovery(self.home)["call_command"], "library-bind")
        witness = portable.marker(Path(self.config["target_registry"]), self.config)
        self.assertFalse(witness.exists())
        self.assertEqual((self.version, self.data), (0, portable.SEED.encode()))
        result = self.enroll()
        self.assertEqual(result["registration_sha256"], binding["key_sha256"])
        self.assertEqual(result["library_checkpoint"]["version"], 1)
        self.assertEqual(self.enroll()["library_checkpoint"], result["library_checkpoint"])
        self.assertFalse(staged.exists())
        self.assertEqual(portable.discovery(self.home, self.build)["call_command"], "library-call")
        self.host.first = deepcopy(self.config)
        with self.assertRaisesRegex(HouseholdError, "open tools.native_mathem"):
            native.run(self.home, "init", self.host, emit=self.host.emit)
        self.assertEqual(self.host.frames, frames)

    def test_process_death_on_each_key_link_leaves_only_the_returned_key_after_retry(self):
        untouched = self.home / "owner-private-key.tmp"
        untouched.write_bytes(b"synthetic unrelated file")
        before = set(self.home.iterdir())
        staged = self.home / portable.STAGED_KEY
        temp = self.home / portable.KEY_TEMP
        link = os.link
        for final, after_link in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(final=final, after_link=after_link):
                pid = os.fork()
                if pid == 0:
                    def interrupt(src, dst, **options):
                        destination = Path(dst)
                        if destination.parent == self.home and (
                                destination.name.startswith("mathem-shopping-") if final else destination == staged):
                            if after_link:
                                link(src, dst, **options)
                            os._exit(72)
                        return link(src, dst, **options)

                    def check_read(frame):
                        if frame["kind"] != "read_current_library_file":
                            os._exit(73)

                    try:
                        self.hook = check_read
                        with patch.object(portable.os, "link", interrupt), patch.object(self.host, "emit", side_effect=AssertionError):
                            self.enroll()
                    finally:
                        os._exit(74)
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 72)
                self.assertEqual(temp.stat().st_mode & 0o777, 0o600)
                if not final and not after_link:
                    # The same temporary name may also survive an interrupted first write.
                    temp.write_bytes(b"partial")
                if after_link:
                    durable = portable.key_path(self.home, native.read_record(self.home / portable.POINTER)) if final else staged
                    self.assertTrue(temp.samefile(durable))
        frames = list(self.host.frames)
        bound = self.enroll()
        self.assertEqual(bound["library_checkpoint"]["version"], 1)
        self.assertEqual(self.enroll()["library_checkpoint"], bound["library_checkpoint"])
        final = Path(bound["registration_file"])
        self.assertEqual(portable.library.digest(portable.read_key(final)), bound["registration_sha256"])
        self.assertEqual(set(self.home.iterdir()) - before, {final, self.home / portable.POINTER, self.home / ".mathem-library.lock"})
        self.assertEqual(untouched.read_bytes(), b"synthetic unrelated file")
        self.assertEqual(self.host.frames, frames)

    def test_lost_process_preserves_guard_and_original_action_across_tasks(self):
        bound = self.enroll()
        command = str(uuid.uuid4())
        class LostTask(BaseException):
            pass
        def lose_after_dispatch(frame, reply):
            if frame["tool"] == "manipulate_cart":
                raise LostTask
        self.host.reply_filter = lose_after_dispatch
        request = {"operation": "cart", "action": "change", "operations": [{"productId": 12, "quantity": 1}]}
        with self.assertRaises(LostTask):
            self.call(self.home, request, command)
        self.host.reply_filter = None
        new = self.fresh("recovered")
        reopened = self.reopen(new, bound)
        self.assertEqual(reopened["pending"]["request_id"], command)
        self.assertEqual(self.call(new, request, command)["status"], "incomplete")
        self.assertEqual(self.call(new, request)["status"], "original_write_pending")
        self.assertTrue(self.call(new, {"operation": "cart", "action": "get"})["ok"])
        with patch("dots_mathem_library.wall_time", return_value=10**11), patch.object(
                native, "wall_now", return_value=datetime.now(timezone.utc) + timedelta(hours=1)):
            result = self.call(new, {"operation": "cart", "action": "reconcile_change"})
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["library_pending"])
        self.assertEqual(self.host.quantity, 1)

    def test_concurrent_different_scratch_tasks_only_one_write(self):
        bound = self.enroll()
        homes = [self.fresh("parallel1"), self.fresh("parallel2")]
        for home in homes:
            self.reopen(home, bound)
        both = Barrier(2)
        first = self.version
        def synchronize(frame):
            if frame["kind"] == "replace_library_file" and frame["expected_current_version"] == first:
                both.wait(timeout=10)
        self.hook = synchronize
        request = {"operation": "cart", "action": "change", "operations": [{"productId": 12, "quantity": 1}]}
        hosts = [Host(), Host()]
        with ThreadPoolExecutor(2) as tasks:
            calls = [tasks.submit(self.call, home, request, host=host) for home, host in zip(homes, hosts)]
            results = [job.exception() or job.result() for job in calls]
        self.assertEqual(sum(isinstance(r, ValueError) for r in results), 1, results)
        self.assertEqual(sum(h.quantity for h in hosts), 1)

    def test_managed_menu_write_recovery_releases_cart_but_retains_fresh_product_plan_obligation(self):
        from service import Application

        bound = self.enroll()
        def shop(request, home=None):
            result = self.call(home or self.home, request)
            self.assertTrue(result["ok"], result)
            return result["result"]
        shop({"operation": "setup", "action": "apply", "keep_current": True})
        dish = recipe("Fixture eggs", "eggs", ingredient="egg")
        dish["ingredients"] = [{"raw": "6 stk egg", "item": "egg", "quantity": 6, "unit": "stk", "scalable": True}]
        saved = shop({"operation": "recipes", "action": "save", "recipe": dish, "idempotency_key": "mathem-eggs"})["recipe"]
        menu = shop({"operation": "menu", "action": "save", "menu": {"week": "2026-W50",
                    "dishes": [{"recipe_ref": {"id": saved["id"], "revision": saved["revision"]}, "portions": 2}],
                    "schedule": [{"day": "2026-12-07", "meal": dish["name"], "portions": 2}]}})["menu"]
        ref = {k: menu[k] for k in ("menu_id", "revision", "digest")}
        prepare = {"operation": "products", "action": "prepare", "menu_ref": ref}
        first = shop(prepare)["product_plan"]
        choice = [{"requirement_id": first["requirements"][0]["requirement_id"], "candidate_refs": [12]}]
        plan = shop({**prepare, "candidate_approvals": choice})["product_plan"]
        self.assertEqual(plan["status"], "prepared", plan["unresolved_requirements"])
        apply = {"operation": "products", "action": "apply", "menu_ref": ref, "cart_change_requested": True,
                 "candidate_approvals": Application._plan_approvals(plan),
                 **{k: plan[k] for k in ("ingredient_decisions", "budget_ore", "price_mode", "product_plan_digest")}}
        def lost(frame, reply):
            if frame.get("tool") == "manipulate_cart":
                raise TaskLost()
        self.host.reply_filter = lost
        with self.assertRaises(TaskLost):
            self.call(self.home, apply)
        self.host.reply_filter = None
        fresh = self.fresh("managed-menu")
        reopened = self.reopen(fresh, bound)
        operation_id = reopened["pending"]["cart_operation_id"]
        self.assertEqual(self.call(fresh, prepare)["status"], "original_write_pending")
        floor = self.temp / "managed-checkpoint.json"
        floor.write_bytes(dots.encoded(reopened["library_checkpoint"]))
        binding = {"library_file_id": self.file, "registration_file": bound["registration_file"], "checkpoint_file": str(floor)}
        with patch.dict(os.environ, HOME=str(fresh)), patch.dict(self.build, source_commit="9"*40), patch(
                "dots_mathem_library.wall_time", return_value=10**11), patch.object(
                native, "wall_now", return_value=datetime.now(timezone.utc) + timedelta(hours=1)):
            finished = self.run_at(fresh, "library-recover", {**binding, "request_id": str(uuid.uuid4()),
                                   "request": {"operation": "cart", "action": "reconcile_change", "operation_id": operation_id}})
            self.assertTrue(finished["result"]["reconciled"], finished)
            self.assertIsNone(finished["library_pending"])
            self.assertEqual(self.run_at(fresh, "library-upgrade", binding)["status"], "library_upgraded")
            key = portable.read_key(bound["registration_file"])
            archive = portable.unseal(self.data, key, portable.envelope(self.file, portable.program_identity(self.build), self.version))
            self.assertTrue(archive["snapshot"]["state"]["managed_product_apply_fence"])
            self.assertIn("product_plan", shop(prepare, fresh))
        self.assertEqual(sum(f["effect"] == "write" for f in self.host.frames), 1)

    def test_delivery_permit_saved_before_lost_cas_reply_adopts_verified_empty_cart_without_retry(self):
        bound = self.enroll()
        original = str(uuid.uuid4())
        select = {"operation": "delivery", "action": "select", "slot_ref": self.host.slot_ref}
        exchange = self.exchange
        def accept_and_lose(frame, stdin, stdout):
            ack = exchange(frame, stdin, stdout)
            if frame["kind"] == "replace_library_file":
                raise OSError("Library accepted conditional update but the host lost its reply")
            return ack
        with patch.object(portable.library, "exchange", accept_and_lose), self.assertRaises(ValueError):
            self.call(self.home, select, original)
        self.assertFalse(self.host.slot_selected)
        self.assertFalse(any(frame.get("tool") == "select_delivery_slot" for frame in self.host.frames))
        replacement = self.fresh("delivery-recovery")
        register = self.reopen(replacement, bound)
        self.assertEqual(register["pending"]["operation"], "select_delivery_slot")
        self.assertEqual(self.call(replacement, select)["status"], "original_write_pending")
        reconcile = {"operation":"delivery", "action":"reconcile", "operation_id":original}
        after = datetime.now(timezone.utc) + timedelta(hours=1)
        with patch.object(portable, "wall_time", return_value=after.timestamp()), patch.object(native, "wall_now", return_value=after):
            review = self.call(replacement, reconcile)
            self.assertIsNone(review["result"]["current_selection"])
            self.assertIsNotNone(review["library_pending"])
            ending = self.call(replacement, {**reconcile, "action":"accept_current",
                                             "current_digest":review["result"]["current_digest"]})
        self.assertTrue(ending["result"]["accepted_current"])
        self.assertFalse(ending["result"]["target_observed"])
        self.assertFalse(ending["result"]["retry_allowed"])
        self.assertEqual(ending["result"]["dispatch_outcome"], "unknown")
        self.assertIsNone(ending["library_pending"])
        self.assertFalse(any(frame.get("tool") == "select_delivery_slot" for frame in self.host.frames))

    def commerce_household(self):
        from core import StateStore
        from dots_mathem_checkout import DotsMathemBrowser, SITE
        from test_dots_mathem_checkout import CheckoutTests
        from test_meal_concierge_mathem import MathemGuardedCheckoutTests

        fixture = MathemGuardedCheckoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        page = CheckoutTests()
        page.setUp()
        page.observation["address"] = page.receipt["address"] = fixture.cart["deliveryAddress"]
        page.receipt.update(order_number="123456", url=SITE + "account/orders/123456/")
        fixture.shop.provider = "mathem"
        app_call = fixture.shop.call
        def shop_read(tool, arguments, **kw):
            if tool == "get_delivery_addresses":
                return {"result": [{"id": 123, "address": fixture.cart["deliveryAddress"], "isSelected": True}]}
            return app_call(tool, arguments, **kw)
        fixture.shop.call = shop_read
        def application(state, config, provider):
            provider.store = StateStore(state, native.settings_for(config))
            fixture.shop.finish_browser_frame = provider.finish_browser_frame
            fixture.shop.enrollment_verified_at = None
            return native.MathemApplication(provider.store, fixture.shop,
                               DotsMathemBrowser(fixture.shop, provider.browser_exchange, tab_id="tab"))
        self.enterContext(patch.object(native, "application", application))
        class BrowserHost(Host):
            disposition = "lost"
            def line(self, deadline):
                frame = self.frames[-1]
                if frame["kind"] != "mathem_browser_request":
                    return super().line(deadline)
                if frame["operation"] == "mathem_cancel_review":
                    from test_dots_mathem_cancellation import cancellation_observation
                    value = cancellation_observation(page.receipt, fixture.order()["deliverySlotDisplay"])
                elif frame["effect"] == "write":
                    if self.disposition == "lost":
                        raise TaskLost()
                    if frame["operation"] == "mathem_cancel_submit" and self.disposition == "cancelled":
                        fixture.shop.tracking = "cancelled"
                        from test_dots_mathem_cancellation import cancellation_dialog
                        value = {"clicked": True, "before_open": deepcopy(frame["arguments"]["approved_observation"]),
                                 "dialog": cancellation_dialog()}
                    elif self.disposition in {"bank_challenge", "unknown_redirect"}:
                        value = page.exchange(frame["operation"], frame["arguments"], write=True)
                        if self.disposition == "unknown_redirect":
                            value["url"] = None
                    else:
                        original = page.receipt if frame["operation"] == "mathem_cancel_submit" else page.observation
                        observation_key = "before_open" if frame["operation"] == "mathem_cancel_submit" else "before_click"
                        value = {"clicked": False, observation_key: frame["arguments"]["approved_observation"],
                                 "url": original["url"], "host_result": "blocked_before_dispatch",
                                 "owner_handoff_started": self.disposition != "definite_stop"}
                else:
                    value = page.exchange(frame["operation"], frame["arguments"])
                return {"reply_to": frame["call_id"], "browser_binding": frame["browser_binding"],
                        "operation": frame["operation"], "arguments_sha256": frame["arguments_sha256"],
                        "observed_at": datetime.now(timezone.utc).isoformat(), "isError": False, "result": value}
        host = BrowserHost()
        bound = self.enroll()
        self.call(self.home, {"operation": "setup", "action": "apply", "keep_current": True}, host=host)
        return fixture, host, bound

    def prepare_checkout(self):
        fixture, host, bound = self.commerce_household()
        prepared = self.call(self.home, {"operation": "checkout", "action": "prepare"}, host=host)
        self.assertTrue(prepared["ok"], prepared)
        confirm = {"operation": "checkout", "action": "confirm", "confirmation_id": prepared["result"]["confirmation_id"]}
        return fixture, host, bound, confirm

    def test_definite_pre_dispatch_stop_retires_permission_while_an_ambiguous_reply_retains_it(self):
        _, host, _, confirm = self.prepare_checkout()
        host.disposition = "definite_stop"
        result = self.call(self.home, confirm, host=host)
        self.assertFalse(result["ok"], result)
        self.assertIsNone(result["library_pending"], result)
        fresh = self.call(self.home, {"operation": "checkout", "action": "prepare"}, host=host)
        self.assertTrue(fresh["ok"], fresh)
        retry = {**confirm, "confirmation_id": fresh["result"]["confirmation_id"]}
        self.assertNotEqual(retry, confirm)
        host.disposition = "unknown"
        ambiguous = self.call(self.home, retry, host=host)
        self.assertFalse(ambiguous["ok"], ambiguous)
        self.assertEqual(ambiguous["library_pending"]["confirmation_id"], retry["confirmation_id"])
        self.assertEqual(self.call(self.home, retry, host=host)["status"], "original_write_pending")

    def test_private_bank_handoff_reopens_historical_receipt_then_reads_original_purchase(self):
        fixture, host, bound, confirm = self.prepare_checkout()
        host.disposition = "bank_challenge"
        command = str(uuid.uuid4())
        submitted = self.call(self.home, confirm, command, host=host)
        self.assertTrue(submitted["result"]["authentication_required"], submitted)
        self.assertIn("Return control", submitted["result"]["next"])
        new = self.fresh("bank-return")
        self.reopen(new, bound)
        historical = self.run_at(new, "library-receipt", {"request_id": command}, host=host)
        self.assertTrue(historical["historical"])
        self.assertEqual(historical["result"], submitted["result"])
        fixture.shop.orders.append(fixture.order())
        fixture.shop.tracking = "paid_and_modifiable"
        fixture.shop.cart = {"items": [], "subtotal": 0, "delivery": None}
        reconcile = {**confirm, "action": "reconcile"}
        self.assertEqual(self.call(new, {**reconcile, "confirmation_id": "different"}, host=host)["status"],
                         "original_write_pending")
        self.assertEqual(self.call(new, {**reconcile, "order_id": "123456"}, host=host)["status"],
                         "original_write_pending")
        self.assertEqual(self.call(new, confirm, host=host)["status"], "original_write_pending")
        result = self.call(new, reconcile, host=host)
        self.assertTrue(result["result"]["confirmed"], result)
        self.assertIsNone(result["library_pending"])
        self.assertEqual(sum(frame.get("operation") == "mathem_checkout_submit" for frame in host.frames), 1)

    def test_acknowledged_click_with_unknown_redirect_waits_for_original_permit(self):
        _, host, _, confirm = self.prepare_checkout()
        host.disposition = "unknown_redirect"
        submitted = self.call(self.home, confirm, host=host)
        self.assertEqual(submitted["result"]["authentication_status"], "unavailable", submitted)
        waiting = self.call(self.home, {**confirm, "action": "reconcile"}, host=host)
        self.assertEqual(waiting["status"], "original_write_pending")
        self.assertFalse(waiting["dispatch"])
        self.assertEqual(sum(frame.get("operation") == "mathem_checkout_submit" for frame in host.frames), 1)

    def test_checkout_survives_lost_scratch_after_payment_click(self):
        fixture, host, bound, confirm = self.prepare_checkout()
        command = str(uuid.uuid4())
        with self.assertRaises(TaskLost):
            self.call(self.home, confirm, command, host=host)
        new = self.fresh("checkout-recovery")
        reopened = self.reopen(new, bound)
        self.assertEqual(reopened["pending"]["operation"], "mathem_checkout_submit")
        waiting = self.call(new, {**confirm, "action": "reconcile"}, host=host)
        self.assertEqual(waiting["status"], "original_write_pending")
        self.assertIn("checkout.reconcile", waiting["next"])
        self.assertFalse(waiting["dispatch"])
        last = self.temp / "pending-checkpoint.json"
        last.write_bytes(dots.encoded(reopened["library_checkpoint"]))
        with patch.dict(self.build, source_commit="7"*40), self.assertRaisesRegex(ValueError, "original build"):
            self.run_at(new, "library-upgrade", {"library_file_id": self.file,
                        "registration_file": bound["registration_file"], "checkpoint_file": str(last)})
        self.assertEqual(self.call(new, confirm, host=host)["status"], "original_write_pending")
        fixture.shop.orders.append(fixture.order())
        fixture.shop.tracking = "paid_and_modifiable"
        fixture.shop.cart = {"items": [], "subtotal": 0, "delivery": None}
        with patch("dots_mathem_library.wall_time", return_value=10**11), patch.object(
                native, "wall_now", return_value=datetime.now(timezone.utc) + timedelta(hours=1)):
            result = self.call(new, {**confirm, "action": "reconcile"}, host=host)
        self.assertTrue(result["ok"] and result["result"]["confirmed"], result)
        self.assertIsNone(result["library_pending"])
        self.assertEqual(sum(f["effect"] == "write" for f in host.frames), 1)

    def test_idle_upgrade_reopens_same_registry_and_preserves_receipts_on_new_build(self):
        old = self.enroll()
        identifier = str(uuid.uuid4())
        previous = self.call(self.home, {"operation": "cart", "action": "get"}, identifier)
        checkpoint = self.temp / "checkpoint.json"
        checkpoint.write_bytes(dots.encoded(previous["library_checkpoint"]))
        args = {"library_file_id": self.file, "registration_file": old["registration_file"],
                "checkpoint_file": str(checkpoint)}
        fresh = self.fresh("new-program")
        with patch.dict(self.build, source_commit="8"*40):
            upgrade = self.run_at(fresh, "library-upgrade", args)
            self.assertEqual(upgrade["previous_program_commit"], "a"*40)
            self.assertEqual(upgrade["program_commit"], "8"*40)
            receipt = self.run_at(fresh, "library-receipt", {"request_id": identifier})
            self.assertTrue(receipt["historical"])
            self.assertEqual(receipt["result"], previous["result"])
            version = self.version
            self.assertEqual(self.run_at(fresh, "library-upgrade", args)["library_checkpoint"],
                             upgrade["library_checkpoint"])
            self.assertEqual(self.version, version)
        with self.assertRaisesRegex(ValueError, "original Mathem Library"):
            self.call(self.home, {"operation": "cart", "action": "get"})
        with self.assertRaisesRegex(ValueError, "retired Mathem build"):
            self.run_at(self.home, "library-upgrade", args)

    def test_first_mathem_library_program_shape_can_upgrade_in_its_original_home(self):
        enrolled = self.enroll()
        binding = native.read_record(self.home / portable.POINTER)
        self.assertEqual(binding["program"], {"source_commit": "a"*40, "source_sha256": "b"*64,
                                             "dependencies_sha256": "d"*64, "python": "3.12.12", "interface_version": 1})
        checkpoint = self.temp / "checkpoint.json"
        checkpoint.write_bytes(dots.encoded(enrolled["library_checkpoint"]))
        with patch.dict(self.build, source_commit="8"*40):
            self.assertEqual(portable.discovery(self.home, self.build)["library_status"], "original_build_required")
            upgraded = self.run_at(self.home, "library-upgrade", {"library_file_id": self.file,
                                   "registration_file": enrolled["registration_file"], "checkpoint_file": str(checkpoint)})
            self.assertEqual(upgraded["previous_program_commit"], "a"*40)
            self.assertEqual(portable.discovery(self.home, self.build)["call_command"], "library-call")

    def test_current_build_can_recover_original_paid_checkout_without_old_install(self):
        fixture, host, bound, confirm = self.prepare_checkout()
        with self.assertRaises(TaskLost):
            self.call(self.home, confirm, host=host)
        fresh = self.fresh("new-recovery")
        floor = self.temp / "floor.json"
        floor.write_bytes(dots.encoded(bound["library_checkpoint"]))
        bind = {"library_file_id": self.file, "registration_file": bound["registration_file"], "checkpoint_file": str(floor)}
        def recover(request):
            return self.run_at(fresh, "library-recover", {**bind, "request_id": str(uuid.uuid4()), "request": request}, host=host)
        with patch.dict(self.build, source_commit="3"*40, interface_version=2), self.assertRaisesRegex(ValueError, "incompatible"):
            recover({"operation": "status"})
        fixture.shop.orders.append(fixture.order())
        fixture.shop.tracking = "paid_and_modifiable"
        fixture.shop.cart = {"items": [], "subtotal": 0, "delivery": None}
        with patch.dict(self.build, source_commit="3"*40), patch("dots_mathem_library.wall_time", return_value=10**11), patch.object(
                native, "wall_now", return_value=datetime.now(timezone.utc) + timedelta(hours=1)):
            for forbidden in (confirm, {"operation": "profile", "action": "update", "changes": {}},
                              {"operation": "checkout", "action": "reconcile", "confirmation_id": "different"}):
                with self.assertRaisesRegex(ValueError, "original"):
                    recover(forbidden)
            self.assertTrue(recover({"operation": "status"})["ok"])
            original = recover({**confirm, "action": "reconcile"})
            self.assertTrue(original["ok"] and original["result"]["confirmed"], original)
            self.assertIsNone(original["library_pending"])
            self.assertEqual(portable._json(self.data)["program"]["source_commit"], "a"*40)
            with self.assertRaisesRegex(ValueError, "original"):
                recover(confirm)
            self.assertEqual(self.run_at(fresh, "library-upgrade", bind)["status"], "library_upgraded")
        self.assertEqual(sum(f["effect"] == "write" for f in host.frames), 1)

    def prepare_cancellation(self):
        fixture, host, bound = self.commerce_household()
        order = fixture.order()
        fixture.shop.orders.append(order)
        fixture.shop.tracking = "paid_and_modifiable"
        target = {"operation": "orders", "order_id": order["orderNumber"]}
        prepared = self.call(self.home, {**target, "action": "cancel_prepare"}, host=host)
        self.assertTrue(prepared["ok"] and prepared["result"]["available"], prepared)
        confirm = {**target, "action": "cancel_confirm", "confirmation_id": prepared["result"]["confirmation_id"]}
        self.assertFalse(any(frame["effect"] == "write" for frame in host.frames))
        return fixture, host, bound, confirm

    def test_lost_cancellation_is_fenced_until_exact_order_proof_and_survives_upgrade(self):
        fixture, host, bound, confirm = self.prepare_cancellation()
        command = str(uuid.uuid4())
        with self.assertRaises(TaskLost):
            self.call(self.home, confirm, command, host=host)
        cold = self.fresh("cancel-recovery")
        restored = self.reopen(cold, bound)
        pending = restored["pending"]
        self.assertEqual((pending["operation"], pending["request_id"], pending["confirmation_id"], pending["order_id"]),
                         ("mathem_cancel_submit", command, confirm["confirmation_id"], confirm["order_id"]))
        self.assertEqual(self.run_at(cold, "library-receipt", {"request_id": command})["status"], "incomplete")
        reconcile = {**confirm, "action": "cancel_reconcile"}
        blocked = (confirm, {**reconcile, "confirmation_id": "different"}, {**reconcile, "order_id": "123457"},
                   {**reconcile, "response_view": "agent", "force": True},
                   {**reconcile, "response_view": "other"}, {**reconcile, "response_view": []},
                   {"operation": "checkout", "action": "reconcile", "confirmation_id": confirm["confirmation_id"]})
        for request in (reconcile, {**reconcile, "response_view": "agent"}, *blocked):
            stopped = self.call(cold, request, host=host)
            self.assertEqual(stopped["status"], "original_write_pending", stopped)
            self.assertFalse(stopped["dispatch"])

        with patch.object(portable, "wall_time", return_value=10**11), \
                patch.object(native, "wall_now", return_value=datetime.now(timezone.utc) + timedelta(hours=1)):
            for request in blocked:
                self.assertEqual(self.call(cold, request, host=host)["status"], "original_write_pending")
            for view in ("full", "agent"):
                ongoing = self.call(cold, {**reconcile, "response_view": view}, host=host)
                self.assertTrue(ongoing["ok"], ongoing)
                self.assertFalse(ongoing["result"]["cancelled"])
                self.assertEqual(ongoing["library_pending"]["request_id"], command)

        floor = self.temp / "cancel-checkpoint.json"
        floor.write_bytes(dots.encoded(restored["library_checkpoint"]))
        registration = {"library_file_id": self.file, "registration_file": bound["registration_file"],
                        "checkpoint_file": str(floor)}
        replacement = self.fresh("compatible-cancel-build")
        def recover(request, identifier):
            return self.run_at(replacement, "library-recover", {**registration, "request_id": identifier,
                               "request": request}, host=host)

        with patch.dict(self.build, source_commit="5" * 40), patch.object(portable, "wall_time", return_value=10**11), \
                patch.object(native, "wall_now", return_value=datetime.now(timezone.utc) + timedelta(hours=1)):
            for request in blocked:
                with self.assertRaisesRegex(ValueError, "original"):
                    recover(request, str(uuid.uuid4()))
            self.assertEqual(recover({"operation": "orders", "action": "get", "order_id": confirm["order_id"]},
                                     str(uuid.uuid4()))["result"]["tracking"]["status"], "paid_and_modifiable")
            active = recover({**reconcile, "response_view": "full"}, str(uuid.uuid4()))
            self.assertTrue(active["ok"], active)
            self.assertFalse(active["result"]["cancelled"])
            self.assertFalse(active["result"]["retry_allowed"])
            self.assertIn("directly with Mathem", active["result"]["next"])
            self.assertEqual(active["result"]["confirmation_id"], confirm["confirmation_id"])
            self.assertEqual(active["library_pending"]["request_id"], command)
            with self.assertRaisesRegex(ValueError, "original build"):
                self.run_at(replacement, "library-upgrade", registration)
            fixture.shop.tracking = "cancelled"
            receipt_id = str(uuid.uuid4())
            settled = recover({**reconcile, "response_view": "agent"}, receipt_id)
            terminal = settled["result"]
            self.assertTrue(terminal["cancelled"], terminal)
            self.assertEqual(terminal["order_id"], confirm["order_id"])
            self.assertEqual(terminal["payment_resolution"], {"authorization_release": "unknown", "refund": "unknown"})
            self.assertIsNone(settled["library_pending"])
            self.assertEqual(portable._json(self.data)["program"]["source_commit"], "a" * 40)
            self.assertEqual(self.run_at(replacement, "library-upgrade", registration)["status"], "library_upgraded")
            replay = self.run_at(replacement, "library-receipt", {"request_id": receipt_id}, host=host)
            self.assertTrue(replay["historical"])
            self.assertEqual(replay["result"], terminal)
        self.assertEqual([f.get("operation") for f in host.frames if f["effect"] == "write"], ["mathem_cancel_submit"])

    def test_native_host_stop_then_freshly_reviewed_cancellation_has_a_durable_receipt(self):
        _, host, bound, confirm = self.prepare_cancellation()
        host.disposition = "definite_stop"
        rejected = self.call(self.home, confirm, host=host)
        self.assertFalse(rejected["ok"], rejected)
        self.assertIsNone(rejected["library_pending"], rejected)
        duplicate = self.call(self.home, confirm, host=host)
        self.assertEqual(duplicate["result"]["status"], "not_dispatched")
        self.assertFalse(duplicate["result"]["cancelled"])

        cold = self.fresh("cancel-fresh-review")
        self.reopen(cold, bound)
        prepared = self.call(cold, {"operation": "orders", "action": "cancel_prepare",
                                    "order_id": confirm["order_id"]}, host=host)
        self.assertTrue(prepared["result"]["available"], prepared)
        confirmation = prepared["result"]["confirmation_id"]
        self.assertNotEqual(confirmation, confirm["confirmation_id"])
        host.disposition = "cancelled"
        identifier = str(uuid.uuid4())
        terminal = self.call(cold, {**confirm, "confirmation_id": confirmation}, identifier, host=host)
        self.assertTrue(terminal["result"]["cancelled"], terminal)
        self.assertIsNone(terminal["library_pending"])
        self.assertEqual(terminal["result"]["payment_resolution"]["refund"], "unknown")
        self.assertEqual(self.run_at(cold, "library-receipt", {"request_id": identifier})["result"], terminal["result"])
        self.assertEqual([f.get("operation") for f in host.frames if f["effect"] == "write"],
                         ["mathem_cancel_submit", "mathem_cancel_submit"])

    def test_expired_before_emitting_cancellation_releases_only_original_attempt(self):
        _, host, bound, confirm = self.prepare_cancellation()
        with patch.object(portable, "wall_time", return_value=10**11):
            stopped = self.call(self.home, confirm, host=host)
        self.assertFalse(stopped["ok"], stopped)
        self.assertIsNone(stopped["library_pending"], stopped)
        cold = self.fresh("cancel-never-sent")
        self.reopen(cold, bound)
        history = self.call(cold, {**confirm, "action": "cancel_reconcile"}, host=host)
        self.assertTrue(history["ok"], history)
        self.assertEqual(history["result"]["status"], "not_dispatched")
        self.assertEqual(history["result"]["order_id"], confirm["order_id"])
        self.assertFalse(history["result"]["retry_allowed"])
        self.assertFalse(any(f["effect"] == "write" for f in host.frames))

    def test_nonvirgin_unauthenticated_or_wrong_build_fails_closed(self):
        native_call = {"request_id": str(uuid.uuid4()), "request": {"operation": "cart", "action": "get"}}
        self.host.first = native_call
        native.run(self.home, "call", self.host, emit=self.host.emit)
        with self.assertRaisesRegex(ValueError, "before any"):
            self.enroll()
        self.assertEqual(self.version, 0)

    def test_private_key_ciphertext_and_checkpoint_are_verified_on_reopen(self):
        original = self.enroll()
        key = self.temp / "different.key"
        key.write_text("d"*64)
        key.chmod(0o600)
        other = self.fresh("unused")
        with self.assertRaisesRegex(ValueError, "authenticate"):
            self.reopen(other, {**original, "registration_file": str(key)})
        envelope = portable._json(self.data)
        envelope.update(file="libfile_not_the_original")
        self.data = dots.encoded(envelope)
        with self.assertRaisesRegex(ValueError, "original Mathem Library"):
            self.reopen(other, original)

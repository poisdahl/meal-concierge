"""The read-only MENY registration moves across installed releases on its one private file."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import unittest
from unittest.mock import patch
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_dots_meny_library as fixtures
import test_installed_dots as installations

from clients import dots_meny_library as journal, dots_meny_upgrade as upgrade
import build_identity
import install
import installed_dots
import service


class NativeProgramTransferTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.NativeLibraryTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        old = self.case.build
        self.new = {**old, "source_commit": "6" * 40, "source_sha256": "7" * 64, "installed_runtime_sha256": "8" * 64}
        self.pin_path = self.case.work / installed_dots.PIN
        self.pin = {"format": 2, "root": str(self.case.root), "build": old, "phase": "ready", "release": "release-" + "1" * 32}
        self.selected = {**self.pin, "build": self.new, "release": "release-" + "2" * 32}
        install.write_json(self.pin_path, self.pin)
        self.value = {**self.case.identity, "from_commit": old["source_commit"], "to_commit": self.new["source_commit"]}

    def transfer(self, **fields):
        with patch.object(service, "BUILD_IDENTITY", self.new):
            return upgrade.select_current(self.case.root, self.pin_path, install.bounded_json(self.pin_path),
                                          self.selected, {**self.value, **fields})

    def receipt(self, identifier):
        return journal.cold_receipt(self.case.work, self.value["library_file_id"], self.value["registration"], identifier)

    def test_transfer_preserves_original_registration_state_and_per_command_build(self):
        reviewed = str(uuid.uuid4())
        self.assertTrue(self.case.call({"operation": "setup", "action": "apply", "keep_current": True}, reviewed)["ok"])
        state = self.case.root / "state/state.json"
        original = state.read_bytes()
        response = self.transfer()
        self.assertEqual((response["source_commit"], response["dispatch"]), (self.new["source_commit"], False))
        self.assertEqual(json.loads(self.case.winner)["format"], journal.TRANSFERRED_FORMAT)
        self.assertEqual(json.loads((self.case.root / journal.MARKER).read_bytes())["format"], journal.FORMAT)
        with patch.object(journal, "TRANSFERRED_FORMAT", "not-supported-by-the-v1-reader"):
            with self.assertRaisesRegex(ValueError, "latest enrolled MENY journal"):
                self.receipt(reviewed)
        setup = self.receipt(self.case.setup_id)
        self.assertEqual((setup["issuing_build"], setup["witnessing_build"], setup["build_provenance"]),
                         (None, self.pin["build"]["source_commit"], "pre_registration"))
        self.assertEqual(self.receipt(reviewed)["issuing_build"], self.pin["build"]["source_commit"])
        self.assertEqual(install.bounded_json(self.pin_path), self.selected)
        self.assertEqual(state.read_bytes(), original)
        self.assertEqual(self.transfer(), response)
        identifier = str(uuid.uuid4())
        with self.assertRaisesRegex(ValueError, "original MENY registration"):
            self.case.call({"operation": "setup", "action": "show"}, identifier)
        with patch.object(service, "BUILD_IDENTITY", self.new):
            self.assertTrue(self.case.call({"operation": "setup", "action": "show"}, identifier)["ok"])
        self.assertEqual(self.receipt(identifier)["issuing_build"], self.new["source_commit"])

    def test_lost_replies_and_each_interrupted_local_replace_resume_the_original_transfer(self):
        original_write = install.write_json
        marker_path = self.case.root / journal.MARKER
        marker_before = marker_path.read_bytes()
        original_replace = journal.library.replace_current
        def lose_ack(*args):
            original_replace(*args)
            raise ValueError("lost final acknowledgement")
        with patch.object(journal.library, "replace_current", side_effect=lose_ack):
            with self.assertRaisesRegex(ValueError, "lost final acknowledgement"):
                self.transfer()
        version = self.case.version
        self.assertEqual((marker_path.read_bytes(), install.bounded_json(self.pin_path)), (marker_before, self.pin))
        # The previous program still sees its local binding, but its CAS authority is already gone.
        with self.assertRaisesRegex(ValueError, "another native MENY household"):
            self.case.call({"operation": "setup", "action": "show"})
        self.assertEqual(self.case.version, version)
        for stop_at in (marker_path, self.pin_path):
            def fail_write(path, value):
                if path == stop_at:
                    raise OSError("synthetic interruption")
                return original_write(path, value)
            with patch.object(install, "write_json", side_effect=fail_write):
                with self.assertRaisesRegex(OSError, "synthetic interruption"):
                    self.transfer()
            self.assertEqual(install.bounded_json(self.pin_path), self.pin)
            self.assertEqual(self.case.version, version)
        self.assertEqual(json.loads(marker_path.read_bytes())["build"]["source_commit"], self.new["source_commit"])
        self.assertEqual(self.transfer()["version"], version)
        self.assertIsNone(self.receipt(self.case.setup_id)["issuing_build"])

    def test_prior_writes_or_nonexact_setup_cannot_reselect_the_program(self):
        self.assertTrue(self.case.call({"operation": "native_cart_policy", "action": "set", "enabled": True,
                                        "browser_binding": self.case.ctx})["ok"])
        self.assertTrue(self.case.call({"operation": "native_cart_policy", "action": "set", "enabled": False,
                                        "browser_binding": self.case.ctx})["ok"])
        version = self.case.version
        with self.assertRaisesRegex(ValueError, "store or configuration changes"):
            self.transfer()
        self.assertEqual((self.case.version, install.bounded_json(self.pin_path)), (version, self.pin))

    def test_legacy_cold_source_is_verified_from_the_original_seal_during_transfer(self):
        # Older enrollments attested the same exact checkpoint without listing pre-registration UUIDs.
        original = json.loads(self.case.winner)
        del original["pre_registration_requests"]
        del original["record_sha256"]
        from clients import dots
        self.case.winner = dots.encoded({**original, "record_sha256": dots.digest(dots.encoded(original))})
        read_id = str(uuid.uuid4())
        self.case.call({"operation": "setup", "action": "show"}, read_id)
        self.case.call({"operation": "setup", "action": "show"})
        self.assertEqual(self.receipt(read_id)["build_provenance"], "issuer_unverified")
        self.transfer()
        setup, read = self.receipt(self.case.setup_id), self.receipt(read_id)
        self.assertEqual((setup["issuing_build"], setup["build_provenance"]), (None, "pre_registration"))
        self.assertEqual((read["issuing_build"], read["build_provenance"]),
                         (self.pin["build"]["source_commit"], "registered_command"))

    def test_rejects_unreviewed_setup_payload_and_rolled_back_household(self):
        state = self.case.root / "state/state.json"
        old = state.read_bytes()
        self.assertTrue(self.case.call({"operation": "setup", "action": "apply", "keep_current": True,
                                        "changes": {}})["ok"])
        version = self.case.version
        with self.assertRaisesRegex(ValueError, "store or configuration changes"):
            self.transfer()
        state.write_bytes(old)
        with self.assertRaisesRegex(ValueError, "exact current"):
            self.transfer()
        self.assertEqual(self.case.version, version)

    def test_rejects_wrong_source_target_and_reselection_of_a_retired_commit(self):
        version = self.case.version
        for key in ("from_commit", "to_commit"):
            with self.assertRaises(ValueError):
                self.transfer(**{key: "9" * 40})
        self.assertEqual(self.case.version, version)
        self.transfer()
        version = self.case.version
        backwards = {**self.value, "from_commit": self.value["to_commit"], "to_commit": self.value["from_commit"]}
        with self.assertRaisesRegex(ValueError, "newly selected"):
            upgrade.select_current(self.case.root, self.pin_path, self.selected, self.pin, backwards)
        self.assertEqual((self.case.version, install.bounded_json(self.pin_path)), (version, self.selected))

    def test_a_pre_enrollment_checkout_cannot_create_a_local_registration_lock(self):
        (self.case.root / journal.MARKER).unlink()
        lock = self.case.root / ".native-library.lock"
        lock.unlink()
        with self.assertRaises(FileNotFoundError):
            self.transfer()
        self.assertFalse(lock.exists())
        self.assertEqual((self.case.version, install.bounded_json(self.pin_path)), (1, self.pin))

    def test_an_active_owner_of_the_native_state_prevents_publication(self):
        from runtime_ownership import file_lock
        core_lock = self.case.root / "state" / next(iter(upgrade.native.OWNER_FILES))
        with file_lock(core_lock):
            with self.assertRaisesRegex(RuntimeError, "target already owned"):
                self.transfer()
        self.assertEqual((self.case.version, install.bounded_json(self.pin_path)), (1, self.pin))


class InstalledNativeProgramTransferTest(unittest.TestCase):
    def test_original_foreground_pin_and_same_library_work_across_an_installed_update(self):
        case = installations.InstalledDotsTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        storage = fixtures.NativeLibraryTest()
        self.addCleanup(storage.doCleanups)
        storage.setUp()
        # Only the simulated Cloud Library is external to these installed CLI processes.
        storage.winner, storage.version = journal.SEED, 0
        def stage(commit):
            release, build = case.stage()
            build.update(source_commit=commit, source_modified=False)
            install.write_json(release / build_identity.MANIFEST, build)
            case.select(release, build)
            return release
        def command(action, value, *, cold=False):
            current = case.code / "current"
            args = [current / "venv/bin/python", "-I", "-B", current / "foreground.py", "--home", case.home]
            if cold:
                args.extend(["meny-library-receipt", storage.identity["library_file_id"],
                             storage.identity["registration"], value])
            else:
                args.extend(["native-meny", action, "--root", case.native])
            with subprocess.Popen(args, cwd=case.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env={**os.environ, "HOME": str(case.root)}) as child:
                try:
                    while True:
                        self.assertTrue(select.select([child.stdout], [], [], 30)[0], "installed protocol timed out")
                        raw = child.stdout.readline()
                        self.assertTrue(raw, "installed protocol exited without a response")
                        frame = json.loads(raw)
                        if "ok" in frame:
                            self.assertEqual(child.wait(timeout=10), 0, frame)
                            self.assertEqual(child.stderr.read(), b"")
                            return frame
                        reply = value if frame["kind"] == "core_ready" else storage.exchange(frame, None, None)
                        child.stdin.write(json.dumps(reply).encode() + b"\n")
                        child.stdin.flush()
                finally:
                    if child.poll() is None:
                        child.kill()
        old_commit, new_commit = "a" * 40, "b" * 40
        first = stage(old_commit)
        self.assertEqual(case.native_call("init", case.config)[0], 0)
        setup_id = str(uuid.uuid4())
        cmd = {"request_id": setup_id, "request": {"operation": "setup", "action": "show"}}
        self.assertEqual(case.native_call("call", cmd)[0], 0)
        command("library-bind", {**storage.identity, "setup_request_id": setup_id})
        self.assertEqual(install.bounded_json(case.home / installed_dots.PIN)["release"], first.name)
        second = stage(new_commit)
        self.assertTrue((second / "clients/dots_meny_upgrade.py").is_file())
        outcome = command("library-use-current", {**storage.identity, "from_commit": old_commit, "to_commit": new_commit})
        self.assertEqual((outcome["result"]["source_commit"], outcome["result"]["dispatch"]), (new_commit, False))
        self.assertEqual(install.bounded_json(case.home / installed_dots.PIN)["release"], second.name)
        new_id = str(uuid.uuid4())
        command("library-call", {**storage.identity, "command": {**cmd, "request_id": new_id}})
        setup = command(None, setup_id, cold=True)
        self.assertEqual((setup["issuing_build"], setup["witnessing_build"]), (None, old_commit))
        self.assertEqual(command(None, new_id, cold=True)["issuing_build"], new_commit)


if __name__ == "__main__":
    unittest.main()

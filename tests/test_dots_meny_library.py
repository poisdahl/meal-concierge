"""A private versioned file and the real native MENY client under simulated store I/O."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
from clients import dots, dots_meny_library as witness, dots_session as native
import hosted_oda_library as library
import service


class NativeLibraryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name).resolve()
        self.root = self.work / "native"
        self.store = self.work / "authority"
        self.store.mkdir(mode=0o700)
        self.winner = witness.SEED
        self.version = 0
        self.identity = {"library_file_id": "libfile_test_meny", "registration": "b" * 64}
        self.build = {"source_commit": "2" * 40, "source_sha256": "3" * 64, "installed_runtime_sha256": "4" * 64,
                      "source_modified": False, "dependencies_sha256": "5" * 64, "python": "3.12.12", "interface_version": 1}
        self.enterContext(patch.object(service, "BUILD_IDENTITY", self.build))
        self.enterContext(patch.object(Path, "home", return_value=self.work))
        self.enterContext(patch.object(library, "exchange", side_effect=self.exchange))
        self.ctx = {"origin": "https://meny.no", "browser_id": "synthetic", "tab_id": "original",
                    "account_sha256": "a" * 64, "cart_context_sha256": "c" * 64}
        self.reader = type("Reader", (), {})()
        native.init(self.root, {"household": "Test", "browser_binding": self.ctx,
                                "target_registry": str(self.store / ".meal-concierge-dots-targets")}, self.reader)
        self.setup_id = str(uuid4())
        native.command(self.root, {"request_id": self.setup_id, "request": {"operation": "setup", "action": "show"}}, self.reader)
        self.new = {**self.identity, "setup_request_id": self.setup_id}
        self.enroll()
        self.fail_publication = None

    def enroll(self):
        return witness.execute(self.root, "library-bind", self.new, self.reader, native)

    def exchange(self, frame, stdin, stdout):
        self.assertEqual(frame["library_file_id"], self.identity["library_file_id"])
        if frame["kind"] == "read_current_library_file":
            Path(frame["download_path"]).write_bytes(self.winner)
            return {"library_file_id": frame["library_file_id"], "version_id": str(self.version),
                    "sha256": hashlib.sha256(self.winner).hexdigest()}
        if frame["expected_current_version"] != self.version:
            return {"status": "version_conflict"}
        candidate = Path(frame["upload_path"]).read_bytes()
        if getattr(self, "fail_publication", None) == json.loads(candidate)["phase"]:
            return {"status": "failed"}
        self.winner = candidate
        self.version += 1
        return {"status": "succeeded", "library_file_id": frame["library_file_id"], "current_version_number": self.version}

    def call(self, request, identifier=None):
        value = {**self.identity, "command": {"request_id": identifier or str(uuid4()), "request": request}}
        reader = type("Reader", (), {})()
        return witness.execute(self.root, "library-call", value, reader, native)

    def test_original_completed_command_is_readable_despite_total_scratch_loss(self):
        identifier = str(uuid4())
        self.assertTrue(self.call({"operation": "setup", "action": "apply", "keep_current": True}, identifier)["ok"])
        self.assertEqual(self.version, 3)
        with self.assertRaisesRegex(ValueError, "latest private MENY"):
            self.call({"operation": "setup", "action": "show"}, identifier)
        shutil.rmtree(self.root)
        shutil.rmtree(self.store)
        fresh = self.work / "fresh"
        fresh.mkdir(mode=0o700)
        result = witness.cold_receipt(fresh, self.identity["library_file_id"], self.identity["registration"], identifier)
        self.assertEqual((result["command_status"], result["action"]), ("completed", "apply"))
        self.assertEqual(result["issuing_build"], self.build["source_commit"])
        self.assertFalse(result["dispatch"])
        self.assertEqual(self.version, 3)
        with self.assertRaisesRegex(ValueError, "original private file"):
            witness.cold_receipt(fresh, self.identity["library_file_id"], "e" * 64, identifier)

    def test_rolled_back_state_or_missing_previous_intent_cannot_start(self):
        state = self.root / "state/state.json"
        old = state.read_bytes()
        self.call({"operation": "setup", "action": "apply", "keep_current": True})
        latest = state.read_bytes()
        state.write_bytes(old)
        with self.assertRaisesRegex(ValueError, "latest private MENY"):
            self.call({"operation": "setup", "action": "show"})
        state.write_bytes(latest)
        (self.root / "calls" / self.setup_id / "intent.json").unlink()
        with self.assertRaisesRegex(ValueError, "no original intent"):
            self.call({"operation": "setup", "action": "show"})
        self.assertEqual(self.version, 3)

    def test_permit_before_emit_and_silent_on_conflicting_publication(self):
        journal = witness.Journal(self.root, witness.read_record(self.root, self.identity["library_file_id"],
                                                               self.identity["registration"]))
        identifier = str(uuid4())
        journal.start({"request_id": identifier, "request": {"operation": "cart", "action": "clear"}})
        other_worker = witness.Journal(self.root, dict(journal.record))
        frame = native.native_frame(identifier, "manipulate_cart", {}, self.ctx, native.time.monotonic() + 30, write=True)
        calls = []
        reader = type("Reader", (), {})()
        reader.journal = journal
        reader.line = lambda deadline: {"reply_to": frame["call_id"], "browser_binding": self.ctx,
                                         "observed_at": datetime.now(timezone.utc).isoformat(), "result": {"dispatched": True}}
        def actual_emit(value):
            self.assertEqual(json.loads(self.winner)["permit"]["call_id"], value["call_id"])
            calls.append(value)
        with patch.object(native, "emit", side_effect=actual_emit):
            native.native_reply(reader, frame, native.time.monotonic() + 30)
            reader.journal = other_worker
            with self.assertRaisesRegex(ValueError, "not confirmed"):
                native.native_reply(reader, frame, native.time.monotonic() + 30)
        self.assertEqual(calls, [frame])
        self.assertEqual(json.loads(self.winner)["phase"], "permit")
        with self.assertRaisesRegex(ValueError, "latest private MENY"):
            self.call({"operation": "setup", "action": "show"})

    def test_finish_needs_original_seal_and_exact_state_without_reexecuting(self):
        identifier = str(uuid4())
        self.fail_publication = "ready"
        with self.assertRaisesRegex(ValueError, "not confirmed"):
            self.call({"operation": "setup", "action": "apply", "keep_current": True}, identifier)
        self.fail_publication = None
        state = self.root / "state/state.json"
        latest = state.read_bytes()
        state.write_bytes(latest + b' ')
        with self.assertRaisesRegex(ValueError, "seal"):
            witness.execute(self.root, "library-finish", self.identity, self.reader, native)
        state.write_bytes(latest)
        result = witness.execute(self.root, "library-finish", self.identity, self.reader, native)
        self.assertEqual(result["result"]["phase"], "ready")
        self.assertFalse(result["result"]["dispatch"])

    def test_registered_root_rejects_ordinary_writes_and_malformed_new_input_does_not_claim(self):
        with self.assertRaisesRegex(ValueError, "requires its private Library journal"):
            native.command(self.root, {"request_id": str(uuid4()), "request": {"operation": "setup", "action": "show"}},
                           self.reader)
        with self.assertRaisesRegex(ValueError, "dedicated native MENY"):
            self.call({"operation": "unsupported"})
        self.assertEqual(self.version, 1)

    def test_missing_store_result_and_unrelated_private_state_are_bounded(self):
        data = witness.open_snapshot(json.loads(self.winner)["checkpoint"])
        self.assertNotIn("profile", data["transactions"])
        self.assertNotIn("order_snapshots", data["transactions"])
        self.assertNotIn("result.json", data["calls"][self.setup_id])
        bad = self.root / "calls" / self.setup_id / "intent.json"
        intent = json.loads(bad.read_bytes())
        intent["config_sha256"] = "d" * 64
        bad.write_bytes(dots.encoded(intent))
        with self.assertRaisesRegex(ValueError, "dedicated native"):
            self.call({"operation": "cart", "action": "get"})
        self.assertEqual(self.version, 1)

    def test_unstarted_claim_can_close_only_while_original_state_matches(self):
        journal = witness.Journal(self.root, witness.read_record(self.root, self.identity["library_file_id"],
                                                               self.identity["registration"]))
        identifier = str(uuid4())
        journal.start({"request_id": identifier, "request": {"operation": "cart", "action": "clear"}})
        receipt = witness.cold_receipt(self.work, self.identity["library_file_id"], self.identity["registration"], identifier)
        self.assertEqual(receipt["command_status"], "witnessed_incomplete")
        result = witness.execute(self.root, "library-finish", self.identity, self.reader, native)
        self.assertEqual(result["result"]["phase"], "ready")
        self.assertFalse(result["result"]["dispatch"])

    def test_wrong_order_for_cancellation_cannot_start_a_private_trial_command(self):
        with self.assertRaisesRegex(ValueError, "independently verified new MENY order"):
            self.call({"operation": "orders", "action": "cancel_prepare", "order_id": "1003"})
        self.assertEqual(self.version, 1)

    def test_stopped_read_before_atomic_ending_leaves_the_order_available_for_cleanup(self):
        publish = native.publish_native_record
        def stop_before_link(path, value, maximum=native.MAX_LINE):
            if path.name == "result.json":
                raise RuntimeError("worker stopped")
            return publish(path, value, maximum)
        identifier = str(uuid4())
        with patch.object(native, "publish_native_record", side_effect=stop_before_link):
            with self.assertRaisesRegex(RuntimeError, "worker stopped"):
                self.call({"operation": "setup", "action": "show"}, identifier)
        self.assertFalse((self.root / "calls" / identifier / "result.json").exists())
        with self.assertRaisesRegex(ValueError, "no verified ending"):
            witness.execute(self.root, "library-finish", self.identity, self.reader, native)
        result = witness.execute(self.root, "library-finish", {**self.identity, "original_executor_stopped": True},
                                 self.reader, native)
        self.assertEqual(result["result"]["phase"], "ready")
        receipt = witness.cold_receipt(self.work, self.identity["library_file_id"], self.identity["registration"], identifier)
        self.assertEqual(receipt["command_status"], "incomplete")

    def test_standalone_handoff_cannot_open_an_unwitnessed_purchase(self):
        with self.assertRaisesRegex(ValueError, "witnessed merchant or wallet stage"):
            self.call({"operation": "checkout", "action": "prepare"})
        self.assertEqual(self.version, 1)


if __name__ == "__main__":
    unittest.main()

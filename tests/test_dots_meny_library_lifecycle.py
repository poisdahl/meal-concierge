"""Run the native checkout, amendment and cancellation through the Library JSONL protocol."""
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import unittest
from unittest.mock import patch
import uuid
from datetime import datetime, timedelta

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_dots_session as native_fixtures

ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from clients import dots, dots_meny_library


class NativeLibraryLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.case = native_fixtures.DotsSessionTests()
        self.addCleanup(self.case.doCleanups)
        original_session = self.case.run_session

        def read_only_setup(action, value, *args, **kwargs):
            if action == "init":
                value["allow_cart_writes"] = False
            return original_session(action, value, *args, **kwargs)

        with patch.object(self.case, "run_session", side_effect=read_only_setup):
            self.case.setUp()
        self.identity = {"library_file_id": "libfile_native_lifecycle", "registration": "e" * 64}
        self.latest = dots_meny_library.SEED
        self.version = 0
        self.lose_final_reply_for = None
        setup_id = str(uuid.uuid4())
        self.assertEqual(self.case.call({"operation": "setup", "action": "show"}, setup_id)[0], 0)
        code, result = self.protocol("library-bind", {**self.identity, "setup_request_id": setup_id})
        self.assertEqual(code, 0, result)

    def storage_reply(self, frame):
        self.assertEqual(frame["library_file_id"], self.identity["library_file_id"])
        self.assertIs(frame["dispatch"], False)
        if frame["kind"] == "read_current_library_file":
            Path(frame["download_path"]).write_bytes(self.latest)
            return {"library_file_id": frame["library_file_id"], "version_id": str(self.version),
                    "sha256": hashlib.sha256(self.latest).hexdigest()}
        self.assertEqual(frame["kind"], "replace_library_file")
        if frame["expected_current_version"] != self.version:
            return {"status": "failed", "reason": "version_conflict"}
        candidate = Path(frame["upload_path"]).read_bytes()
        self.assertEqual(len(candidate), frame["bytes"])
        self.latest = candidate
        self.version += 1
        record = json.loads(candidate)
        if (self.lose_final_reply_for is not None and record["phase"] == "ready"
                and record["request_id"] == self.lose_final_reply_for):
            self.lose_final_reply_for = None
            return None  # The Library committed the write before the connection ended.
        return {"status": "succeeded", "library_file_id": frame["library_file_id"],
                "current_version_number": self.version}

    def protocol(self, action, value, host=None):
        # A source checkout lacks an installed build manifest. Supply only that
        # identity; the subprocess uses the actual CLI, stdin and stdout.
        build = {"source_commit": "a" * 40, "source_sha256": "b" * 64, "source_modified": False,
                 "dependencies_sha256": "c" * 64, "installed_runtime_sha256": "d" * 64,
                 "python": "3.12", "interface_version": 1}
        launch = (
            "import runpy, sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "import service\n"
            f"service.BUILD_IDENTITY = {build!r}\n"
            f"runpy.run_path({str(ROOT / 'clients/dots_session.py')!r}, run_name='__main__')\n"
        )
        args = [sys.executable, "-I", "-B", "-c", launch, action, "--root", str(self.case.root)]
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env={**os.environ, "HOME": str(self.case.home)}) as child:
            try:
                def read_frame():
                    self.assertTrue(select.select([child.stdout], [], [], 45)[0], "native protocol timed out")
                    data = child.stdout.readline()
                    self.assertTrue(data, "native protocol exited without a response")
                    return json.loads(data)

                self.assertEqual(read_frame()["kind"], "core_ready")
                reply = value
                while True:
                    if reply is None and not child.stdin.closed:
                        child.stdin.close()
                    elif not child.stdin.closed:
                        child.stdin.write(json.dumps(reply).encode() + b"\n")
                        child.stdin.flush()
                    frame = read_frame()
                    if frame["kind"] == "core_result":
                        child.wait(timeout=10)
                        self.assertEqual(child.stderr.read(), b"")
                        return child.returncode, frame
                    if child.stdin.closed:
                        self.assertEqual(frame["kind"], "read_current_library_file")
                        continue
                    if frame["kind"] != "native_host_request":
                        reply = self.storage_reply(frame)
                        continue
                    if frame["effect"] not in {"read", "checkout_review", "cancellation_review"}:
                        journal = json.loads(self.latest)
                        self.assertEqual(journal["phase"], "permit")
                        self.assertEqual(journal["request_id"], frame["command_id"])
                        self.assertEqual(journal["permit"]["call_id"], frame["call_id"])
                        self.assertEqual(journal["permit"]["frame_sha256"], dots.digest(dots.encoded(frame)))
                    self.case.frames.append(frame)
                    self.assertIsNotNone(host, "unexpected native store request")
                    reply = host(frame)
            finally:
                if child.poll() is None:
                    child.kill()

    def call(self, request, command_id=None, host=None):
        command = {"request_id": command_id or str(uuid.uuid4()), "request": request}
        return self.protocol("library-call", {**self.identity, "command": command}, host)

    def test_witnesses_checkout_edit_and_cancellation_and_rejects_an_older_household(self):
        state_file = self.case.root / "state" / "state.json"
        older_state = state_file.read_bytes()
        def call(request, command_id=None, host=None):
            if request.get("action") == "cancel_prepare" and not self.case.state()["pending_checkout"]:
                state = state_file.read_bytes()
                version = self.version
                code, reply = self.call({"operation": "checkout", "action": "prepare_native"})
                self.assertEqual(code, 1, reply)
                self.assertIn("already issued", reply["error"])
                self.assertEqual((version, state), (self.version, state_file.read_bytes()))
            return self.call(request, command_id, host)
        with patch.object(self.case, "call", side_effect=call):
            self.case.test_native_meny_checkout_edit_and_cancel_share_one_order()
        self.assertEqual(json.loads(self.latest)["phase"], "ready")
        self.assertNotEqual(state_file.read_bytes(), older_state)
        latest_version = self.version
        native_calls = len(self.case.frames)
        state_file.write_bytes(older_state)
        code, result = self.call({"operation": "checkout", "action": "prepare_native"})
        self.assertNotEqual(code, 0, result)
        self.assertEqual((self.version, len(self.case.frames)), (latest_version, native_calls))

    def test_lost_final_publication_reply_preserves_exact_cart_receipt_without_another_click(self):
        code, result = self.call({"operation": "native_cart_policy", "action": "set", "enabled": True,
                                  "browser_binding": self.case.binding})
        self.assertEqual(code, 0, result)
        request_id = str(uuid.uuid4())
        self.lose_final_reply_for = request_id
        ensure = {**self.case.ensure(1), "cart_only": True}
        code, result = self.call(ensure, request_id, self.case.host)
        self.assertNotEqual(code, 0, result)
        self.assertEqual((self.case.quantity, self.case.writes), (1, 1))
        version, store_frames = self.version, len(self.case.frames)
        code, inspected = self.protocol("library-inspect", self.identity)
        self.assertEqual(code, 0, inspected)
        self.assertEqual((inspected["result"]["phase"], inspected["result"]["request_id"]), ("ready", request_id))
        code, receipt = self.case.run_session("receipt", {"request_id": request_id})
        self.assertEqual((code, receipt["status"], receipt["operation"]), (0, "completed", "cart"))
        self.call(ensure, request_id, self.case.host)
        self.assertEqual((self.version, len(self.case.frames), self.case.writes), (version, store_frames, 1))

    def submit_fixture_checkout(self):
        live, host = self.case.native_checkout_host()
        code, review = self.call({"operation": "checkout", "action": "prepare_native"}, host=host)
        self.assertEqual(code, 0, review)
        checkout = {"operation": "checkout", "checkout_id": review["result"]["checkout_id"]}
        code, sent = self.call({**checkout, "action": "submit_native", "review_digest": review["result"]["review_digest"],
                                "approved_reservation_ore": review["result"]["quote"]["reservation_ore"]}, host=host)
        self.assertEqual(code, 0, sent)
        return checkout, live, host

    def test_linked_order_remains_identifiable_after_receipt_mismatch_and_later_read(self):
        checkout, live, host = self.submit_fixture_checkout()
        live.update(phase="merchant_confirmed", receipt_order="987654321")
        identifier = str(uuid.uuid4())
        code, failed = self.call({**checkout, "action": "reconcile_native"}, identifier, host)
        self.assertEqual(code, 1, failed)
        self.assertIsNone(json.loads(self.latest).get("verified_order"))
        self.assertEqual(self.call({"operation": "setup", "action": "show"})[0], 0)
        with patch.object(dots_meny_library.library, "exchange",
                          side_effect=lambda frame, *_: self.storage_reply({**frame, "dispatch": False})):
            receipt = dots_meny_library.cold_receipt(
                self.case.home, self.identity["library_file_id"], self.identity["registration"], identifier)
        self.assertEqual(receipt["command_status"], "failed")
        self.assertEqual(receipt["evidence"]["linked_order_id"], live["order_id"])
        self.assertIs(receipt["evidence"]["independent_receipt_verified"], False)

    def test_stopped_recovery_claim_can_continue_its_original_read(self):
        checkout, live, host = self.submit_fixture_checkout()
        live.update(phase="merchant_confirmed")
        original = str(uuid.uuid4())
        request = {**checkout, "action": "reconcile_native"}
        def stop_at_receipt(frame):
            if frame["operation"] == "read_meny_checkout_receipt":
                raise InterruptedError("lost original reader")
            return host(frame)
        with self.assertRaisesRegex(InterruptedError, "lost original reader"):
            self.call(request, original, stop_at_receipt)
        self.assertEqual(json.loads(self.latest)["phase"], "linked_order")
        recovery = str(uuid.uuid4())
        reply = self.storage_reply
        def stop_after_claim(frame):
            result = reply(frame)
            if frame["kind"] == "replace_library_file" and json.loads(self.latest)["request_id"] == recovery:
                raise InterruptedError("lost recovery reader")
            return result
        def recover(original_id, new_id, body):
            return self.protocol("library-reconcile", {**self.identity, "original_request_id": original_id,
                "original_executor_stopped": True, "command": {"request_id": new_id, "request": body}}, host)
        with patch.object(self, "storage_reply", side_effect=stop_after_claim):
            with self.assertRaisesRegex(InterruptedError, "lost recovery reader"):
                recover(original, recovery, request)
        version = self.version
        self.assertEqual(recover(recovery, str(uuid.uuid4()), {**request, "checkout_id": str(uuid.uuid4())})[0], 1)
        self.assertEqual(self.version, version)
        frames_before = len(self.case.frames)
        code, result = recover(recovery, str(uuid.uuid4()), request)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["result"]["order_id"], live["order_id"])
        self.assertEqual(json.loads(self.latest)["phase"], "ready")
        self.assertTrue(all(f["effect"] == "read" for f in self.case.frames[frames_before:]))

    def test_stopped_cancellation_preview_does_not_strand_a_verified_order(self):
        checkout, live, host = self.submit_fixture_checkout()
        live.update(phase="merchant_confirmed")
        code, settled = self.call({**checkout, "action": "reconcile_native"}, host=host)
        self.assertEqual(code, 0, settled)
        order_id = settled["result"]["order_id"]
        def stop_on_first_read(frame):
            self.assertEqual(frame["effect"], "read")
            raise InterruptedError("lost preview reader")
        with self.assertRaisesRegex(InterruptedError, "lost preview reader"):
            self.call({"operation": "orders", "action": "cancel_prepare", "order_id": order_id}, host=stop_on_first_read)
        self.assertIsNone(json.loads(self.latest)["permit"])
        code, closed = self.protocol("library-finish", {**self.identity, "original_executor_stopped": True})
        self.assertEqual(code, 0, closed)
        self.assertEqual(closed["result"]["phase"], "ready")
        self.assertEqual(json.loads(self.latest)["verified_order"]["order_id"], order_id)

    def test_expired_delivery_permit_cannot_be_reconciled_from_an_older_pre_dispatch_review(self):
        self.case.quantity = 1
        slot_ref, live, host = self.case.protected_delivery_host()
        code, reply = self.call({"operation": "delivery", "action": "prepare", "slot_ref": slot_ref}, host=host)
        self.assertEqual(code, 0, reply)
        identifiers = {key: reply["result"][key] for key in ("review_id", "review_digest")}
        original = str(uuid.uuid4())
        state_file = self.case.root / "state/state.json"
        previous = state_file.read_bytes()
        def stop_at_dispatch(frame):
            response = host(frame)
            if frame["effect"] == "delivery_selection":
                raise InterruptedError("simulated worker loss")
            return response
        with self.assertRaisesRegex(InterruptedError, "worker loss"):
            self.call({"operation": "delivery", "action": "select", "reservation_approved": True, **identifiers},
                      original, stop_at_dispatch)
        self.assertEqual(live["writes"], 1)
        record = json.loads(self.latest)
        self.assertEqual(record["permit"]["command_id"], original)
        current_state = state_file.read_bytes()
        state_file.write_bytes(previous)
        request = {"operation": "delivery", "action": "reconcile", **identifiers}
        stopped = {"original_request_id": original, "original_executor_stopped": True}
        with patch.object(dots_meny_library, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(record["permit"]["expires_at"]) + timedelta(seconds=1)
            with self.assertRaisesRegex(ValueError, "delivery permit"):
                dots_meny_library.authorize_recovery(self.case.root, record, stopped, request,
                    dots_meny_library.open_snapshot(dots_meny_library.snapshot(self.case.root)))
            state_file.write_bytes(current_state)
            dots_meny_library.authorize_recovery(self.case.root, record, stopped, request,
                dots_meny_library.open_snapshot(dots_meny_library.snapshot(self.case.root)))
        self.assertEqual(live["writes"], 1)


if __name__ == "__main__":
    unittest.main()

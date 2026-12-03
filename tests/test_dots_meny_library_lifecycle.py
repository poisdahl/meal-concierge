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


if __name__ == "__main__":
    unittest.main()

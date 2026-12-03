"""Run the installed Oda foreground CLI against a private, versioned Library fixture."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install
import test_installed_dots
from test_hosted_oda_cart import PRODUCT, snapshot


class ForegroundLibraryTests(unittest.TestCase):
    FILE = "libfile_synthetic_foreground"
    PLUGIN = "plugin_synthetic_foreground"

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        # A clean synthetic source commit keeps the build test independent of
        # uncommitted work in the developer's checkout. Stage the actual modules.
        with patch.object(install, "run"), patch.object(install, "executable", return_value="uv"):
            cls.source = install.stage_release(Path(temporary.name) / "source")
        for args in (["init"], ["add", "."],
                     ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                      "-c", "commit.gpgsign=false", "commit", "-m", "Synthetic Library test"]):
            subprocess.run(["git", "-C", str(cls.source), *args], check=True, capture_output=True)

    def install_household(self):
        fixture = test_installed_dots.InstalledDotsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with patch.object(install, "SOURCE", self.source):
            release, build = fixture.stage()
        self.assertIs(build["source_modified"], False)
        fixture.select(release, build)
        self.home, self.release, self.build = fixture.home, release, build
        self.state = self.home / "state"
        self.state.mkdir(mode=0o700)
        manifest = install.bounded_json(self.home / "runtime.json")
        manifest["hosted_oda_plugin"] = self.PLUGIN
        manifest["paths"]["socket"] = str(self.home / "service.sock")
        install.write_json(self.home / "runtime.json", manifest)
        install.write_json(self.home / "config.json", {"provider": "oda", "household": "Synthetic Oda",
                                                       "hosted_oda_plugin": self.PLUGIN})
        install.write_json(self.state / "state.json", {"fixture": True})
        install.write_json(self.state / "recipes.sqlite3", {"untouched_fixture": True})

    def setUp(self):
        self.install_household()
        self.operation = str(uuid.uuid4())
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.library_file = folder / "original.txt"
        self.version = 0

    @contextmanager
    def process(self, *args, short_deadline=False):
        python = self.release / "venv/bin/python"
        if short_deadline:
            # Exercise the real deadline and locks without waiting three minutes.
            entry = ["-c", "import sys; sys.path.insert(0,sys.argv.pop(1)); "
                     "import foreground,hosted_oda_library; hosted_oda_library.HANDSHAKE_SECONDS=0.15; "
                     "raise SystemExit(foreground.main())", self.release]
        else:
            entry = [self.release / "foreground.py"]
        with subprocess.Popen([python, "-I", "-B", *entry, "--home", self.home, *args],
                              cwd=self.home, env={**os.environ, "HOME": str(self.home)},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              bufsize=0) as process:
            try:
                yield process
            finally:
                if process.poll() is None:
                    process.kill()

    def message(self, process):
        self.assertTrue(select.select([process.stdout], [], [], 20)[0], "foreground did not produce a reply")
        line = process.stdout.readline()
        if not line:
            self.fail(f"foreground exited without a JSON reply: {process.stderr.read()!r}")
        return json.loads(line)

    def command(self, *args, body=None, code=0):
        with self.process(*args) as process:
            data = json.dumps(body).encode() if body is not None else b""
            stdout, stderr = process.communicate(input=data, timeout=20)
            self.assertEqual(process.returncode, code, (stdout, stderr))
            return json.loads(stdout)

    def library_command(self, *args, code=0):
        frames = []
        with self.process(*args) as process:
            while True:
                message = self.message(process)
                if "kind" not in message:
                    break
                kind = message["kind"]
                frames.append(kind)
                self.assertIs(message["dispatch"], False)
                self.assertNotIn("hosted_request", message)
                self.assertEqual(message["library_file_id"], self.FILE)
                if kind == "read_current_library_file":
                    path = Path(message["download_path"])
                    self.assertTrue(path.is_relative_to(self.state))
                    data = self.library_file.read_bytes()
                    path.write_bytes(data)
                    reply = {"library_file_id": self.FILE, "version_id": str(self.version),
                             "sha256": hashlib.sha256(data).hexdigest()}
                else:
                    self.assertEqual(kind, "replace_library_file")
                    self.assertEqual(message["expected_current_version"], self.version)
                    path = Path(message["upload_path"])
                    self.assertTrue(path.is_relative_to(self.state))
                    data = path.read_bytes()
                    self.assertEqual(len(data), message["bytes"])
                    self.library_file.write_bytes(data)
                    self.version += 1
                    reply = {"library_file_id": self.FILE, "status": "succeeded",
                             "current_version_number": self.version}
                process.stdin.write(json.dumps(reply).encode() + b"\n")
            extra, errors = process.communicate(timeout=20)
            self.assertEqual((process.returncode, extra), (code, b""), (message, errors))
            return message, frames

    def cart(self, action, *, code=0):
        request = self.home / "cart-input.json"
        install.write_json(request, action)
        return self.library_command("library-cart", self.operation, "--input", request, code=code)

    def observation(self, frame, quantity=0):
        seen = datetime.now(timezone.utc).isoformat()
        return {"action": "observe", "frame_id": frame["frame_id"], "plugin_id": self.PLUGIN,
                "addresses": [{"id": 7, "isSelected": True}], "address_observed_at": seen,
                "cart_observed_at": seen, "cart": snapshot(quantity)}

    def test_installed_permit_and_receipt_survive_a_new_scratch_installation(self):
        tools = self.command("tools")
        self.assertEqual(tools["library_cart_setup"], "library-bind")
        self.assertNotIn("cart_write_command", tools)
        self.assertNotIn("change_handoff", tools["orders_actions"])
        self.library_file.write_text(tools["library_cart_seed"])
        publication = ["read_current_library_file", "replace_library_file", "read_current_library_file"]
        binding, frames = self.library_command("library-bind", self.FILE)
        self.assertEqual((binding["status"], frames), ("library_bound", publication))
        self.assertEqual(self.command("tools")["library_cart_command"], "library-cart")
        for args, body in ((["hosted-cart", self.operation], {"action": "abort"}),
                           (["call", str(uuid.uuid4())], {"operation": "orders", "action": "change_handoff",
                                                          "order_id": "fixture"})):
            with self.subTest(command=args[0]):
                refused = self.command(*args, body=body, code=1)
                self.assertFalse(refused["ok"])
                self.assertIn("Library", refused["error"])

        begin = {"action": "begin", "product_id": PRODUCT, "isolated_new_cart": True,
                 "authorized_addresses": [{"id": 7, "isSelected": True}]}
        baseline, _ = self.cart(begin)
        self.assertEqual(baseline["hosted_request"]["plugin_id"], self.PLUGIN)
        self.assertEqual(self.cart(self.observation(baseline["hosted_request"]))[0]["status"], "baseline_verified")
        checking, _ = self.cart({"action": "add"})
        issued, frames = self.cart(self.observation(checking["hosted_request"]))
        self.assertEqual(frames, publication)
        self.assertIs(issued["dispatch"], True)
        self.assertEqual(issued["hosted_request"]["arguments"]["operations"], [{"productId": PRODUCT, "quantity": 1}])
        version = self.version

        original = self.build
        self.install_household()
        self.assertEqual(self.build["source_sha256"], original["source_sha256"])
        self.assertNotEqual(self.build["installed_runtime_sha256"], original["installed_runtime_sha256"])
        unbound, frames = self.library_command("library-bind", self.FILE, code=1)
        self.assertIn("registration", unbound["error"])
        self.assertEqual(frames, ["read_current_library_file"])
        rebound, frames = self.library_command("library-bind", self.FILE, "--registration", binding["registration"])
        self.assertEqual((rebound["registration"], frames), (binding["registration"], ["read_current_library_file"]))
        for action in ({"action": "status"}, begin):
            pending, frames = self.cart(action)
            self.assertEqual((pending["status"], pending["dispatch"], self.version),
                             ("awaiting_add_response", False, version))
            self.assertNotIn("hosted_request", pending)
            self.assertEqual(frames, ["read_current_library_file"])
        # A late, genuine response can advance the original operation after reinstall.
        frame = issued["hosted_request"]
        reply = {key: frame[key] for key in ("frame_id", "plugin_id", "tool", "arguments")}
        reply.update(action="acknowledge", dispatched_at=frame["issued_at"],
                     observed_at=datetime.now(timezone.utc).isoformat(),
                     result_source="original_attached_mutation_response", is_error=False,
                     invocation_id=None, cart=snapshot(1))
        accepted, frames = self.cart(reply)
        self.assertEqual((accepted["status"], accepted["dispatch"], frames), ("verify_add", False, publication))

    def test_open_empty_pipe_and_eof_release_the_installation(self):
        tools = self.command("tools")
        self.library_file.write_text(tools["library_cart_seed"])
        for close, ending in ((False, "timed out"), (True, "complete reply")):
            with self.subTest(close=close), self.process("library-bind", self.FILE, short_deadline=not close) as child:
                frame = self.message(child)
                self.assertEqual((frame["kind"], frame["dispatch"]), ("read_current_library_file", False))
                if close:
                    child.stdin.close()
                final = self.message(child)
                self.assertFalse(final["ok"])
                self.assertIn(ending, final["error"])
                self.assertEqual(child.wait(timeout=20), 1)
                self.assertEqual(child.stdout.read(), b"")
                self.assertFalse(Path(frame["download_path"]).parent.exists())
        self.assertEqual(self.command("tools")["library_cart_setup"], "library-bind")
        bound, _ = self.library_command("library-bind", self.FILE)
        self.assertEqual((bound["status"], self.version), ("library_bound", 1))

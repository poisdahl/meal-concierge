import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_identity
import install
import installed_dots
import runtime_retention
import runtime_rollback
from clients import dots, dots_session


class InstalledDotsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.code = self.root / "program"
        self.home = self.root / "planning"
        self.home.mkdir(mode=0o700)
        self.native = self.home / "native-meny"
        self.config = {"household": "Synthetic MENY", "browser_binding": {
            "origin": "https://meny.no", "browser_id": "synthetic-browser", "tab_id": "synthetic-tab",
            "account_sha256": "a" * 64, "cart_context_sha256": "b" * 64}}

    def stage(self, *, has_receipt=True):
        with patch.object(install, "run"), patch.object(install, "executable", return_value="uv"):
            release = install.stage_release(self.code)
        if not has_receipt:
            runner = release / "clients/dots_session.py"
            source = runner.read_text()
            self.assertIn('"call", "receipt", "inspect-cart"', source)
            runner.write_text(source.replace('"call", "receipt", "inspect-cart"', '"call", "inspect-cart"', 1))
        subprocess.run([sys.executable, "-I", "-B", "-m", "venv", "--without-pip", release / "venv"], check=True)
        install.configure_installed_bytecode(release)
        build = build_identity.create(install.SOURCE, release, install.PYTHON)
        install.write_json(release / build_identity.MANIFEST, build)
        return release, build

    def select(self, release, build):
        current = self.code / "current"
        current.unlink(missing_ok=True)
        current.symlink_to(release.name)
        config = self.home / "config.json"
        install.write_json(config, {"provider": "none", "household": "Synthetic planning"})
        install.write_json(self.code / "owner.json", {"home": str(self.home)})
        install.write_json(self.home / "runtime.json", {
            "manager": "external", "home": str(self.home), "code_root": str(self.code),
            "release": str(release), "runtime_identity": build,
            "paths": {"config": str(config), "state": str(self.home / "state")},
        })

    def native_call(self, action, value=None, *, root=None):
        current = self.code / "current"
        result = subprocess.run([current / "venv/bin/python", "-I", "-B", current / "foreground.py", "--home",
                                 self.home, "native-meny", action, *(["--root", root] if root else [])], cwd=self.root, timeout=60,
                                input=json.dumps(value) + "\n" if value else "", text=True, capture_output=True,
                                env={**os.environ, "HOME": str(self.root)})
        self.assertTrue(result.stdout, result.stderr)
        return result.returncode, [json.loads(line) for line in result.stdout.splitlines()]

    def test_installed_front_door_keeps_one_root_and_one_program_across_update(self):
        first, original = self.stage()
        self.select(first, original)
        code, replies = self.native_call("init", {"household": "Synthetic MENY"})
        self.assertEqual(code, 1)
        self.assertIn("requires the verified", replies[-1]["error"])
        self.assertFalse(self.native.exists())
        code, replies = self.native_call("init", self.config)
        self.assertEqual(code, 0, replies)
        self.assertEqual([reply["kind"] for reply in replies], ["core_ready", "core_result"])
        manifest = install.bounded_json(self.home / installed_dots.PIN)
        self.assertEqual(manifest["release"], first.name)
        # Lose just the launcher's final reply, after atomic publication.
        initializing = {**manifest, "phase": "initializing"}
        install.write_json(self.home / installed_dots.PIN, initializing)
        marker = dots_session.installed_intent_path(self.native)
        marker_bytes = marker.read_bytes()
        marker.unlink()
        self.assertEqual(self.native_call("use-current")[0], 1)
        self.assertEqual(self.native_call("init", self.config)[0], 1)
        self.assertEqual(install.bounded_json(self.home / installed_dots.PIN), initializing)
        marker.write_bytes(marker_bytes)
        self.assertEqual(self.native_call("init", {**self.config, "household": "Changed"})[0], 1)
        self.assertEqual(self.native_call("init", self.config)[0], 0)
        self.assertEqual(install.bounded_json(self.home / installed_dots.PIN), manifest)
        statefile = self.native / "state/state.json"
        state = json.loads(statefile.read_text())
        state["pending_checkout"] = {"status": "uncertain"}
        install.write_json(statefile, state)

        second, updated = self.stage()
        self.select(second, updated)
        meta = install.bounded_json(self.home / "runtime.json")
        info = installed_dots.discovery(self.home, meta, second, updated)
        self.assertEqual(info["guide"], str(first / "docs/dots.md"))
        self.assertFalse(info["current_program"])
        os.utime(first, (1, 1))
        candidates = runtime_retention.inventory(self.home, meta, 1)["rows"]
        self.assertNotIn(first.name, [row["id"] for row in candidates])
        self.assertEqual(self.native_call("use-current")[0], 1)
        self.assertEqual(install.bounded_json(self.home / installed_dots.PIN), manifest)
        code, replies = self.native_call("recover-expired-checkout", {"request_id": "00000000-0000-4000-8000-000000000001",
                                           "request": {"operation": "checkout", "action": "prepare_native"}})
        self.assertEqual(code, 1, replies)
        self.assertIn("only reconciles", replies[-1]["error"])
        code, replies = self.native_call("recover-checkout-tab", {"tab_id": "synthetic-replacement", "previous_tab_id": "synthetic-tab",
                                           "original_tab_retired": True, "original_payment_closed": True,
                                           "checkout_recovery": "00000000-0000-4000-8000-000000000001"})
        self.assertEqual(code, 1, replies)
        self.assertIn("exact pending MENY checkout", replies[-1]["error"])
        self.assertEqual(install.bounded_json(self.home / installed_dots.PIN), manifest)
        self.assertEqual(json.loads(statefile.read_text()), state)
        # An old program can still be independently verified against the pin.
        guide_path = first / "docs/dots.md"
        before_guide = guide_path.read_bytes()
        with guide_path.open("a") as guide:
            guide.write("unexpected change")
        self.assertEqual(self.native_call("inspect-cart")[0], 1)
        guide_path.write_bytes(before_guide)
        del state["pending_checkout"]
        state["pending_cancellation"] = {"status": "uncertain"}
        install.write_json(statefile, state)
        self.assertEqual(self.native_call("use-current")[0], 1)
        self.assertEqual(install.bounded_json(self.home / installed_dots.PIN), manifest)
        del state["pending_cancellation"]
        install.write_json(statefile, state)
        code, result = self.native_call("use-current")
        self.assertEqual(code, 0, result)
        self.assertEqual(install.bounded_json(self.home / installed_dots.PIN)["release"], second.name)
        self.assertEqual(json.loads(statefile.read_text()), state)
        self.assertFalse((self.home / "state").exists())
        self.native.rename(self.root / "retained-native")
        self.assertEqual(self.native_call("use-current")[0], 1)
        self.assertEqual(self.native_call("init", {"household": "Synthetic MENY"})[0], 1)
        self.assertFalse(self.native.exists())

    def test_receipt_uses_current_reader_without_changing_the_original_ready_pin(self):
        first, original = self.stage(has_receipt=False)
        self.select(first, original)
        self.assertEqual(self.native_call("init", self.config)[0], 0)
        identifier = str(uuid.uuid4())
        original_command = {"request_id": identifier, "request": {"operation": "setup", "action": "show"}}
        self.assertEqual(self.native_call("call", original_command)[0], 0)
        second, updated = self.stage()
        self.select(second, updated)
        state = self.home / "state"
        state.mkdir()
        install.write_json(state / runtime_rollback.GUARD, {"status": "never_started"})
        (self.home / ".installer.lock").chmod(0o400)
        registry = self.root / ".meal-concierge-dots-targets"

        def installed_files():
            return {p: p.read_bytes() for home in (self.home, registry) for p in home.rglob("*") if p.is_file()}

        before = installed_files()
        self.assertIn("receipt", installed_dots.discovery(self.home, install.bounded_json(self.home / "runtime.json"),
                                                        second, updated)["actions"])
        code, replies = self.native_call("receipt", {"request_id": identifier})
        self.assertEqual(code, 0, replies)
        self.assertEqual([reply["kind"] for reply in replies], ["core_ready", "core_result"])
        self.assertEqual(replies[-1]["status"], "completed")
        self.assertEqual(replies[-1]["observation_scope"], "historical")
        self.assertNotIn("dispatch", replies[-1])
        self.assertEqual(installed_files(), before)
        self.assertEqual(self.native_call("receipt", {"request_id": identifier},
                                         root=self.home / "native-meny-connected")[0], 1)
        self.assertEqual(installed_files(), before)
        self.assertFalse((self.home / "native-meny-connected").exists())

        pin_path = self.home / installed_dots.PIN
        ready_pin = install.bounded_json(pin_path)
        install.write_json(pin_path, {**ready_pin, "phase": "initializing"})
        before = installed_files()
        code, replies = self.native_call("receipt", {"request_id": identifier})
        self.assertEqual(code, 1, replies)
        self.assertEqual(replies[-1]["status"], "unavailable")
        self.assertIn("ready MENY program pin", replies[-1]["error"])
        self.assertEqual(installed_files(), before)

        install.write_json(pin_path, ready_pin)
        runtime_path = self.home / "runtime.json"
        runtime = install.bounded_json(runtime_path)
        install.write_json(runtime_path, {})
        before = installed_files()
        code, replies = self.native_call("receipt", {"request_id": identifier})
        self.assertEqual((code, replies[-1]["status"]), (1, "unavailable"))
        self.assertNotIn(str(self.home), json.dumps(replies))
        self.assertEqual(installed_files(), before)

        install.write_json(runtime_path, runtime)
        install.write_json(self.home / "config.json", {})
        before = installed_files()
        code, replies = self.native_call("receipt", {"request_id": identifier})
        self.assertEqual((code, replies[-1]["status"], replies[-1]["kind"]), (1, "unavailable", "core_result"))
        self.assertNotIn("dispatch", replies[-1])
        self.assertEqual(installed_files(), before)

    def test_connected_sibling_keeps_old_unbound_household_and_pins_both_programs(self):
        first, original = self.stage()
        self.select(first, original)
        with patch.dict(os.environ, HOME=str(self.root)):
            dots_session.init(self.native, {"household": "Existing pilot menus"}, None)
        old_pin = {"format": 1, "root": str(self.native), "release": first.name, "build": original, "phase": "ready"}
        install.write_json(self.home / installed_dots.PIN, old_pin)
        old_files = {p: p.read_bytes() for p in self.native.rglob("*") if p.is_file()}
        second, newer = self.stage()
        self.select(second, newer)
        meta = install.bounded_json(self.home / "runtime.json")
        discovery = installed_dots.discovery(self.home, meta, second, newer)
        sibling = Path(discovery["bound_household"]["root"])
        self.assertEqual(discovery["guide"], str(first / "docs/dots.md"))
        self.assertEqual(discovery["bound_household"]["guide"], str(second / "docs/dots.md"))
        self.assertEqual(self.native_call("init", self.config, root=sibling)[0], 0)
        self.assertEqual(self.native_call("use-current", root=sibling)[0], 0)
        self.assertEqual(install.bounded_json(sibling / "config.json"), self.config)
        self.assertEqual(install.bounded_json(self.home / installed_dots.PIN), old_pin)
        self.assertEqual({p: p.read_bytes() for p in self.native.rglob("*") if p.is_file()}, old_files)
        third, latest = self.stage()
        self.select(third, latest)
        sibling_pin = (self.home / installed_dots.BOUND_PIN).read_bytes()
        code, receipt = self.native_call("receipt", {"request_id": str(uuid.uuid4())}, root=sibling)
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt[-1]["status"], "not_found")
        self.assertEqual((self.home / installed_dots.BOUND_PIN).read_bytes(), sibling_pin)
        for release in (first, second):
            os.utime(release, (1, 1))
        rows = runtime_retention.inventory(self.home, install.bounded_json(self.home / "runtime.json"), 1)["rows"]
        self.assertFalse({first.name, second.name} & {row["id"] for row in rows})

    def test_interrupted_staged_init_keeps_original_registry_intent_and_can_finish(self):
        with patch.dict(os.environ, HOME=str(self.root)):
            with patch.object(dots_session.Application, "handle", side_effect=OSError("fixture interruption")):
                with self.assertRaisesRegex(OSError, "fixture interruption"):
                    dots_session.init(self.native, self.config, None, installed=True)
            self.assertFalse(self.native.exists())
            intent = dots_session.target_owner(self.native, self.config)
            self.assertEqual(install.bounded_json(dots_session.installed_intent_path(self.native)), intent)
            registry = self.root / ".meal-concierge-dots-targets"
            self.assertEqual([install.bounded_json(p) for p in registry.glob("*.json")], [intent, intent])
            with self.assertRaisesRegex(ValueError, "original installed MENY initialization"):
                dots_session.init(self.native, {**self.config, "household": "Another"}, None, installed=True)
            dots_session.init(self.native, self.config, None, installed=True)
            self.assertTrue(installed_dots.verify_native_root(self.native))
            self.assertEqual(dots.encoded(self.config), (self.native / "config.json").read_bytes())

    def test_package_files_guides_and_clean_layout_are_part_of_the_build(self):
        release, identity = self.stage()
        self.assertEqual(install.candidate_identity(release), identity)
        self.select(release, identity)
        meta = install.bounded_json(self.home / "runtime.json")
        self.assertEqual(installed_dots.discovery(self.home, meta, release, identity)["order_cancellation_actions"],
                         ["cancel_prepare", "cancel_confirm", "cancel_reconcile"])
        cancellation = release / "clients/dots_meny_cancellation.py"
        program = cancellation.read_bytes()
        cancellation.write_bytes(program + b"\n")
        with self.assertRaisesRegex(RuntimeError, "bytes changed"):
            install.candidate_identity(release)
        cancellation.write_bytes(program)
        for extra in ("unshipped.py", "dots.pyc", "__pycache__", "fake.so"):
            path = release / "clients" / extra
            if extra == "__pycache__":
                path.mkdir()
            else:
                path.write_text("# inert fixture")
            with self.assertRaisesRegex(ValueError, "Dot package layout"):
                install.candidate_identity(release)
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
        guide = release / "docs/reference.md"
        original = guide.read_bytes()
        guide.write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "bytes changed"):
            install.candidate_identity(release)
        guide.unlink()
        guide.symlink_to(install.SOURCE / "docs/reference.md")
        with self.assertRaisesRegex(ValueError, "irregular"):
            install.candidate_identity(release)
        guide.unlink()
        guide.write_bytes(original)
        self.assertEqual(install.candidate_identity(release), identity)


if __name__ == "__main__":
    unittest.main()

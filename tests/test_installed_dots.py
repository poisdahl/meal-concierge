import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_identity
import install
import installed_dots
import runtime_retention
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

    def stage(self):
        with patch.object(install, "run"), patch.object(install, "executable", return_value="uv"):
            release = install.stage_release(self.code)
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

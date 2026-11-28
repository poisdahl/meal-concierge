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


class InstalledDotsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.code = self.root / "program"
        self.home = self.root / "planning"
        self.home.mkdir(mode=0o700)
        self.native = self.home / "native-meny"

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

    def native_call(self, action, value=None):
        current = self.code / "current"
        result = subprocess.run([current / "venv/bin/python", "-I", "-B", current / "foreground.py", "--home",
                                 self.home, "native-meny", action], cwd=self.root, timeout=60,
                                input=json.dumps(value) + "\n" if value else "", text=True, capture_output=True,
                                env={**os.environ, "HOME": str(self.root)})
        self.assertTrue(result.stdout, result.stderr)
        return result.returncode, [json.loads(line) for line in result.stdout.splitlines()]

    def test_installed_front_door_keeps_one_root_and_one_program_across_update(self):
        first, original = self.stage()
        self.select(first, original)
        code, replies = self.native_call("init", {"household": "Synthetic MENY"})
        self.assertEqual(code, 0, replies)
        self.assertEqual([reply["kind"] for reply in replies], ["core_ready", "core_result"])
        manifest = install.bounded_json(self.home / installed_dots.PIN)
        self.assertEqual(manifest["release"], first.name)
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
        # An old program can still be independently verified against the pin.
        guide_path = first / "docs/dots.md"
        before_guide = guide_path.read_bytes()
        with guide_path.open("a") as guide:
            guide.write("unexpected change")
        self.assertEqual(self.native_call("inspect-cart")[0], 1)
        guide_path.write_bytes(before_guide)
        del state["pending_checkout"]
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

    def test_package_files_guides_and_clean_layout_are_part_of_the_build(self):
        release, identity = self.stage()
        self.assertEqual(install.candidate_identity(release), identity)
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

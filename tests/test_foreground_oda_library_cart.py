"""Exercise ordinary shopping through the installed runner and a conditional private Library fixture."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_identity
from core import StateStore
import hosted_oda_cart
import install
import test_foreground_oda_library as foreground_fixture
import test_hosted_oda_delivery as delivery
import test_hosted_oda_menu as menu
import test_installed_dots


class RegisteredShoppingTests(unittest.TestCase):
    class InstalledHost(foreground_fixture.ForegroundLibraryTests):
        def install_household(self):
            super().install_household()
            self.build = self.add_crypto(self.source, self.release)
            manifest = install.bounded_json(self.home / "runtime.json")
            selected = ("source_commit", "source_sha256", "dependencies_sha256",
                        "installed_runtime_sha256", "source_modified", "release_tag")
            install.write_json(self.home / "runtime.json", {**manifest, "runtime_identity":
                               {key: self.build[key] for key in selected}})

        @staticmethod
        def add_crypto(source, release):
            # This lightweight installer fixture normally has an empty venv. Copy the
            # test environment's real AES-GCM implementation into the verified build.
            import cryptography
            import _cffi_backend

            packages, = release.glob("venv/lib/python*/site-packages")
            shutil.copytree(Path(cryptography.__file__).parent, packages / "cryptography",
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy2(_cffi_backend.__file__, packages)
            identity = build_identity.create(source, release, install.PYTHON)
            install.write_json(release / build_identity.MANIFEST, identity)
            return identity

    @classmethod
    def setUpClass(cls):
        cls.InstalledHost.setUpClass()
        cls.addClassCleanup(cls.InstalledHost.doClassCleanups)

    def setUp(self):
        self.host = self.InstalledHost()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()
        self.operation = str(uuid.uuid4())

    def bind(self, planning=None):
        tools = self.host.command("tools")
        self.assertNotIn("cart_write_command", tools)
        self.assertEqual(tools["library_shopping_setup"], "library-shopping-bind")
        self.host.library_file.write_text(tools["library_shopping_seed"])
        options = ["--planning-home", str(planning.home)] if planning else []
        bound, frames = self.host.library_command("library-shopping-bind", self.host.FILE, *options)
        self.assertEqual(frames, ["read_current_library_file", "replace_library_file", "read_current_library_file"])
        self.assertEqual(bound["status"], "library_shopping_bound")
        key = Path(bound["registration_file"])
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        secret = key.read_text().strip()
        self.assertNotIn(secret, json.dumps(bound))
        self.assertEqual(hashlib.sha256(bytes.fromhex(secret)).hexdigest(), bound["registration_sha256"])
        tools = self.host.command("tools")
        self.assertEqual(tools["cart_write_command"], "library-shopping")
        self.assertNotIn("change_handoff", tools["orders_actions"])
        self.assertNotIn("library_cart_command", tools)
        self.assertEqual("menu_shopping_command" in tools, planning is not None)
        self.assertEqual(tools.get("menu_shopping_selection"), "selected_requirement_ids" if planning else None)
        self.assertEqual(tools["order_eligibility_start"], "begin_order_eligibility")
        return key

    def shopping(self, action, *, code=0, **fields):
        source = self.host.home / "shopping-input.json"
        install.write_json(source, {"action": action, **fields})
        result, frames = self.host.library_command("library-shopping", self.operation, "--input", source, code=code)
        if result.get("dispatch") is True:
            self.assertEqual(frames, ["read_current_library_file", "replace_library_file", "read_current_library_file"])
        return result

    def test_one_product_enrollment_does_not_open_ordinary_shopping(self):
        tools = self.host.command("tools")
        self.host.library_file.write_text(tools["library_cart_seed"])
        self.host.library_command("library-bind", self.host.FILE)
        original = self.host.version, self.host.library_file.read_bytes()
        key = self.host.home / "new-recovery.key"
        key.touch(mode=0o600)
        key.write_text("1" * 64 + "\n")
        for args in ([], ["--transfer-one-product"],
                     ["--transfer-one-product", "--registration-file", key]):
            result, _ = self.host.library_command("library-shopping-bind", self.host.FILE, *args, code=1)
            self.assertFalse(result["ok"])
        tools = self.host.command("tools")
        self.assertEqual(tools["library_cart_command"], "library-cart")
        self.assertNotIn("cart_write_command", tools)
        self.assertEqual((self.host.version, self.host.library_file.read_bytes()), original)

    def planning(self):
        plan = self.InstalledHost()
        self.addCleanup(plan.doCleanups)
        plan.install_household()
        manifest = install.bounded_json(plan.home / "runtime.json")
        manifest.pop("hosted_oda_plugin")
        install.write_json(plan.home / "runtime.json", manifest)
        settings = {"provider": "none", "household": "Synthetic separate planning"}
        install.write_json(plan.home / "config.json", settings)
        (plan.state / "state.json").unlink()
        StateStore(plan.state, settings)
        (plan.state / "recipes.sqlite3").write_bytes(b"")
        return plan

    def next_program_source(self, base=None):
        source = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "source"
        shutil.copytree(base or self.host.source, source)
        with (source / "foreground.py").open("a") as stream:
            stream.write("\n# Next synthetic release\n")
        subprocess.run(["git", "-C", source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "-c", "commit.gpgsign=false", "commit", "-am", "Next synthetic release"], check=True,
                       capture_output=True)
        return source

    def configure_managed_homes(self, plan):
        from recipes import RecipeStore

        # Set up complete managed households, including the installer's original
        # layout. Only staging dependencies is replaced by an offline fixture.
        for home in (plan, self.host):
            settings = install.bounded_json(home.home / "config.json")
            meta = install.completed_manifest(home.home)
            meta["paths"]["maintenance"] = str(home.home / "maintenance.json")
            meta.update(format=1, name="fixture", unit=None, runtime_path=os.defpath)
            install.write_json(home.home / "runtime.json", meta)
            if home is self.host:
                (home.state / "state.json").unlink()
                StateStore(home.state, settings)
            (home.state / "recipes.sqlite3").unlink()
            RecipeStore(home.state / "recipes.sqlite3", settings["household"]).search()

    def prepare_update(self, home, source):
        fixture = test_installed_dots.InstalledDotsTests()
        fixture.code = home.release.parent
        with patch.object(install, "SOURCE", source):
            release, _ = fixture.stage()
        home.add_crypto(source, release)
        with patch.object(install, "stage_release", return_value=release):
            return release, install.prepare_program(home.home, install.completed_manifest(home.home))

    def apply_update(self, home, source, preparation):
        return subprocess.run([sys.executable, "-I", "-B", source / "install.py", "update", "--home", home.home,
                               "--prepared-program", preparation["prepared_program"]], capture_output=True, text=True,
                              cwd=home.home, env={**os.environ, "HERMES_HOME": str(home.home / "hermes")}, timeout=60)

    def test_one_hop_upgrade_rejects_replaced_planning_ledger_with_original_rollback_still_present(self):
        plan = self.planning()
        self.configure_managed_homes(plan)
        self.bind(plan)
        self.save_menu(plan)
        source = self.next_program_source()
        release, prepared = self.prepare_update(plan, source)
        updated = self.apply_update(plan, source, prepared)
        self.assertEqual(updated.returncode, 0, updated.stderr)
        plan.release = release
        rollback = plan.home / "rollback.json"
        self.assertEqual(install.bounded_json(rollback, 32 * 1024 * 1024)["status"], "armed")
        self.host.release, prepared = self.prepare_update(self.host, source)
        argv = prepared["library_shopping_upgrade_argv"][6:]
        before = (self.host.version, self.host.library_file.read_bytes())
        marker = plan.state / ".foreground-receipts.json"
        binding = plan.state / "foreground-calls/ledger.json"
        original = marker.read_bytes(), binding.read_bytes()
        other = str(uuid.uuid4())
        install.write_json(marker, {"phase": "ready", "ledger_id": other})
        install.write_json(binding, {"ledger_id": other})
        refused, frames = self.host.library_command(*argv, code=1)
        self.assertIn("recover its installer records", refused["error"])
        self.assertEqual(frames, ["read_current_library_file"])
        self.assertEqual(before, (self.host.version, self.host.library_file.read_bytes()))
        marker.write_bytes(original[0])
        binding.write_bytes(original[1])
        upgraded, _ = self.host.library_command(*argv)
        self.assertEqual(upgraded["status"], "library_shopping_upgraded")

    def test_two_planning_updates_recover_a_register_enrolled_before_portable_checkpoints(self):
        plan = self.planning()
        self.configure_managed_homes(plan)
        key = self.bind(plan)
        menu_request = self.save_menu(plan)
        first = self.next_program_source()
        second = self.next_program_source(first)
        for source in (first, second):
            release, prepared = self.prepare_update(plan, source)
            updated = self.apply_update(plan, source, prepared)
            self.assertEqual(updated.returncode, 0, updated.stderr)
            plan.release = release
        # The most recent rollback artifact cannot witness the original source,
        # and an otherwise successful update need not arm rollback at all.
        (plan.home / "rollback.json").unlink(missing_ok=True)
        self.host.release, prepared = self.prepare_update(self.host, second)
        result, _ = self.host.library_command(*prepared["library_shopping_upgrade_argv"][6:])
        self.assertEqual(Path(result["registration_file"]), key)
        self.assertEqual(result["planning_checkpoint_next"]["action"], "checkpoint_planning")
        updated = self.apply_update(self.host, second, prepared)
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.operation = str(uuid.uuid4())
        quote = self.shopping("begin_menu", **menu_request)
        self.assertEqual(quote["status"], "menu_search")
        self.assertFalse(quote["dispatch"])

    def test_prepared_upgrade_keeps_the_original_library_and_recipe_pair_across_installer_updates(self):
        from hosted_oda import BREAKDOWN_FIELDS, CART_REQUEST

        plan = self.planning()
        self.configure_managed_homes(plan)
        receipt = str(uuid.uuid4())
        frame = self.host.command("call", receipt, body=CART_REQUEST)["hosted_request"]
        reply = {key: frame[key] for key in ("read_id", "plugin_id", "tool", "arguments")}
        reply.update(observed_at=datetime.now(timezone.utc).isoformat(),
                     cart={"groups": [], "productQuantityCount": 0, "totalGrossAmount": "0.00",
                           "totalBreakdown": dict.fromkeys(BREAKDOWN_FIELDS, "0.00"), "url": "https://oda.com/no/cart/"})
        self.host.command("complete-hosted", receipt, body=reply)
        plan.command("oda-recipes-bind", "--hosted-home", self.host.home, "--receipt", receipt, "--enable-recipes")
        key = self.bind(plan)
        saved_key = key.read_bytes()
        menu_request = self.save_menu(plan)
        checkpoint = self.shopping("checkpoint_planning", planning_home=str(plan.home), **self.receipts)
        source = self.next_program_source()

        release, prepared = self.prepare_update(self.host, source)
        refused = self.apply_update(self.host, source, prepared)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("register upgrade", refused.stderr)
        self.assertEqual((self.host.release.parent / "current").resolve(), self.host.release)
        self.assertFalse((self.host.home / "pending-install.json").exists())
        plan_release, plan_prepared = self.prepare_update(plan, source)
        updated = self.apply_update(plan, source, plan_prepared)
        self.assertEqual(updated.returncode, 0, updated.stderr)
        plan.release = plan_release
        # Older installations may have lost their updater evidence. The encrypted
        # portable proof must independently authenticate this exact restored data.
        (plan.home / "rollback.json").unlink(missing_ok=True)
        history_file, = plan.home.glob(".dots-planning-programs-*.json")
        history_file.unlink()
        self.host.release = release
        argv = prepared["library_shopping_upgrade_argv"]
        self.assertEqual(argv[:6], [str(release / "venv/bin/python"), "-I", "-B", str(release / "foreground.py"),
                                    "--home", str(self.host.home)])
        # Staging this candidate cannot expose its cart or recipe commands.
        self.assertFalse(self.host.command("tools", code=1)["ok"])
        upgraded, frames = self.host.library_command(*argv[6:])
        self.assertEqual(frames, ["read_current_library_file", "replace_library_file", "read_current_library_file"])
        self.assertEqual(upgraded["status"], "library_shopping_upgraded")
        self.assertEqual(Path(upgraded["registration_file"]), key)
        self.assertEqual(key.read_bytes(), saved_key)
        updated = self.apply_update(self.host, source, prepared)
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertEqual(self.host.command("tools")["menu_shopping_command"], "library-shopping")
        pair = plan.command("tools")["oda_recipe_source"]
        self.assertEqual((pair["status"], pair["request_id"]), ("verified", receipt))
        self.assertEqual(pair["shopping"]["menu_shopping_command"], "library-shopping")
        historical = self.shopping("status")
        self.assertEqual(historical["checkpoint_sha256"], checkpoint["checkpoint_sha256"])
        self.assertNotEqual(upgraded["planning_checkpoint_sha256"], historical["checkpoint_sha256"])
        repeated, frames = self.host.library_command("library-shopping-upgrade")
        self.assertEqual(repeated, upgraded)
        self.assertEqual(frames, ["read_current_library_file"])
        cold = self.InstalledHost()
        self.addCleanup(cold.doCleanups)
        cold.source = source
        cold.install_household()
        cold.library_file, cold.version = self.host.library_file, self.host.version
        recovery = cold.home / "confirmed-checkpoint.json"
        install.write_json(recovery, checkpoint["library_checkpoint"])
        rebound, frames = cold.library_command("library-shopping-bind", cold.FILE, "--registration-file", key,
                                               "--checkpoint-file", recovery)
        self.assertEqual(frames, ["read_current_library_file"])
        self.assertEqual(rebound["planning_checkpoint_sha256"], upgraded["planning_checkpoint_sha256"])
        self.host = cold
        restored = self.restore_plan(plan, source=source)
        self.operation = str(uuid.uuid4())
        transfer = self.shopping("restore_planning", checkpoint_sha256=rebound["planning_checkpoint_sha256"],
                                 original_planning_home=str(plan.home), planning_home=str(restored),
                                 original_planning_retired=True, **self.receipts)
        self.assertEqual(transfer["status"], "planning_source_restored")
        self.operation = str(uuid.uuid4())
        self.assertEqual(self.shopping("begin_menu", **{**menu_request, "planning_home": str(restored)})["status"],
                         "menu_search")

    def test_upgrade_returns_checkpoint_action_when_profile_changed_and_never_renews_stale_approval(self):
        plan = self.planning()
        self.bind(plan)
        self.save_menu(plan)
        self.shopping("checkpoint_planning", planning_home=str(plan.home), **self.receipts)

        def portions(quantity):
            plan.command("call", str(uuid.uuid4()), body={
                "operation": "profile", "action": "update", "changes": {"meals": {"portions": quantity}}})

        portions(3)
        updated, _ = self.host.library_command("library-shopping-upgrade")
        self.assertNotIn("planning_checkpoint_sha256", updated)
        self.assertEqual(updated["planning_checkpoint_next"]["action"], "checkpoint_planning")
        self.assertEqual(updated["planning_checkpoint_next"]["planning_home"], str(plan.home))
        portions(2)
        still_stale, frames = self.host.library_command("library-shopping-upgrade")
        self.assertEqual(still_stale, updated)
        self.assertEqual(frames, ["read_current_library_file"])

    def save_menu(self, plan, portions=2, *, previous=None, week=41, include_tomatoes=False, main_ingredient=None):
        def call(operation, action, *, identifier=None, **fields):
            body = {"operation": operation, "action": action, "response_view": "agent" if operation == "menu" else "full", **fields}
            return plan.command("call", identifier or str(uuid.uuid4()), body=body)["result"]

        call("setup", "apply", keep_current=True)
        recipe = {"name": "Synthetic pasta", "portions": 2, "steps": ["Cook the pasta."],
                  "ingredients": [{"raw": "500 g spagetti", "item": "Spagetti", "quantity": 500,
                                   "unit": "g", "scalable": True}],
                  "source": {"kind": "user", "publisher": "Fixture", "relationship": "user_supplied"},
                  "rights": {"storage": "full", "credit": "Fixture"}}
        if main_ingredient:
            recipe.update(name="Synthetic " + main_ingredient["item"], ingredients=[main_ingredient], steps=["Cook."])
        if include_tomatoes:
            recipe["ingredients"].append({"raw": "100 g tomater", "item": "Tomater", "quantity": 100,
                                          "unit": "g", "scalable": True})
        saved = call("recipes", "save", recipe=recipe, idempotency_key="registered-oda-recipe")["recipe"]
        selected = {"recipe_ref": {"id": saved["id"], "revision": saved["revision"]}, "portions": portions}
        schedule = [{"day": date.fromisocalendar(2026, week, 2).isoformat(), "meal": recipe["name"], "portions": portions}]
        self.receipts = {"menu_save_request_id": str(uuid.uuid4()), "menu_read_request_id": str(uuid.uuid4())}
        call("menu", "save", identifier=self.receipts["menu_save_request_id"],
             menu={"week": f"2026-W{week}", "dishes": [selected], "schedule": schedule},
             **({"menu_ref": previous} if previous else {}))
        call("menu", "get", identifier=self.receipts["menu_read_request_id"])
        listed = call("shopping_list", "get")
        return {"planning_home": str(plan.home), "menu_ref": listed["menu_ref"], "list_ref": listed["list_ref"],
                "stock_ref": listed["stock_check"]["stock_ref"], "mode": "restore", "isolated_new_cart": True,
                "authorized_addresses": delivery.ADDRESS}

    def restore_plan(self, plan, *, source=None):
        root = self.host.library_file.parent.resolve()
        backup, restored, program = root / "backup", root / "r", root / "p"
        source = source or self.InstalledHost.source
        fixture = test_installed_dots.InstalledDotsTests()
        fixture.code = program
        with patch.object(install, "SOURCE", source):
            release, _ = fixture.stage()

        # Use the ordinary backup, restore and explicit adopt paths. Only the
        # network-dependent release staging has been done by the offline fixture.
        for action in (["backup", "--backup", backup, "--home", plan.home],
                       ["restore", "--backup", backup, "--home", restored],
                       ["install", "--adopt", "--manager", "external", "--legacy-unit", "none", "--provider", "none",
                        "--home", restored, "--code-root", program, "--config", restored / "config.json",
                        "--state", restored / "state", "--socket", restored / "s"]):
            entry = [source / "install.py"]
            if action[0] == "install":
                entry = ["-c", "import sys; from pathlib import Path; sys.path.insert(0,sys.argv.pop(1)); "
                         "import install; staged=Path(sys.argv.pop(1)); install.stage_release=lambda *a: staged; "
                         "install.main()", source, release]
            result = subprocess.run([sys.executable, "-I", "-B", *entry, *action], cwd=root, timeout=60,
                                    env={**os.environ, "HOME": str(root), "HERMES_HOME": str(root / "hermes")},
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return restored

    def test_officially_restored_plan_requires_portable_original_receipts_and_settled_cart(self):
        plan = self.planning()
        self.bind(plan)
        menu_request = self.save_menu(plan)
        checkpoint = self.shopping("checkpoint_planning", planning_home=str(plan.home), **self.receipts)
        self.assertEqual(checkpoint["status"], "planning_checkpoint_saved")
        restored = self.restore_plan(plan)
        original = install.completed_manifest(plan.home)
        adopted = install.completed_manifest(restored)
        self.assertNotEqual(original["release"], adopted["release"])
        self.assertNotEqual(original["runtime_identity"]["installed_runtime_sha256"],
                            adopted["runtime_identity"]["installed_runtime_sha256"])
        transfer = {"checkpoint_sha256": checkpoint["checkpoint_sha256"], "original_planning_home": str(plan.home),
                    "planning_home": str(restored), "original_planning_retired": True, **self.receipts}

        current, change = str(uuid.uuid4()), str(uuid.uuid4())
        self.operation = current
        self.shopping("begin_menu", **menu_request)
        self.operation = change
        self.assertFalse(self.shopping("restore_planning", code=1, **transfer)["ok"])
        self.operation = current
        self.shopping("abort")
        self.operation = change
        read_path = restored / "state/foreground-calls" / (self.receipts["menu_read_request_id"] + ".json")
        saved = read_path.read_bytes()
        # Even a locally valid receipt for the same menu lacks the witnessed bytes.
        install.write_json(read_path, {**json.loads(saved), "input_sha256": "1" * 64})
        self.assertFalse(self.shopping("restore_planning", code=1, **transfer)["ok"])
        read_path.write_bytes(saved)
        self.assertEqual(self.shopping("restore_planning", **transfer)["status"], "planning_source_restored")
        self.assertEqual(self.shopping("status")["status"], "historical_planning_source_restored")
        self.operation = str(uuid.uuid4())
        self.assertFalse(self.shopping("begin_menu", code=1, **menu_request)["ok"])
        reopened = self.shopping("begin_menu", **{**menu_request, "planning_home": str(restored)})
        self.assertEqual(reopened["status"], "menu_search")
        self.assertFalse(reopened["dispatch"])

    def test_older_menu_and_missing_receipt_cannot_replace_last_witnessed_plan_in_same_home(self):
        plan = self.planning()
        self.bind(plan)
        state = plan.state / "state.json"

        def checkpoint(receipts, code=0):
            self.operation = str(uuid.uuid4())
            return self.shopping("checkpoint_planning", code=code, planning_home=str(plan.home), **receipts)

        older = self.save_menu(plan)
        older_state, older_receipts = state.read_bytes(), self.receipts
        self.assertTrue(checkpoint(older_receipts)["ok"])
        newer = self.save_menu(plan, portions=4, previous=older["menu_ref"], week=42)
        self.assertNotEqual(newer["menu_ref"], older["menu_ref"])
        newer_state, newer_receipts = state.read_bytes(), self.receipts
        # Merely opening a newer ordinary shopping operation supersedes the old
        # approval context, even before the newer plan receives its own checkpoint.
        self.operation = str(uuid.uuid4())
        self.assertEqual(self.shopping("begin_menu", **newer)["status"], "menu_search")
        self.shopping("abort")
        state.write_bytes(older_state)
        self.operation = str(uuid.uuid4())
        self.assertFalse(self.shopping("begin_menu", code=1, **older)["ok"])
        self.assertFalse(checkpoint(older_receipts, code=1)["ok"])
        state.write_bytes(newer_state)
        self.assertTrue(checkpoint(newer_receipts)["ok"])

        # Only state.json is restored. Even with both newer receipts present,
        # a previously superseded menu cannot become a shopping source again.
        state.write_bytes(older_state)
        self.operation = str(uuid.uuid4())
        self.assertFalse(self.shopping("begin_menu", code=1, **older)["ok"])
        self.assertFalse(checkpoint(older_receipts, code=1)["ok"])
        state.write_bytes(newer_state)
        following = self.save_menu(plan, portions=6, previous=newer["menu_ref"], week=43)
        read_path = plan.state / "foreground-calls" / (newer_receipts["menu_read_request_id"] + ".json")
        read_bytes = read_path.read_bytes()
        read_path.unlink()
        self.operation = str(uuid.uuid4())
        self.assertFalse(self.shopping("begin_menu", code=1, **following)["ok"])
        self.assertFalse(checkpoint(self.receipts, code=1)["ok"])
        install.write_json(read_path, json.loads(read_bytes))
        self.assertTrue(checkpoint(self.receipts)["ok"])
        self.operation = str(uuid.uuid4())
        self.assertEqual(self.shopping("begin_menu", **following)["status"], "menu_search")

    def test_superseded_profile_needs_fresh_review_of_the_same_menu_and_original_register_version(self):
        plan = self.planning()
        self.bind(plan)
        menu_request = self.save_menu(plan)
        self.shopping("checkpoint_planning", planning_home=str(plan.home), **self.receipts)

        def portions(quantity):
            body = {"operation": "profile", "action": "update", "changes": {"meals": {"portions": quantity}}}
            plan.command("call", str(uuid.uuid4()), body=body)

        def begin_review():
            self.operation = str(uuid.uuid4())
            return self.shopping("begin_planning_review", planning_home=str(plan.home), current_library_version=self.host.version)

        def confirm(review, code=0):
            return self.shopping("confirm_planning_review", code=code, review_digest=review["review_digest"],
                                 accept_current_planning=True)

        portions(3)
        self.operation = str(uuid.uuid4())
        self.shopping("begin_menu", **menu_request)
        self.shopping("abort")
        portions(2)
        self.operation = str(uuid.uuid4())
        self.assertFalse(self.shopping("begin_menu", code=1, **menu_request)["ok"])
        self.assertFalse(self.shopping("checkpoint_planning", code=1, planning_home=str(plan.home), **self.receipts)["ok"])
        first = begin_review()
        first_id = self.operation
        second = begin_review()
        second_id = self.operation
        self.assertFalse(second["dispatch"])
        self.operation = first_id
        self.assertIn("register changed", confirm(first, code=1)["error"])
        self.operation = second_id
        self.assertFalse(confirm(second, code=1)["ok"])
        self.assertEqual([(row["request"]["operation"], row["request"]["action"]) for row in second["planning_reads"]],
                         [("menu", "get"), ("shopping_list", "get"), ("profile", "show")])
        for row in second["planning_reads"]:
            self.assertTrue(plan.command("call", row["request_id"], body=row["request"])["ok"])
        approved = confirm(second)
        self.assertEqual((approved["status"], approved["dispatch"]), ("planning_context_reviewed", False))
        self.assertNotIn("hosted_request", approved)
        self.assertEqual(self.shopping("status")["status"], "historical_planning_context_reviewed")
        self.operation = str(uuid.uuid4())
        self.assertEqual(self.shopping("begin_menu", **menu_request)["status"], "menu_search")

    def menu_read(self, response, quantity=0):
        frame = response["hosted_request"]
        seen = datetime.now(timezone.utc).isoformat()
        fields = {"frame_id": frame["frame_id"], "plugin_id": self.host.PLUGIN, "addresses": delivery.ADDRESS,
                  "address_observed_at": seen}
        for tool in frame["tools"]:
            if tool["tool"] == "product_search":
                query, = tool["arguments"]["queries"]
                fields.update(products_observed_at=seen, catalog_arguments=tool["arguments"],
                              catalog={"result": [{"query": query, "hasMore": False, "products": [{
                                  "id": menu.PASTA, "name": "Synthetic spaghetti", "description": "500 g",
                                  "price": menu.amount(menu.PASTA_PRICE), "availability": {"isAvailable": True}}]}]})
            if tool["tool"] == "get_cart":
                fields.update(cart_observed_at=seen, cart=menu.cart_data({menu.PASTA: quantity} if quantity else {}))
        return fields

    def menu_ack(self, response, quantity, *, cart=None):
        frame = response["hosted_request"]
        return self.shopping("acknowledge", **{key: frame[key] for key in ("frame_id", "plugin_id", "tool", "arguments")},
                             dispatched_at=frame["issued_at"], observed_at=datetime.now(timezone.utc).isoformat(),
                             result_source="original_attached_mutation_response", is_error=False, invocation_id=None,
                             cart=menu.cart_data({menu.PASTA: quantity} if quantity else {}) if cart is None else cart)

    def test_installed_oda_described_rice_multipack_review_reprice_and_cart_readback(self):
        plan = self.planning()
        self.bind(plan)
        request = self.save_menu(plan, main_ingredient={"raw": "125 g jasminris", "item": "Jasminris",
                                                        "quantity": 125, "unit": "g", "scalable": True})
        sku, name = 8812, "Synthetic jasmine rice"
        between, prefix = "8x125g, Boil-in-bag, 1 kg", "Boil-in-bag 8x125g, 1 kg"

        def cart_for(quantity, label):
            cart = menu.cart_data({menu.PASTA: quantity} if quantity else {})
            if quantity:
                cart["groups"][0]["items"][0]["product"].update(id=sku, name=name, description=label)
            return cart

        def read(response, quantity=0, label=between):
            facts = self.menu_read(response)
            if "catalog" in facts:
                batch, = facts["catalog"]["result"]
                self.assertEqual(batch["query"], "jasminris")
                batch["products"][0].update(id=sku, name=name, description=label)
            if "cart" in facts:
                facts["cart"] = cart_for(quantity, label)
            return facts

        search = self.shopping("begin_menu", **request)
        candidates = self.shopping("observe_menu_search", **read(search))
        candidate, = candidates["candidates"]
        review = self.shopping("select_menu", choices={candidate["requirement_id"]: sku})
        row, = review["quote"]["items"]
        self.assertEqual(row["required"], {"numerator": 125, "denominator": 1})
        self.assertEqual(row["package"], {"quantity": {"numerator": 1000, "denominator": 1}, "unit": "g", "item_count": 8})
        self.assertEqual((row["package_count"], row["merchandise_ore"]), (1, menu.PASTA_PRICE))
        verify = self.shopping("approve_menu", review_digest=review["review_digest"])
        self.shopping("observe", **read(verify))
        checking = self.shopping("add")
        invalid = self.shopping("observe", code=1, **read(checking, label="Boil-in-bag 8x125g, 900 g"))
        self.assertFalse(invalid["ok"])
        self.assertFalse(self.shopping("status")["dispatch"])
        write = self.shopping("observe", **read(checking, label=prefix))
        self.assertEqual(write["hosted_request"]["arguments"]["operations"], [{"productId": sku, "quantity": 1}])
        reply = self.menu_ack(write, 1, cart=cart_for(1, between))
        verified = self.shopping("observe", **read(reply, 1, prefix))
        self.assertTrue(verified["cart_review"]["matches_review"])
        inverse = self.shopping("observe", **read(self.shopping("remove"), 1, prefix))
        self.assertEqual(inverse["hosted_request"]["arguments"]["operations"], [{"productId": sku, "quantity": -1}])
        restored = self.shopping("observe", **read(self.menu_ack(inverse, 0)))
        self.assertEqual((restored["status"], restored["restoration_amounts_match"]), ("restored", True))

    def test_registered_plan_uses_saved_menu_prices_and_restores_only_its_delta(self):
        plan = self.planning()
        self.bind(plan)
        request = self.save_menu(plan)
        original = (plan.state / "state.json").read_bytes()
        for bad in ({"planning_home": str(self.host.home)}, {"stock_ref": "stale"}):
            rejected = self.shopping("begin_menu", code=1, **{**request, **bad})
            self.assertFalse(rejected["ok"])
        first = self.shopping("begin_menu", **request)
        facts = self.menu_read(first)
        rejected = self.shopping("observe_menu_search", code=1, **{**facts, "addresses": [{"id": 8, "isSelected": True}]})
        self.assertIn("account", rejected["error"])
        candidates = self.shopping("observe_menu_search", **facts)
        row, = candidates["candidates"]
        review = self.shopping("select_menu", choices={row["requirement_id"]: menu.PASTA})
        self.assertEqual(review["quote"]["merchandise_ore"], menu.PASTA_PRICE)
        baseline = self.shopping("approve_menu", review_digest=review["review_digest"])
        self.shopping("observe", **self.menu_read(baseline))
        checking = self.shopping("add")
        fresh = self.menu_read(checking)
        edited = json.loads(original)
        edited["profile"]["household"] = "Different synthetic profile"
        install.write_json(plan.state / "state.json", edited)
        self.assertIn("changed", self.shopping("observe", code=1, **fresh)["error"])
        (plan.state / "state.json").write_bytes(original)
        write = self.shopping("observe", **fresh)
        self.assertEqual(write["hosted_request"]["arguments"]["operations"], [{"productId": menu.PASTA, "quantity": 1}])
        verified = self.shopping("observe", **self.menu_read(self.menu_ack(write, 1), 1))
        self.assertTrue(verified["cart_review"]["matches_review"])
        inverse = self.shopping("observe", **self.menu_read(self.shopping("remove"), 1))
        self.assertEqual(inverse["hosted_request"]["arguments"]["operations"], [{"productId": menu.PASTA, "quantity": -1}])
        restored = self.shopping("observe", **self.menu_read(self.menu_ack(inverse, 0)))
        self.assertEqual((restored["status"], restored["restoration_amounts_match"]), ("restored", True))
        self.assertEqual((plan.state / "state.json").read_bytes(), original)
        self.assertNotIn(b"Synthetic spaghetti", self.host.library_file.read_bytes())

    def test_selected_library_ingredients_round_trip_and_cold_original_receipt(self):
        plan = self.planning()
        key = self.bind(plan)
        request = self.save_menu(plan, include_tomatoes=True)
        page = {"operation": "shopping_list", "action": "get", "response_view": "agent", "limit": 1}
        first_page = plan.command("call", str(uuid.uuid4()), body=page)["result"]
        self.assertEqual(first_page["next_offset"], 1)
        second_page = plan.command("call", str(uuid.uuid4()), body={**page, "offset": first_page["next_offset"]})["result"]
        self.assertIsNone(second_page["next_offset"])
        by_name = {row["item"]: row["id"] for part in (first_page, second_page) for row in part["items"]
                   if row["kind"] == "ingredient"}
        pasta, tomato = by_name["Spagetti"], by_name["Tomater"]
        original = (plan.state / "state.json").read_bytes()
        checkpoint = self.shopping("checkpoint_planning", planning_home=str(plan.home), **self.receipts)
        self.assertEqual(checkpoint["status"], "planning_checkpoint_saved")
        self.operation = str(uuid.uuid4())
        self.shopping("begin_menu", **request, selected_requirement_ids=[tomato, pasta])
        same = self.shopping("begin_menu", **request, selected_requirement_ids=[pasta, tomato])
        self.assertNotIn("hosted_request", same)
        self.shopping("abort")
        self.operation = str(uuid.uuid4())
        selected = {**request, "selected_requirement_ids": [pasta], "preserve_existing": True}
        first = self.shopping("begin_menu", **selected)
        self.assertEqual(first["selected_requirement_ids"], [pasta])
        self.assertFalse(self.shopping("begin_menu", code=1, **{**selected, "selected_requirement_ids": [tomato]})["ok"])
        found = self.shopping("observe_menu_search", **self.menu_read(first))
        self.assertEqual([row["requirement_id"] for row in found["candidates"]], [pasta])
        review = self.shopping("select_menu", choices={pasta: menu.PASTA})
        self.assertEqual(review["quote"]["selected_requirement_ids"], [pasta])
        ready = self.shopping("approve_menu", review_digest=review["review_digest"])
        self.shopping("observe", **self.menu_read(ready))
        write = self.shopping("observe", **self.menu_read(self.shopping("add")))
        self.assertEqual(write["hosted_request"]["arguments"]["operations"], [{"productId": menu.PASTA, "quantity": 1}])
        self.shopping("observe", **self.menu_read(self.menu_ack(write, 1), 1))
        inverse = self.shopping("observe", **self.menu_read(self.shopping("remove"), 1))
        self.assertEqual(inverse["hosted_request"]["arguments"]["operations"], [{"productId": menu.PASTA, "quantity": -1}])
        restored = self.shopping("observe", **self.menu_read(self.menu_ack(inverse, 0)))
        self.assertTrue(restored["restoration_amounts_match"])
        self.assertEqual((plan.state / "state.json").read_bytes(), original)

        # Reopen the exact published file in a new scratch installation without its planning directory.
        known = self.host.library_file.parent / "confirmed.json"
        install.write_json(known, restored["library_checkpoint"])
        plan.home.rename(plan.home.with_name("offline-plan"))
        self.host.install_household()
        self.host.library_command("library-shopping-bind", self.host.FILE, "--registration-file", key,
                                  "--checkpoint-file", known)
        version = self.host.version
        for different in ({**request, "preserve_existing": True},
                          {**selected, "selected_requirement_ids": None},
                          {**selected, "selected_requirement_ids": [tomato]}):
            self.assertFalse(self.shopping("begin_menu", code=1, **different)["ok"])
        historical = self.shopping("begin_menu", **selected)
        self.assertEqual((historical["status"], historical["selected_requirement_ids"]), ("restored", [pasta]))
        self.assertNotIn("hosted_request", historical)
        self.assertEqual(self.host.version, version)

    def delivery_read(self, result, *, checkout=False, preflight=False):
        now = datetime.now(timezone.utc)
        fixture = delivery.HostedOdaDeliveryTest()
        fixture.clock = SimpleNamespace(return_value=now)
        fixture.identifier = self.operation
        with patch.multiple(delivery, DATE=self.day.isoformat(), CUTOFF=self.cutoff):
            facts = (fixture.vipps_observation(result, preflight=preflight) if checkout else fixture.observation(result))
        slot, = facts["slots"]["slots"]
        start = datetime(self.day.year, self.day.month, self.day.day, 4, tzinfo=ZoneInfo("Europe/Oslo"))
        slot.update(openDatetime=start.isoformat(), closeDatetime=(start + timedelta(hours=5)).isoformat())
        facts["plugin_id"] = self.host.PLUGIN
        if checkout:
            months = ("jan", "feb", "mar", "apr", "mai", "jun", "jul", "aug", "sep", "okt", "nov", "des")
            date_label = f"{self.day.day}. {months[self.day.month - 1]}"
            facts["cart"]["deliverySlot"].update(name=f"Hjemlevering mellom kl 04 og 09, {date_label}", expireAt=self.cutoff)
            facts["checkout"]["delivery"] = f"Hjemlevering 04-09, {date_label}"
        return facts

    def test_cold_native_checkout_keeps_original_uncertain_submission_fenced(self):
        owner_key = self.bind()
        order_id = "EXAMPLE-ORDER"
        source = self.shopping("begin_order_eligibility", order_id=order_id, authorized_addresses=delivery.ADDRESS)
        frame = source["hosted_request"]
        when = datetime.now(timezone.utc).isoformat()
        report = self.shopping("observe_order_eligibility", frame_id=frame["frame_id"], plugin_id=self.host.PLUGIN,
                               addresses=delivery.ADDRESS, address_observed_at=when, order_observed_at=when,
                               tracking={"orderNumber": order_id, "status": "paid_and_modifiable"},
                               order={"orderNumber": order_id, "currency": "NOK", "grossAmount": 42,
                                      "deliveryDate": "2030-03-03", "products": []},
                               browser={"url": f"https://oda.com/no/account/orders/{order_id}/", "order_number": order_id,
                                        "browser_id": "cloud", "tab_id": "dedicated", "address_edit_path": "/no/account/delivery/edit/7/",
                                        "total_ore": 4200, "delivery_date": "2030-03-03", "available_changes": ["items"]})
        self.assertEqual((report["eligible_changes"], report["dispatch"]), (["items"], False))
        self.assertNotIn("owner_handoff_ready", report)
        self.operation = str(uuid.uuid4())
        now = datetime.now(ZoneInfo("Europe/Oslo"))
        self.day = now.date() + timedelta(days=2)
        self.cutoff = (now + timedelta(hours=1)).isoformat()
        target = {"slot_ref": f"oda:{self.day}:515", "authorized_addresses": delivery.ADDRESS}
        delivery_read = self.shopping("begin_delivery", **target)
        delivery_review = self.shopping("observe_delivery", **self.delivery_read(delivery_read))
        self.assertEqual(delivery_review["review"]["window"]["price_ore"], 2900)
        self.shopping("abort")

        self.operation = str(uuid.uuid4())
        checkout = {**target, "maximum_payable_ore": 4900}
        review = self.shopping("observe_delivery", **self.delivery_read(self.shopping("begin_vipps_checkout", **checkout),
                                                                        checkout=True))
        self.assertEqual(review["checkout_review"]["payable_ore"], 4900)
        preflight = self.shopping("approve_vipps_checkout", review_digest=review["review_digest"], approved_total_ore=4900)
        old = self.host.version, self.host.library_file.read_bytes()
        frame = self.shopping("observe_delivery", **self.delivery_read(preflight, checkout=True, preflight=True))
        self.assertTrue(frame["dispatch"])
        self.assertEqual(frame["hosted_request"]["native_browser"]["action"], "submit_vipps_checkout")
        known = self.host.library_file.parent / "last-confirmed.json"
        install.write_json(known, frame["library_checkpoint"])
        pending = self.operation
        self.operation = str(uuid.uuid4())
        self.assertFalse(self.shopping("begin_order_eligibility", code=1, order_id=order_id,
                                       authorized_addresses=delivery.ADDRESS)["ok"])
        self.operation = pending
        current = self.host.version, self.host.library_file.read_bytes()
        self.host.version = old[0]
        self.host.library_file.write_bytes(old[1])
        self.assertIn("rolled back", self.shopping("status", code=1)["error"])
        self.host.version = current[0]
        self.host.library_file.write_bytes(current[1])

        # A fresh installation retains only the owner's private registration and
        # the actual latest Library revision. The original fake store reply was lost.
        self.host.install_household()
        with patch.object(self.host, "FILE", "libfile_synthetic_copy"):
            refused, frames = self.host.library_command("library-shopping-bind", self.host.FILE,
                                                        "--registration-file", owner_key, code=1)
            self.assertEqual((refused["ok"], frames), (False, ["read_current_library_file"]))
        owner_key.chmod(0o644)
        refused, frames = self.host.library_command("library-shopping-bind", self.host.FILE,
                                                   "--registration-file", owner_key, code=1)
        self.assertEqual((refused["ok"], frames), (False, []))
        owner_key.chmod(0o600)
        rebound, frames = self.host.library_command("library-shopping-bind", self.host.FILE, "--registration-file", owner_key,
                                                   "--checkpoint-file", known)
        self.assertEqual((rebound["status"], frames), ("library_shopping_bound", ["read_current_library_file"]))
        for result in (self.shopping("status"), self.shopping("begin_vipps_checkout", **checkout)):
            self.assertEqual((result["status"], result["dispatch"]), ("checkout_dispatched", False))
            self.assertNotIn("hosted_request", result)
        self.assertEqual(self.host.version, current[0])
        self.assertFalse(self.host.command("hosted-cart", self.operation, body={"action": "status"}, code=1)["ok"])
        marker = self.host.state / hosted_oda_cart.LIBRARY_BINDING
        marker.unlink()
        tools = self.host.command("tools")
        self.assertNotIn("library_shopping_seed", tools)
        self.assertNotIn("cart_write_command", tools)
        self.assertIn("original", tools["cart_write_unavailable"])


if __name__ == "__main__":
    unittest.main()

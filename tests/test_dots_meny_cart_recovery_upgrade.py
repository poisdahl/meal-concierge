"""A transferred private household may only retire its original singleton cart add."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_cart_retirement as fixtures
import test_dots_meny_library as library_fixture
from clients import dots_meny_library as journal, dots_meny_upgrade as upgrade, dots_session as native
import install
import installed_dots
import service


class RestrictedCartProgramTransferTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.SingletonRetirementTests()
        self.addCleanup(self.case.doCleanups)
        # Start on a v2 file already transferred after setup, then issue the original add on its selected build.
        enroll = library_fixture.NativeLibraryTest.enroll
        def select_before_shopping(initial):
            enrollment = enroll(initial)
            self.pin_file = initial.work / installed_dots.PIN
            first = {"format": 2, "root": str(initial.root), "build": initial.build, "phase": "ready",
                     "release": "release-" + "1" * 32}
            self.original_pin = {**first, "release": "release-" + "2" * 32,
                                 "build": {**initial.build, "source_commit": "6" * 40, "source_sha256": "7" * 64}}
            install.write_json(self.pin_file, first)
            initial.enterContext(patch.object(service, "BUILD_IDENTITY", self.original_pin["build"]))
            upgrade.select_current(initial.root, self.pin_file, first, self.original_pin, {**initial.identity,
                                   "from_commit": first["build"]["source_commit"], "to_commit": "6" * 40})
            return enrollment
        with patch.object(library_fixture.NativeLibraryTest, "enroll", select_before_shopping):
            self.case.setUp()
        self.storage = self.case.case.library
        self.target = {**self.original_pin, "release": "release-" + "3" * 32,
                       "build": {**self.original_pin["build"], "source_commit": "8" * 40, "source_sha256": "9" * 64}}
        self.input = {**self.storage.identity, "from_commit": "6" * 40, "to_commit": "8" * 40,
                      "cart_recovery": {"original_request_id": self.case.original, "operation_id": self.case.operation,
                                        "original_executor_retired": True}}

    def transfer(self, value=None):
        with patch.object(service, "BUILD_IDENTITY", self.target["build"]):
            return upgrade.select_current(self.case.root, self.pin_file, install.bounded_json(self.pin_file),
                                          self.target, self.input if value is None else value)

    def command(self, request, host=None, identifier=None):
        with patch.object(service, "BUILD_IDENTITY", self.target["build"]):
            return self.case.case.execute("library-call", {"command": {"request_id": identifier or str(uuid4()),
                                          "request": request}}, host or self.case.observe)

    def test_only_exact_supervised_archival_unfences_the_registration(self):
        previous = self.case.registered()["checkpoint"]
        result = self.transfer()
        self.assertEqual((result["required_action"], result["dispatch"]), ("cart.accept_current", False))
        self.assertEqual(self.case.registered()["checkpoint"], previous)
        version, frames = self.storage.version, len(self.case.case.frames)
        for request in ({"operation": "checkout", "action": "prepare_native"}, {"operation": "setup", "action": "show"},
                        {**self.case.request, "sole_cart_custody": 1}, {**self.case.request, "no_pending_clicks": False},
                        {**self.case.request, "original_request_id": str(uuid4())},
                        {"operation": "native_cart_policy", "action": "set", "enabled": True,
                         "browser_binding": self.case.shop.binding}):
            with self.subTest(request=request), self.assertRaises((ValueError, native.HouseholdError)):
                self.command(request)
        self.assertEqual((self.storage.version, len(self.case.case.frames)), (version, frames))
        self.case.shop.quantity = 1
        self.assertFalse(self.command(self.case.request)["ok"])
        self.assertIsNotNone(upgrade.active_cart_recovery(self.case.registered()))
        self.case.shop.quantity = 0
        identifier = str(uuid4())
        self.assertTrue(self.command(self.case.request, identifier=identifier)["ok"])
        record = self.case.registered()
        self.assertEqual(record["cart_recovery_ending"]["request_id"], identifier)
        self.assertIsNone(upgrade.active_cart_recovery(record))
        self.assertFalse(self.case.shop.state()["native_cart_writes_enabled"])
        self.assertTrue(self.command({"operation": "setup", "action": "show"})["ok"])
        self.assertEqual(self.case.shop.writes, 0)
        for command, commit in ((self.case.original, "6" * 40), (identifier, "8" * 40)):
            cold = journal.cold_receipt(self.storage.work, self.input["library_file_id"], self.input["registration"], command)
            self.assertEqual(cold["issuing_build"], commit)
        self.assertEqual(cold["evidence"]["historical_dispatch"], "unknown")

    def test_transfer_resumes_only_its_original_published_restriction(self):
        for changes in ({"original_request_id": str(uuid4())}, {"operation_id": "e" * 32},
                        {"original_executor_retired": False}):
            with self.assertRaises((ValueError, native.HouseholdError)):
                self.transfer({**self.input, "cart_recovery": {**self.input["cart_recovery"], **changes}})
        old_pin = install.bounded_json(self.pin_file)
        write = install.write_json
        def fail_pin(path, value):
            if path == self.pin_file:
                raise OSError("interrupted pin publication")
            return write(path, value)
        with patch.object(install, "write_json", side_effect=fail_pin), self.assertRaisesRegex(OSError, "interrupted"):
            self.transfer()
        version = self.storage.version
        self.assertEqual(install.bounded_json(self.pin_file), old_pin)
        with self.assertRaisesRegex(ValueError, "resume the original"):
            self.transfer({k: v for k, v in self.input.items() if k != "cart_recovery"})
        self.assertEqual(self.transfer()["version"], version)
        self.assertEqual(install.bounded_json(self.pin_file), self.target)

    def test_unrelated_history_stops_the_transfer(self):
        self.storage.call({"operation": "setup", "action": "rerun"})
        version = self.storage.version
        with self.assertRaisesRegex(ValueError, "store or configuration changes"):
            self.transfer()
        self.assertEqual((self.storage.version, install.bounded_json(self.pin_file)), (version, self.original_pin))

    def test_the_ordinary_unscoped_reconciliation_has_only_one_possible_cart_dispatch(self):
        request = {"operation": "cart", "action": "reconcile_change"}
        self.case.case.execute("library-call", {"command": {"request_id": str(uuid4()), "request": request}}, self.case.shop.host)
        self.assertEqual(self.transfer()["operation_id"], self.case.operation)

    def test_crash_after_archival_requires_another_fresh_verified_read_before_release(self):
        self.transfer()
        original_publish = native.publish_native_record
        class WorkerStopped(BaseException):
            pass
        def lose_receipt(path, value, maximum=native.MAX_LINE):
            if path.name == "result.json":
                raise WorkerStopped
            original_publish(path, value, maximum)
        with patch.object(native, "publish_native_record", side_effect=lose_receipt), self.assertRaises(WorkerStopped):
            self.command(self.case.request)
        self.assertFalse(self.case.shop.state().get("pending_cart_change"))
        archive = self.case.shop.state()["cart_change_receipts"][self.case.operation]
        with patch.object(service, "BUILD_IDENTITY", self.target["build"]):
            self.case.case.execute("library-finish", {"original_executor_stopped": True}, self.case.observe)
        self.assertEqual(self.case.registered()["phase"], "ready")
        self.assertIsNotNone(upgrade.active_cart_recovery(self.case.registered()))
        self.case.shop.quantity = 1
        self.assertFalse(self.command(self.case.request)["ok"])
        self.case.shop.quantity = 0
        self.assertTrue(self.command(self.case.request)["ok"])
        self.assertIsNone(upgrade.active_cart_recovery(self.case.registered()))
        self.assertEqual(self.case.shop.state()["cart_change_receipts"][self.case.operation], archive)
        self.assertTrue(all(v["effect"] == "read" for v in self.case.case.frames if v["operation"] != "manipulate_cart"))


if __name__ == "__main__":
    unittest.main()

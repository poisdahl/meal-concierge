"""Move one unused, already-registered replacement review without granting a new store stage."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_stopped_checkout_upgrade as prior
from clients import dots_meny_library as journal, dots_meny_upgrade as upgrade, dots_session as native
import install
import service


class RegisteredCheckoutContinuationTests(unittest.TestCase):
    def setUp(self):
        self.case = prior.StoppedCheckoutProgramTransferTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.transfer()
        self.storage = self.case.storage
        self.issuing = self.case.selected
        self.new = {**self.issuing, "release": "release-" + "5" * 32,
                    "build": {**self.issuing["build"], "source_commit": "c" * 40, "source_sha256": "d" * 64}}
        self.review_id = str(uuid4())
        self.value = {**self.storage.identity, "from_commit": self.issuing["build"]["source_commit"],
                      "to_commit": self.new["build"]["source_commit"],
                      "continue_checkout_retry": {**self.case.stop, "review_request_id": self.review_id}}

    def call(self, pin, request, host=None, *, identifier=None, **options):
        command = {"request_id": identifier or str(uuid4()), "request": request}
        with patch.object(service, "BUILD_IDENTITY", pin["build"]):
            return self.case.previous.case.case.execute("library-call", {"command": command, **options}, host or self.case.host)

    def prepare(self, *, expired=False):
        def host(frame):
            response = self.case.host(frame)
            if expired and frame["operation"] == "review_meny_checkout":
                response["result"]["hold_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
            return response
        result = self.call(self.issuing, {"operation": "checkout", "action": "prepare_native"}, host,
                           identifier=self.review_id, retry_stopped_checkout=self.case.stop)
        self.assertIs(result["ok"], not expired, result)
        return result

    def transfer(self, value=None, target=None):
        target = target or self.new
        with patch.object(service, "BUILD_IDENTITY", target["build"]):
            return upgrade.select_current(self.case.shop.root, self.case.pin_file, install.bounded_json(self.case.pin_file),
                                          target, self.value if value is None else value)

    def test_failed_review_keeps_all_issuers_and_recovers_lost_publication_or_each_local_replace(self):
        plain_setup = str(uuid4())
        self.assertTrue(self.call(self.issuing, {"operation": "setup"}, identifier=plain_setup)["ok"])
        slot, selection, delivery_host = self.case.shop.protected_delivery_host()
        selection["selected"] = True
        delivery_read = str(uuid4())
        observed = self.call(self.issuing, {"operation": "delivery", "action": "prepare", "slot_ref": slot}, delivery_host,
                             identifier=delivery_read)
        self.assertEqual(observed["result"]["status"], "delivery_already_selected")
        self.prepare(expired=True)
        old = json.loads(self.storage.winner)
        self.assertEqual((old["phase"], old["permit"], set(old["checkout_retry"])), ("ready", None, {"original", "checkout_id"}))
        files = self.case.marker.read_bytes(), self.case.pin_file.read_bytes()
        replace = journal.library.replace_current
        def lose_response(*args, **options):
            replace(*args, **options)
            raise ValueError("lost publication reply")
        with patch.object(journal.library, "replace_current", side_effect=lose_response), self.assertRaisesRegex(ValueError, "lost publication"):
            self.transfer()
        self.assertEqual((self.case.marker.read_bytes(), self.case.pin_file.read_bytes()), files)
        latest = json.loads(self.storage.winner)
        version = self.storage.version
        self.assertEqual(version, old["version"] + 1)
        for key in ("owner", "file", "registration", "spent", "permit", "checkout_retry", "cart_recovery_ending", "checkpoint"):
            self.assertEqual(latest[key], old[key])
        preserved = latest["program_transfer"].copy()
        step = preserved.pop("checkout_continuation")
        self.assertEqual(preserved, old["program_transfer"])
        self.assertEqual((step["source_version"], step["source_publication"], step["source_checkpoint"]),
                         (old["version"], old["publication"], old["checkpoint"]["sha256"]))
        with self.assertRaises((ValueError, native.HouseholdError)):
            self.call(self.issuing, {"operation": "checkout", "action": "prepare_native"}, retry_stopped_checkout=self.case.stop)
        original_state = self.case.state_file.read_bytes()
        self.case.state_file.write_bytes(self.case.before_stop)
        try:
            with self.assertRaisesRegex(ValueError, "exact private MENY checkout checkpoint"):
                self.transfer()
        finally:
            self.case.state_file.write_bytes(original_state)
        changed = {**self.value["continue_checkout_retry"], "review_request_id": str(uuid4())}
        with self.assertRaisesRegex(ValueError, "resume the exact"):
            self.transfer({**self.value, "continue_checkout_retry": changed})
        write = install.write_json
        for target in (self.case.marker, self.case.pin_file):
            def stop(path, value):
                if path == target:
                    raise OSError("local interruption")
                write(path, value)
            with patch.object(install, "write_json", side_effect=stop), self.assertRaisesRegex(OSError, "local interruption"):
                self.transfer()
        self.assertEqual(self.transfer()["version"], version)
        self.assertEqual(self.transfer()["dispatch"], False)
        self.assertEqual(install.bounded_json(self.case.pin_file), self.new)
        read = str(uuid4())
        self.assertTrue(self.call(self.new, {"operation": "setup", "action": "show"}, identifier=read)["ok"])
        for identifier, issuer, state in (
            (self.case.previous.case.original, self.case.previous.original_pin, "failed"),
            (self.case.archival, self.case.pin, "completed"),
            (self.case.stop["original_request_id"], self.case.pin, "completed"),
            (plain_setup, self.issuing, "completed"), (delivery_read, self.issuing, "completed"),
            (self.review_id, self.issuing, "failed"), (read, self.new, "completed"),
        ):
            result = journal.cold_receipt(self.storage.work, self.value["library_file_id"], self.value["registration"], identifier)
            self.assertEqual((result["issuing_build"], result["command_status"]), (issuer["build"]["source_commit"], state))
        self.assertEqual(self.case.live["merchant_clicks"], 0)

    def test_sealed_matching_review_can_be_refreshed_but_a_later_program_cannot_reset_it(self):
        previous = self.prepare()["result"]
        self.transfer()
        fresh = self.call(self.new, {"operation": "checkout", "action": "prepare_native"}, retry_stopped_checkout=self.case.stop)
        self.assertTrue(fresh["ok"], fresh)
        review = fresh["result"]
        self.assertEqual(review["quote"], previous["quote"])
        self.assertNotEqual(review["checkout_id"], previous["checkout_id"])
        self.assertEqual(json.loads(self.storage.winner)["spent"], self.case.record["spent"])
        with self.assertRaisesRegex(ValueError, "resume the exact"):
            self.transfer({**self.value, "from_commit": self.new["build"]["source_commit"],
                           "to_commit": self.issuing["build"]["source_commit"]}, self.issuing)
        self.assertEqual(self.case.live["merchant_clicks"], 0)

    def test_stale_household_wrong_review_or_actual_replacement_stage_refuse_a_continuation(self):
        prepared = self.prepare()["result"]
        version = self.storage.version
        for key in ("original_request_id", "checkout_id", "merchant_call_id", "review_request_id"):
            request = {**self.value, "continue_checkout_retry": {**self.value["continue_checkout_retry"], key: str(uuid4())}}
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.transfer(request)
        current = self.case.state_file.read_bytes()
        self.case.state_file.write_bytes(self.case.before_stop)
        try:
            with self.assertRaisesRegex(ValueError, "exact private MENY checkout checkpoint"):
                self.transfer()
        finally:
            self.case.state_file.write_bytes(current)
        self.assertEqual((self.storage.version, install.bounded_json(self.case.pin_file)), (version, self.issuing))
        sent = self.call(self.issuing, {**self.case.submit, "checkout_id": prepared["checkout_id"], "review_digest": prepared["review_digest"]})
        self.assertTrue(sent["ok"], sent)
        with self.assertRaisesRegex(ValueError, "unused MENY checkout retry"):
            self.transfer()
        self.assertEqual(self.case.live["merchant_clicks"], 1)

    def test_other_reservation_review_is_distinct_from_the_same_window_readback(self):
        self.prepare(expired=True)
        slot, _, host = self.case.shop.protected_delivery_host()
        actual = self.call(self.issuing, {"operation": "delivery", "action": "prepare", "slot_ref": slot}, host)
        self.assertEqual(actual["result"]["status"], "delivery_review")
        version = self.storage.version
        with self.assertRaisesRegex(ValueError, "another store operation"):
            self.transfer()
        self.assertEqual((self.storage.version, install.bounded_json(self.case.pin_file)), (version, self.issuing))


if __name__ == "__main__":
    unittest.main()

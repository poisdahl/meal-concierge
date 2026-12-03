"""Keep the original checkout stop and the earlier cart recovery across an installed transfer."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_cart_recovery_upgrade as old_cart
import test_dots_session as native_fixture
from clients import dots_meny_cart_retirement, dots_meny_library as journal, dots_meny_upgrade as upgrade, dots_session as native
import install
import service


class StoppedCheckoutProgramTransferTests(unittest.TestCase):
    def setUp(self):
        self.previous = old_cart.RestrictedCartProgramTransferTests()
        self.addCleanup(self.previous.doCleanups)
        self.previous.setUp()
        self.previous.transfer()
        self.archival = str(uuid4())
        self.assertTrue(self.previous.command(self.previous.case.request, identifier=self.archival)["ok"])
        # The singleton's synthetic expiry was five minutes ahead. New frames use the current clock.
        for module in (dots_meny_cart_retirement, native, journal, native_fixture):
            self.enterContext(patch.object(module, "datetime", datetime))
        self.shop = self.previous.case.shop
        self.storage = self.previous.storage
        self.pin = self.previous.target
        self.selected = {**self.pin, "release": "release-" + "4" * 32,
                         "build": {**self.pin["build"], "source_commit": "a" * 40, "source_sha256": "b" * 64}}
        self.state_file = self.shop.root / "state/state.json"
        self.pin_file = self.previous.pin_file
        self.marker = self.shop.root / journal.MARKER

        self.negative_cart = str(uuid4())
        previous_accept = {k: v for k, v in self.previous.case.request.items() if k not in {"sole_cart_custody", "no_pending_clicks"}}
        refused = self.previous.command({**previous_accept, "response_view": "agent"}, self.shop.host, self.negative_cart)
        self.assertFalse(refused["ok"])
        policy = {"operation": "native_cart_policy", "action": "set", "browser_binding": self.shop.binding}
        self.assertTrue(self.previous.command({**policy, "enabled": True})["ok"])
        ensure = {**self.shop.ensure(1), "cart_only": True}
        self.assertTrue(self.previous.command(ensure, self.shop.host)["ok"])
        cart = self.previous.command({"operation": "cart", "action": "get"}, self.shop.host)["result"]
        self.assertTrue(self.previous.command({"operation": "cart", "action": "clear", "cart_digest": cart["cart_digest"]},
                                              self.shop.host)["ok"])
        self.assertTrue(self.previous.command(ensure, self.shop.host)["ok"])
        slot, _, delivery_host = self.shop.protected_delivery_host()
        window = self.previous.command({"operation": "delivery", "action": "prepare", "slot_ref": slot}, delivery_host)
        self.assertTrue(window["ok"], window)
        self.select = {"operation": "delivery", "action": "select", "reservation_approved": True,
                       "review_id": window["result"]["review_id"], "review_digest": window["result"]["review_digest"]}
        self.assertTrue(self.previous.command(self.select, delivery_host)["ok"])
        self.live, self.host = self.shop.native_checkout_host()
        prepared = self.previous.command({"operation": "checkout", "action": "prepare_native"}, self.host)
        self.assertTrue(prepared["ok"], prepared)
        review = prepared["result"]
        self.submit = {"operation": "checkout", "action": "submit_native", "checkout_id": review["checkout_id"],
                       "review_digest": review["review_digest"], "approved_reservation_ore": review["quote"]["reservation_ore"]}
        def timeout(frame):
            if frame["operation"] == "read_meny_checkout_history":
                return native.Input().line(0)
            return self.host(frame)
        self.assertFalse(self.previous.command(self.submit, timeout)["ok"])
        for action, extra in (("reconcile_native", {}), ("review_unknown", {"review_digest": review["review_digest"]}),
                              ("inspect_pending", {"review_digest": review["review_digest"], "observation_tab_id": "observer"})):
            diagnostic = {"operation": "checkout", "action": action, "checkout_id": review["checkout_id"], **extra}
            self.assertFalse(self.previous.command(diagnostic, self.host)["ok"])
        self.before_stop = self.state_file.read_bytes()
        identifier = str(uuid4())
        def stop(frame):
            if frame["effect"] == "merchant_submission":
                return self.shop.native_payment_reply(frame, native.PRE_CLICK_STOP)
            return self.host(frame)
        ended = self.previous.command(self.submit, stop, identifier)
        self.assertEqual(ended["result"]["status"], "checkout_not_submitted")
        self.record = json.loads(self.storage.winner)
        permit = self.record["spent"]["checkout_merchant_submission"]
        self.stop = {"original_request_id": identifier, "checkout_id": review["checkout_id"],
                     "merchant_call_id": permit["call_id"], "original_executor_stopped": True}
        self.value = {**self.storage.identity, "from_commit": self.pin["build"]["source_commit"],
                      "to_commit": self.selected["build"]["source_commit"], "checkout_retry": self.stop}
        self.assertEqual(permit["request_id"], identifier)
        self.assertIs(self.shop.state()["native_cart_writes_enabled"], True)

    def transfer(self, value=None):
        with patch.object(service, "BUILD_IDENTITY", self.selected["build"]):
            return upgrade.select_current(self.shop.root, self.pin_file, install.bounded_json(self.pin_file),
                                          self.selected, self.value if value is None else value)

    def test_same_file_and_older_cart_provenance_survive_lost_transfer_and_pin_reply(self):
        before = self.state_file.read_bytes()
        old_marker = self.marker.read_bytes()
        replace = journal.library.replace_current
        def lose_response(*args, **kwargs):
            replace(*args, **kwargs)
            raise ValueError("lost private completion message")
        with patch.object(journal.library, "replace_current", side_effect=lose_response), self.assertRaisesRegex(ValueError, "lost private"):
            self.transfer()
        moved, version = json.loads(self.storage.winner), self.storage.version
        self.assertEqual((self.marker.read_bytes(), install.bounded_json(self.pin_file)), (old_marker, self.pin))
        for field in ("file", "registration", "owner", "checkpoint", "spent", "permit", "cart_recovery_ending"):
            self.assertEqual(moved[field], self.record[field])
        self.assertEqual(moved["program_transfer"]["cart_recovery"], self.record["program_transfer"]["cart_recovery"])
        with self.assertRaises((ValueError, native.HouseholdError)):
            self.previous.command({"operation": "checkout", "action": "prepare_native"}, self.host)
        for changed in (None, {**self.stop, "checkout_id": str(uuid4())}):
            request = dict(self.value)
            if changed is None:
                del request["checkout_retry"]
            else:
                request["checkout_retry"] = changed
            with self.assertRaisesRegex(ValueError, "resume the original"):
                self.transfer(request)
        write = install.write_json
        for target in (self.marker, self.pin_file):
            def interrupt(path, value):
                if path == target:
                    raise OSError("interrupted local file")
                write(path, value)
            with patch.object(install, "write_json", side_effect=interrupt), self.assertRaisesRegex(OSError, "interrupted"):
                self.transfer()
        self.assertEqual(self.transfer()["version"], version)
        self.assertEqual(self.state_file.read_bytes(), before)
        self.assertEqual(install.bounded_json(self.pin_file), self.selected)
        self.assertEqual(self.live["merchant_clicks"], 0)
        for identifier, commit in ((self.previous.case.original, self.previous.original_pin["build"]["source_commit"]),
                                   (self.archival, self.pin["build"]["source_commit"]),
                                   (self.negative_cart, self.pin["build"]["source_commit"]),
                                   (self.stop["checkout_id"], self.pin["build"]["source_commit"]),
                                   (self.stop["original_request_id"], self.pin["build"]["source_commit"])):
            receipt = journal.cold_receipt(self.storage.work, self.value["library_file_id"], self.value["registration"], identifier)
            self.assertEqual((receipt["issuing_build"], receipt["build_provenance"]), (commit, "registered_command"))
            if identifier == self.negative_cart:
                self.assertEqual(receipt["command_status"], "failed")

    def test_wrong_proof_rolled_back_state_and_conflicting_history_refuse_publication(self):
        version = self.storage.version
        for changes in ({"original_executor_stopped": False}, {"original_request_id": str(uuid4())},
                        {"merchant_call_id": str(uuid4())}, {"checkout_id": self.archival}):
            with self.subTest(changes=changes), self.assertRaises((ValueError, native.HouseholdError)):
                self.transfer({**self.value, "checkout_retry": {**self.stop, **changes}})
        before = self.state_file.read_bytes()
        self.state_file.write_bytes(self.before_stop)
        with self.assertRaisesRegex(ValueError, "exact ready"):
            self.transfer()
        self.state_file.write_bytes(before)
        self.assertEqual((self.storage.version, install.bounded_json(self.pin_file)), (version, self.pin))
        self.assertTrue(self.previous.command({"operation": "setup", "action": "rerun"})["ok"])
        with self.assertRaisesRegex(ValueError, "unrelated original"):
            self.transfer()

    def test_same_window_can_be_renewed_before_the_one_new_checkout_review(self):
        self.transfer()
        original = json.loads(self.storage.winner)["program_transfer"]["checkout_retry"]
        slot, live, host = self.shop.protected_delivery_host()
        def call(request, handler, **extra):
            command = {"request_id": str(uuid4()), "request": request}
            return self.previous.case.case.execute("library-call", {"command": command, **extra}, handler)
        class FollowingDay(datetime):
            @classmethod
            def now(cls, tz=None):
                return super().now(tz) + timedelta(days=1)
        with patch.object(native_fixture, "datetime", FollowingDay):
            other_live, other_host = self.shop.native_checkout_host()
        with patch.object(service, "BUILD_IDENTITY", self.selected["build"]):
            denied = call({"operation": "checkout", "action": "prepare_native"}, other_host,
                          retry_stopped_checkout=self.stop)
            self.assertFalse(denied["ok"], denied)
            self.assertIn("original account, tab, cart, order history, delivery and exact quote", denied["error"])
            self.assertEqual(other_live["merchant_clicks"], 0)
            self.assertIsNone(self.shop.state()["pending_checkout"])
            self.assertEqual(json.loads(self.storage.winner)["spent"], self.record["spent"])
            window = call({"operation": "delivery", "action": "prepare", "slot_ref": slot}, host)["result"]
            result = call({**self.select, "review_id": window["review_id"], "review_digest": window["review_digest"]}, host)
            self.assertEqual(result["result"]["status"], "delivery_selection_observed")
            fresh = call({"operation": "checkout", "action": "prepare_native"}, self.host, retry_stopped_checkout=self.stop)
        self.assertEqual((fresh["result"]["status"], live["writes"]), ("checkout_review", 1))
        current = json.loads(self.storage.winner)
        self.assertEqual((current["checkout_retry"]["original"], current["spent"]), (original, self.record["spent"]))
        self.assertEqual(self.live["merchant_clicks"], 0)


if __name__ == "__main__":
    unittest.main()

"""Recover only the original native cart batch from a private Library journal."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_library as library_fixture
import test_dots_session as native_fixture
from clients import dots_meny_library as witness, dots_session as native


class WorkerStopped(BaseException):
    """Simulate process loss without letting the native command publish an ending."""


class ExpiredPermitClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return super().now(tz) + timedelta(minutes=5)


class NativeCartLibraryRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.library = library_fixture.NativeLibraryTest()
        self.addCleanup(self.library.doCleanups)
        self.library.setUp()
        self.shop = native_fixture.DotsSessionTests()
        self.shop.root = self.library.root
        self.shop.binding = self.library.ctx
        self.shop.quantity = self.shop.writes = 0
        self.frames = []
        self.enterContext(patch.object(native, "emit", side_effect=self.frames.append))
        self.state = self.library.root / "state" / "state.json"
        self.library.call({"operation": "setup", "action": "apply", "keep_current": True})
        self.library.call({"operation": "native_cart_policy", "action": "set", "enabled": True,
                           "browser_binding": self.shop.binding})

    def execute(self, action, value, host):
        reader = type("Reader", (), {})()
        reader.line = lambda deadline: host(self.frames[-1])
        return witness.execute(self.library.root, action, {**self.library.identity, **value}, reader, native)

    def ensure(self, quantity, identifier, host):
        request = {**self.shop.ensure(quantity), "cart_only": True, "response_view": "agent", "view_limit": 3}
        return self.execute("library-call", {"command": {"request_id": identifier, "request": request}}, host)

    def recover(self, identifier, *, host=None):
        pending = self.shop.state()["pending_cart_change"]
        request = {"operation": "cart", "action": "reconcile_change", "operation_id": pending["operation_id"]}
        value = {"original_request_id": identifier, "original_executor_stopped": True,
                 "command": {"request_id": str(uuid4()), "request": request}}
        with patch.object(witness, "datetime", ExpiredPermitClock):
            return self.execute("library-reconcile", value, host or self.shop.host)

    def stop_after_last_ack(self, quantity, identifier):
        states = []
        def host(frame):
            if frame["operation"] == "manipulate_cart":
                states.append(self.state.read_bytes())
            elif self.shop.quantity == quantity:
                raise WorkerStopped()
            return self.shop.host(frame)
        with self.assertRaises(WorkerStopped):
            self.ensure(quantity, identifier, host)
        self.assertEqual(json.loads(self.library.winner)["phase"], "permit")
        return states

    def verify_rollback_is_rejected(self, identifier, old):
        original = self.state.read_bytes()
        counts = self.library.version, len(self.frames), self.shop.writes
        self.state.write_bytes(old)
        try:
            with self.assertRaisesRegex(ValueError, "cart batch"):
                self.recover(identifier)
            self.assertEqual((self.library.version, len(self.frames), self.shop.writes), counts)
        finally:
            self.state.write_bytes(original)

    def test_older_command_with_identical_request_and_ack_cannot_replace_witnessed_batch(self):
        first = []
        def previous(frame):
            if frame["operation"] == "manipulate_cart":
                first.append(self.state.read_bytes())
            return self.shop.host(frame)
        self.assertTrue(self.ensure(1, str(uuid4()), previous)["ok"])
        self.shop.quantity = 0
        original = str(uuid4())
        self.stop_after_last_ack(1, original)
        self.verify_rollback_is_rejected(original, first[0])
        self.assertTrue(self.recover(original)["ok"])
        self.assertFalse(self.shop.state().get("pending_cart_change"))
        self.assertEqual((self.shop.quantity, self.shop.writes), (1, 2))

    def test_earlier_acknowledged_batch_of_the_same_command_cannot_replace_latest_permit(self):
        original = str(uuid4())
        first, _ = self.stop_after_last_ack(3, original)
        self.verify_rollback_is_rejected(original, first)
        self.assertTrue(self.recover(original)["ok"])
        self.assertFalse(self.shop.state().get("pending_cart_change"))
        self.assertEqual((self.shop.quantity, self.shop.writes), (3, 2))

    def test_interrupted_reconciliation_can_continue_from_its_witnessed_pending_batch(self):
        original = str(uuid4())
        self.stop_after_last_ack(1, original)
        def stop_read(frame):
            self.assertEqual(frame["effect"], "read")
            raise WorkerStopped()
        with self.assertRaises(WorkerStopped):
            self.recover(original, host=stop_read)
        interrupted = json.loads(self.library.winner)
        self.assertEqual(interrupted["previous_request_id"], original)
        self.assertTrue(self.recover(interrupted["request_id"])["ok"])
        self.assertFalse(self.shop.state().get("pending_cart_change"))
        self.assertEqual((self.shop.quantity, self.shop.writes), (1, 1))

    def test_new_batch_prepared_before_its_permit_cannot_reuse_an_earlier_ack(self):
        original = str(uuid4())
        publish = witness.Journal.before_frame
        def stop(journal, frame, deadline):
            if frame["effect"] == "cart_write" and self.shop.quantity == 2:
                raise WorkerStopped()
            return publish(journal, frame, deadline)
        with patch.object(witness.Journal, "before_frame", stop), self.assertRaises(WorkerStopped):
            self.ensure(3, original, self.shop.host)
        pending = self.shop.state()["pending_cart_change"]
        state_without_ack = self.shop.state()
        state_without_ack["pending_cart_change"]["dispatch_finished"] = True
        self.verify_rollback_is_rejected(original, json.dumps(state_without_ack).encode())
        self.assertFalse(self.recover(original)["ok"])
        self.assertEqual(self.shop.state()["pending_cart_change"], pending)
        self.assertEqual((self.shop.quantity, self.shop.writes), (2, 1))

    def test_prepared_first_batch_without_a_published_permit_has_no_dispatch_ending(self):
        original = str(uuid4())
        publish = witness.Journal.before_frame
        def stop(journal, frame, deadline):
            if frame["effect"] == "cart_write":
                raise WorkerStopped()
            return publish(journal, frame, deadline)
        with patch.object(witness.Journal, "before_frame", stop), self.assertRaises(WorkerStopped):
            self.ensure(1, original, self.shop.host)
        record = json.loads(self.library.winner)
        self.assertEqual((record["phase"], record["permit"]), ("command", None))
        pending = self.shop.state()["pending_cart_change"]
        self.assertFalse(self.recover(original)["ok"])
        self.assertEqual(self.shop.state()["pending_cart_change"], pending)
        self.assertEqual((self.shop.quantity, self.shop.writes), (0, 0))


if __name__ == "__main__":
    unittest.main()

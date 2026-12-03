"""Recover an exact, interrupted renewal review while retaining its missing ending."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_delivery_renewal as renewal_fixture
from clients import dots, dots_meny_delivery as delivery, dots_meny_library as journal, dots_session as native
from core import _atomic_json


class WorkerStopped(BaseException):
    pass


class RenewalReviewRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.case = renewal_fixture.RenewalTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.root = self.case.shop.root
        self.identifier = str(uuid4())

    def interrupt(self):
        publish = native.publish_native_record
        def stop_at_ending(path, value, maximum=native.MAX_LINE):
            if path.name == "result.json":
                raise WorkerStopped
            return publish(path, value, maximum)
        with patch.object(native, "publish_native_record", side_effect=stop_at_ending), self.assertRaises(WorkerStopped):
            self.case.call(self.case.prepare, identifier=self.identifier)
        review = self.case.shop.state()[delivery.STATE_KEY]
        self.assertEqual((review["status"], review["review_id"]), ("delivery_review", self.identifier))
        return {"operation": "delivery", "review_id": self.identifier, "review_digest": review["review_digest"]}

    def finish(self, stopped):
        return journal.execute(self.root, "library-finish", {**self.case.storage.identity, "original_executor_stopped": stopped},
                               self.case.storage.reader, native)

    def test_only_fresh_sealed_review_can_send_after_the_original_process_stopped(self):
        ids = self.interrupt()
        state = self.case.shop.state()
        count = len(self.case.frames)
        with self.assertRaisesRegex(ValueError, "no verified ending"):
            self.finish(False)
        self.assertEqual(self.finish(True)["result"]["phase"], "ready")
        self.assertEqual((self.case.shop.state(), self.case.clicks, len(self.case.frames)), (state, 0, count))
        item = journal.cold_receipt(self.root, self.case.storage.identity["library_file_id"],
                                    self.case.storage.identity["registration"], self.identifier)
        self.assertEqual(item["command_status"], "incomplete")
        with self.assertRaisesRegex(ValueError, "fresh, successfully sealed"):
            self.case.select(ids)
        self.assertEqual((self.case.clicks, len(self.case.frames)), (0, count))
        fresh = self.case.review()
        self.assertNotEqual(fresh["review_id"], self.identifier)
        self.assertEqual(self.case.select(fresh)["result"]["status"], "delivery_hold_observed")
        self.assertEqual(self.case.clicks, 1)

    def test_mismatched_publication_or_any_other_native_change_prevents_finish(self):
        self.interrupt()
        marker = self.root / "calls" / self.identifier / "delivery-review.json"
        original = marker.read_bytes()
        version = self.case.storage.version
        marker.unlink()
        with self.assertRaisesRegex(ValueError, "no verified ending"):
            self.finish(True)
        marker.write_bytes(dots.encoded({**json.loads(original), "publication": "d" * 64}))
        with self.assertRaisesRegex(ValueError, "no verified ending"):
            self.finish(True)
        marker.write_bytes(original)
        state = self.root / "state" / "state.json"
        before = state.read_bytes()
        for field in ("unrelated", "changed_review", "pending_checkout"):
            value = json.loads(before)
            if field == "changed_review":
                value[delivery.STATE_KEY]["review"]["cart_count"] += 1
            else:
                value[field] = {"unexpected": True}
            _atomic_json(state, value)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.finish(True)
            self.assertEqual((self.case.storage.version, self.case.clicks), (version, 0))
        state.write_bytes(before)
        self.assertEqual(self.finish(True)["result"]["phase"], "ready")


if __name__ == "__main__":
    unittest.main()

"""One positively stopped merchant checkout can earn one new permit under the same private registration."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_library as library_fixture
import test_dots_session as native_fixture
from clients import dots, dots_meny_checkout_retry as retry, dots_meny_library as witness, dots_session as native


class StoppedCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.library = library_fixture.NativeLibraryTest()
        self.addCleanup(self.library.doCleanups)
        self.library.setUp()
        self.shop = native_fixture.DotsSessionTests()
        self.shop.root = self.library.root
        self.shop.binding = self.library.ctx
        self.frames = []
        self.enterContext(patch.object(native, "emit", side_effect=self.frames.append))
        self.library.call({"operation": "setup", "action": "apply", "keep_current": True})
        self.live, self.host = self.shop.native_checkout_host()
        self.prepare = {"operation": "checkout", "action": "prepare_native"}

    def call(self, request, *, identifier=None, options=None, host=None):
        reader = type("Reader", (), {})()
        reader.line = lambda deadline: (host or self.host)(self.frames[-1])
        value = {**self.library.identity, "command": {"request_id": identifier or str(uuid4()), "request": request}}
        return witness.execute(self.library.root, "library-call", {**value, **(options or {})}, reader, native)

    def stop(self, frame):
        if frame["operation"] == "submit_meny_checkout":
            return self.shop.native_payment_reply(frame, frame["stop_before_first_click_result"])
        return self.host(frame)

    def submit(self, review, **kwargs):
        return self.call({"operation": "checkout", "action": "submit_native", "checkout_id": review["checkout_id"],
                          "review_digest": review["review_digest"], "approved_reservation_ore": review["quote"]["reservation_ore"]}, **kwargs)

    def original(self):
        review = self.call(self.prepare)["result"]
        submit_id = str(uuid4())
        ended = self.submit(review, identifier=submit_id, host=self.stop)
        self.assertEqual(ended["result"]["status"], "checkout_not_submitted")
        record = self.record()
        self.assertEqual(record["phase"], "ready")
        self.assertEqual(record["request_id"], submit_id)
        self.assertEqual(self.live["merchant_clicks"], 0)
        ids = {"original_request_id": submit_id, "checkout_id": review["checkout_id"], "merchant_call_id": record["permit"]["call_id"]}
        return {"retry_stopped_checkout": {**ids, "original_executor_stopped": True}}, record

    def record(self):
        return json.loads(self.library.winner)

    def stop_before_review_ending(self, options, identifier):
        publish = native.publish_native_record
        def stop_at_receipt(path, *args):
            if path.name == "result.json":
                raise OSError("stopped before native review receipt")
            return publish(path, *args)
        with patch.object(native, "publish_native_record", side_effect=stop_at_receipt):
            with self.assertRaisesRegex(OSError, "stopped before native review receipt"):
                self.call(self.prepare, options=options, identifier=identifier)

    def finish(self, stopped):
        return witness.execute(self.shop.root, "library-finish", {**self.library.identity, "original_executor_stopped": stopped},
                               self.library.reader, native)

    def test_new_hold_same_terms_one_replacement_and_same_order(self):
        options, original = self.original()
        original_id = original["request_id"]
        ending = self.library.root / "calls" / original_id / "result.json"
        original_bytes = ending.read_bytes()
        with self.assertRaisesRegex(ValueError, "already issued"):
            self.call(self.prepare)
        self.assertEqual(self.call({"operation": "setup", "action": "show"})["ok"], True)
        self.assertIsNone(self.record()["permit"])
        review = self.call(self.prepare, options=options)["result"]
        self.assertNotEqual(review["checkout_id"], options["retry_stopped_checkout"]["checkout_id"])
        self.assertNotEqual(review["hold_expires_at"], json.loads(original_bytes)["result"]["hold_expires_at"])
        self.assertEqual(self.record()["spent"], original["spent"])
        self.assertEqual(self.record()["checkout_retry"]["original"]["permit"], original["permit"])
        result = self.submit(review)
        self.assertEqual(result["result"]["status"], "checkout_pending")
        record = self.record()
        self.assertEqual(record["checkout_retry"]["replacement"], record["spent"][retry.STAGE])
        self.assertNotEqual(record["spent"][retry.STAGE], original["spent"][retry.STAGE])
        checkout = {"operation": "checkout", "checkout_id": review["checkout_id"]}
        self.assertTrue(self.call({**checkout, "action": "request_vipps"})["ok"])
        self.live.update(phase="merchant_confirmed", history=[self.live["order_id"], *self.live["history"]])
        self.assertTrue(self.call({**checkout, "action": "reconcile_native"})["ok"])
        self.assertEqual(self.record()["verified_order"], {"order_id": self.live["order_id"], "checkout_id": review["checkout_id"]})
        self.assertEqual(ending.read_bytes(), original_bytes)
        self.assertEqual((self.live["merchant_clicks"], self.live["phone_clicks"]), (1, 1))

    def test_history_or_price_drift_cannot_publish_a_permit_or_leave_a_payment_guard(self):
        options, original = self.original()
        review = self.call(self.prepare, options=options)["result"]
        self.live["history"] = ["123458", "123456"]
        before = len(self.frames)
        denied = self.submit(review)
        self.assertIs(denied["ok"], False)
        self.assertIn("complete order history", denied["error"])
        self.live.update(reprice=True, history=["123456"])
        denied = self.call(self.prepare, options=options)
        self.assertIs(denied["ok"], False)
        self.assertIn("original account, tab, cart, order history", denied["error"])
        self.assertEqual(self.shop.state()["native_meny_checkout"]["checkout_id"], review["checkout_id"])
        self.assertFalse(any(f["effect"] == "merchant_submission" for f in self.frames[before:]))
        self.assertIsNone(self.shop.state()["pending_checkout"])
        self.assertEqual(self.record()["spent"], original["spent"])
        self.live["reprice"] = False
        review = self.call(self.prepare, options=options)["result"]
        self.assertTrue(self.submit(review, host=self.stop)["ok"])
        version, count = self.library.version, len(self.frames)
        with self.assertRaisesRegex(ValueError, "already issued"):
            self.call(self.prepare, options=options)
        self.assertEqual((self.library.version, len(self.frames)), (version, count))
        self.assertEqual(self.live["merchant_clicks"], 0)

    def test_failed_review_refresh_can_review_again_without_admitting_its_predecessor(self):
        options, original = self.original()
        first = self.call(self.prepare, options=options)["result"]
        def failed_read(frame):
            self.assertEqual(frame["effect"], "read")
            raise OSError("empty synthetic read")
        self.assertIs(self.call(self.prepare, options=options, host=failed_read)["ok"], False)
        after = self.record()
        self.assertEqual(after["checkout_retry"]["previous_review"], first["checkout_id"])
        self.assertEqual(self.shop.state()["native_meny_checkout"]["checkout_id"], first["checkout_id"])
        self.assertNotEqual(after["checkout_retry"]["checkout_id"], first["checkout_id"])
        with self.assertRaisesRegex(ValueError, "already issued"):
            self.submit(first)
        self.assertEqual(self.record()["spent"], original["spent"])
        final = self.call(self.prepare, options=options)["result"]
        self.assertEqual(self.submit(final)["result"]["status"], "checkout_pending")
        self.assertEqual(self.live["merchant_clicks"], 1)

    def test_state_saved_before_review_receipt_can_retire_only_the_exact_unsealed_read(self):
        from core import _atomic_json
        options, original = self.original()
        first = self.call(self.prepare, options=options)["result"]
        interrupted = str(uuid4())
        self.stop_before_review_ending(options, interrupted)
        claim = self.record()
        self.assertEqual((claim["phase"], claim["permit"], claim["spent"]), ("command", None, original["spent"]))
        state_file = self.shop.root / "state" / "state.json"
        exact = state_file.read_bytes()
        draft = self.shop.state()["native_meny_checkout"]
        self.assertEqual((draft["checkout_id"], draft["status"]), (interrupted, "checkout_review"))
        ending = self.shop.root / "calls" / interrupted / "result.json"
        self.assertFalse(ending.exists())
        with self.assertRaisesRegex(ValueError, "no verified ending"):
            self.finish(False)
        for target, key, value in (("state", "unrelated_profile_change", True), ("state", "order_change", {"order_id": "123456"}),
                                   ("review", "tab", "different-tab"), ("review", "review_digest", "f" * 64),
                                   ("review", "hold_expires_at", "2040-05-02T13:57:00+00:00")):
            with self.subTest(changed=key):
                state = json.loads(exact)
                (state if target == "state" else state["native_meny_checkout"])[key] = value
                _atomic_json(state_file, state)
                with self.assertRaises(ValueError):
                    self.finish(True)
                self.assertEqual(self.record(), claim)
        state_file.write_bytes(exact)
        before = len(self.frames)
        self.assertEqual(self.finish(True)["result"]["phase"], "ready")
        retired = self.record()
        self.assertEqual(retired["checkout_retry"]["incomplete_review"], interrupted)
        self.assertEqual(retired["checkout_retry"]["previous_review"], first["checkout_id"])
        self.assertEqual(retired["spent"], original["spent"])
        self.assertFalse(ending.exists())
        with self.assertRaisesRegex(ValueError, "already issued"):
            self.submit(draft)
        self.assertEqual((len(self.frames), self.live["merchant_clicks"]), (before, 0))
        fresh = self.call(self.prepare, options=options)["result"]
        self.assertNotIn("previous_review", self.record()["checkout_retry"])
        self.assertEqual(self.record()["checkout_retry"]["incomplete_review"], interrupted)
        self.assertEqual(self.submit(fresh)["result"]["status"], "checkout_pending")
        self.assertEqual(self.live["merchant_clicks"], 1)

    def test_reprice_and_lost_review_ending_leave_the_original_state_and_allow_a_fresh_read(self):
        options, original = self.original()
        prior = self.call(self.prepare, options=options)["result"]
        state_file = self.shop.root / "state/state.json"
        before = state_file.read_bytes()
        self.live["reprice"] = True
        self.stop_before_review_ending(options, str(uuid4()))
        self.assertEqual(state_file.read_bytes(), before)
        self.assertEqual(self.finish(True)["result"]["phase"], "ready")
        self.assertNotIn("incomplete_review", self.record()["checkout_retry"])
        self.assertEqual(self.record()["spent"], original["spent"])
        with self.assertRaisesRegex(ValueError, "already issued"):
            self.submit(prior)
        self.live["reprice"] = False
        self.assertEqual(self.call(self.prepare, options=options)["result"]["status"], "checkout_review")
        self.assertEqual(self.live["merchant_clicks"], 0)

    def test_partial_or_uncertain_original_is_ineligible(self):
        review = self.call(self.prepare)["result"]
        identifier = str(uuid4())
        def lost(frame):
            if frame["operation"] == "submit_meny_checkout":
                raise OSError("lost synthetic merchant reply")
            return self.host(frame)
        self.assertIs(self.submit(review, identifier=identifier, host=lost)["ok"], False)
        before = self.record()
        options = {"retry_stopped_checkout": {"original_request_id": identifier, "checkout_id": review["checkout_id"],
                   "merchant_call_id": before["permit"]["call_id"], "original_executor_stopped": True}}
        with self.assertRaisesRegex(ValueError, "unresolved store change"):
            self.call(self.prepare, options=options)
        self.assertEqual(self.record(), before)
        self.assertIsNotNone(self.shop.state()["pending_checkout"])

    def test_wrong_original_call_tampered_receipt_or_unstopped_executor_never_claims(self):
        options, original = self.original()
        for key, replacement in (("original_executor_stopped", False), ("merchant_call_id", str(uuid4())),
                                 ("original_request_id", str(uuid4())), ("checkout_id", str(uuid4()))):
            with self.subTest(key=key):
                changed = {"retry_stopped_checkout": {**options["retry_stopped_checkout"], key: replacement}}
                with self.assertRaises(ValueError):
                    self.call(self.prepare, options=changed)
                self.assertEqual(self.record(), original)
        ending = self.library.root / "calls" / original["request_id"] / "result.json"
        outcome = json.loads(ending.read_bytes())
        outcome["native_library_ending"]["publication"] = "0" * 64
        ending.write_bytes(dots.encoded(outcome))
        with self.assertRaisesRegex(ValueError, "latest private MENY checkpoint"):
            self.call(self.prepare, options=options)
        self.assertEqual(self.record(), original)

    def test_same_cas_cannot_issue_two_replacement_frames_after_reply_loss(self):
        options, original = self.original()
        review = self.call(self.prepare, options=options)["result"]
        prior = {}
        original_publish = witness.Journal.publish
        def save_before_permit(journal, phase, **fields):
            if phase == "permit" and "checkout_retry" in fields:
                prior["record"] = copy.deepcopy(journal.record)
            return original_publish(journal, phase, **fields)
        def lose_reply(frame):
            if frame["effect"] == "merchant_submission":
                prior["frame"] = copy.deepcopy(frame)
                raise OSError("lost replacement host reply")
            return self.host(frame)
        with patch.object(witness.Journal, "publish", save_before_permit):
            self.assertIs(self.submit(review, host=lose_reply)["ok"], False)
        spent = self.record()["spent"][retry.STAGE]
        self.assertEqual(spent, {"call_id": prior["frame"]["call_id"], "request_id": prior["frame"]["command_id"]})
        self.assertNotEqual(spent, original["spent"][retry.STAGE])
        before = self.library.version
        stale = witness.Journal(self.library.root, prior["record"])
        with self.assertRaisesRegex(ValueError, "not confirmed"):
            stale.before_frame({**prior["frame"], "call_id": str(uuid4())}, native.time.monotonic() + 20)
        self.assertEqual(self.library.version, before)
        with self.assertRaisesRegex(ValueError, "already issued"):
            self.submit(review)
        with self.assertRaisesRegex(ValueError, "unresolved store change|already issued"):
            self.call(self.prepare, options=options)
        self.assertIsNotNone(self.shop.state()["pending_checkout"])

    def test_committed_but_unacknowledged_replacement_is_never_emitted_again(self):
        options, original = self.original()
        review = self.call(self.prepare, options=options)["result"]
        before = len(self.frames)
        def lose_publication_reply(frame, stdin, stdout):
            response = self.library.exchange(frame, stdin, stdout)
            if frame["kind"] == "replace_library_file" and self.record()["phase"] == "permit":
                raise OSError("lost Library CAS reply after commit")
            return response
        with patch.object(witness.library, "exchange", side_effect=lose_publication_reply):
            self.assertIs(self.submit(review)["ok"], False)
        after = self.record()
        self.assertEqual(after["phase"], "ready")
        self.assertEqual(after["checkout_retry"]["replacement"], after["spent"][retry.STAGE])
        self.assertNotEqual(after["spent"][retry.STAGE], original["spent"][retry.STAGE])
        self.assertFalse(any(f["effect"] == "merchant_submission" for f in self.frames[before:]))
        with self.assertRaisesRegex(ValueError, "already issued"):
            self.submit(review)
        with self.assertRaisesRegex(ValueError, "unresolved store change|already issued"):
            self.call(self.prepare, options=options)


if __name__ == "__main__":
    unittest.main()

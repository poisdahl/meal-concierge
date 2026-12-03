"""The witnessed ordinary cart frame has one short click window after private storage."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_library_cart_recovery as recovery_fixture
import test_dots_session as store_fixture
from clients import dots, dots_meny_library as library, dots_session as native


class WitnessedCartTimingTests(unittest.TestCase):
    def setUp(self):
        self.case = recovery_fixture.NativeCartLibraryRecoveryTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.elapsed = 0.0
        instant, steady = datetime.now(timezone.utc), time.monotonic()
        case = self
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return (instant + timedelta(seconds=case.elapsed)).astimezone(tz)
        self.enterContext(patch.object(native, "datetime", Clock))
        self.enterContext(patch.object(library, "datetime", Clock))
        self.enterContext(patch.object(store_fixture, "datetime", Clock))
        self.enterContext(patch.object(time, "monotonic", lambda: steady + self.elapsed))
        self.enterContext(patch.object(time, "sleep", self.advance))
        self.cost = {"command": 42, "permit": 55.352}
        replace = library.library.replace_current
        def slow_storage(*args):
            self.advance(self.cost.get(json.loads(args[3])["phase"], 0))
            return replace(*args)
        self.enterContext(patch.object(library.library, "replace_current", slow_storage))
        self.identifier = str(uuid4())

    def advance(self, seconds):
        self.elapsed += seconds

    def ending(self):
        path, = (self.case.shop.root / "state" / "native-cart-dispatch").glob("*/ack.json")
        return json.loads(path.read_bytes())

    def test_slow_confirmed_storage_preserves_the_whole_click_window_and_exact_witnessed_bytes(self):
        def store(frame):
            if frame["effect"] == "cart_write":
                permit = json.loads(self.case.library.winner)["permit"]
                self.assertEqual(permit["frame_sha256"], dots.digest(dots.encoded(frame)))
                for field in ("click_not_before", "storage_prepared_at", "expires_at"):
                    self.assertEqual(frame[field], permit[field])
                opened, last = dots.timestamp(frame["click_not_before"]), dots.timestamp(frame["expires_at"])
                self.assertEqual(frame["storage_prepared_at"], frame["emitted_at"])
                self.assertEqual((last - opened).total_seconds(), 60)
                self.assertEqual(native.datetime.now(timezone.utc), opened)
                self.advance(12)
            return self.case.shop.host(frame)
        result = self.case.ensure(1, self.identifier, store)
        self.assertTrue(result["ok"], result)
        frame, = (frame for frame in self.case.frames if frame["effect"] == "cart_write")
        ending = self.ending()
        self.assertEqual(ending["call_id"], frame["call_id"])
        self.assertAlmostEqual((dots.timestamp(ending["storage_confirmed_at"]) -
                                dots.timestamp(frame["storage_prepared_at"])).total_seconds(), 55.352)
        self.assertEqual(ending["handoff_at"], frame["click_not_before"])
        self.assertGreater(dots.timestamp(ending["observed_at"]), dots.timestamp(ending["handoff_at"]))
        self.assertEqual((self.case.shop.writes, self.case.shop.quantity), (1, 1))

    def test_tighter_core_deadline_withdraws_the_original_before_any_click(self):
        exchange = native.NativeHost.exchange
        def bounded(host, operation, arguments, **kwargs):
            if operation == "manipulate_cart":
                kwargs["deadline"] = min(kwargs["deadline"], time.monotonic() + 60)
            return exchange(host, operation, arguments, **kwargs)
        with patch.object(native.NativeHost, "exchange", bounded):
            result = self.case.ensure(1, self.identifier, self.case.shop.host)
        self.assertEqual(result["result"]["status"], "not_dispatched")
        self.assertFalse(any(frame["effect"] == "cart_write" for frame in self.case.frames))
        state = self.case.shop.state()
        self.assertFalse(state.get("pending_cart_change"))
        self.assertEqual(self.case.shop.writes, 0)
        ending = self.ending()
        self.assertEqual((ending["command_id"], ending["outcome"]), (self.identifier, "runner_withdrew_before_emit"))
        self.assertNotIn("observed_at", ending)
        self.assertNotIn("handoff_at", ending)
        checkpoint = library.open_snapshot(json.loads(self.case.library.winner)["checkpoint"])
        batch, = checkpoint["cart_dispatch"].values()
        self.assertEqual(batch["ack.json"], ending)
        self.assertEqual(ending["frame_sha256"], batch["frame.json"]["frame_sha256"])

    def test_storage_finishing_after_open_cannot_extend_its_precommitted_expiry(self):
        self.cost["command"] = 20
        def store(frame):
            if frame["effect"] == "cart_write":
                current = native.datetime.now(timezone.utc)
                self.assertGreater(current, dots.timestamp(frame["click_not_before"]))
                self.assertAlmostEqual((dots.timestamp(frame["expires_at"]) - current).total_seconds(), 44.648)
            return self.case.shop.host(frame)
        self.assertTrue(self.case.ensure(1, self.identifier, store)["ok"])
        self.assertEqual(self.case.shop.writes, 1)

    def test_stopped_worker_recovers_only_its_positive_unemitted_ending_after_storage_overrun(self):
        self.cost["permit"] = 245
        publish = native.publish_native_record
        def stop_after_withdrawal(path, value, *args):
            publish(path, value, *args)
            if value.get("outcome") == "runner_withdrew_before_emit":
                raise recovery_fixture.WorkerStopped()
        with patch.object(native, "publish_native_record", stop_after_withdrawal), self.assertRaises(recovery_fixture.WorkerStopped):
            self.case.ensure(1, self.identifier, self.case.shop.host)
        ending = self.ending()
        self.assertFalse(any(frame["effect"] == "cart_write" for frame in self.case.frames))
        pending = self.case.shop.state()["pending_cart_change"]
        state = self.case.shop.root / "state"
        config = self.case.shop.state()["native_config_sha256"]
        self.assertEqual(native.cart_dispatch_status(state, config, pending), "runner_withdrew_before_emit")
        self.assertGreater(dots.timestamp(ending["withdrawn_at"]), dots.timestamp(json.loads(self.case.library.winner)["permit"]["expires_at"]))
        result = self.case.recover(self.identifier)
        self.assertEqual(result["result"]["status"], "not_dispatched")
        self.assertEqual((self.case.shop.quantity, self.case.shop.writes), (0, 0))

    def test_expired_host_reply_cannot_become_a_runner_withdrawal(self):
        def late(frame):
            if frame["effect"] == "cart_write":
                self.advance(61)
                return self.case.shop.native_payment_reply(frame, native.PRE_CLICK_STOP)
            return self.case.shop.host(frame)
        result = self.case.ensure(1, self.identifier, late)
        self.assertFalse(result["ok"], result)
        self.assertEqual(sum(frame["effect"] == "cart_write" for frame in self.case.frames), 1)
        state = self.case.shop.state()
        self.assertTrue(state["pending_cart_change"])
        self.assertEqual(native.cart_dispatch_status(self.case.shop.root / "state", state["native_config_sha256"],
                                                    state["pending_cart_change"]), "frame_prepared")


if __name__ == "__main__":
    unittest.main()

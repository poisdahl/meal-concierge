"""Exercise same-window renewal through the native command and exact private Library CAS."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_library as storage_fixture
import test_dots_session as native_fixture
from clients import dots, dots_meny_delivery as delivery, dots_meny_library as witness, dots_session as native


class RenewalTests(unittest.TestCase):
    def setUp(self):
        self.storage = storage_fixture.NativeLibraryTest()
        self.addCleanup(self.storage.doCleanups)
        self.storage.setUp()
        self.shop = native_fixture.DotsSessionTests()
        self.shop.root, self.shop.binding = self.storage.root, self.storage.ctx
        self.shop.quantity = 1
        self.shop.writes = 0
        self.slot, self.store, self.ordinary = self.shop.protected_delivery_host()
        self.store["selected"] = True
        self.frames, self.clicks = [], 0
        self.offset = timedelta()
        self.keep_changes, self.hold_changes = {}, {}
        self.stop, self.lose_reply = False, False
        self.hold = {"status": "active", "remaining_seconds": 2400}
        self.enterContext(patch.object(native, "emit", side_effect=self.frames.append))
        outer = self
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + outer.offset
        self.clock = Clock
        self.enterContext(patch.object(native, "datetime", Clock))
        self.enterContext(patch.object(delivery, "datetime", Clock))
        self.enterContext(patch.object(witness, "datetime", Clock))
        self.storage.call({"operation": "setup", "action": "apply", "keep_current": True})
        _, checkout_host = self.shop.native_checkout_host()
        previous = self.call({"operation": "checkout", "action": "prepare_native"}, checkout_host)
        self.assertTrue(previous["ok"], previous)
        self.old_expiry = previous["result"]["hold_expires_at"]
        self.offset = timedelta(minutes=7)
        self.prepare = {"operation": "delivery", "action": "prepare", "slot_ref": self.slot, "renew_selected": True}

    def call(self, request, host=None, identifier=None):
        reader = type("Reader", (), {})()
        def reply(deadline):
            result = (host or self.host)(self.frames[-1])
            result["observed_at"] = self.clock.now(timezone.utc).isoformat()
            return result
        reader.line = reply
        value = {**self.storage.identity, "command": {"request_id": identifier or str(uuid4()), "request": request}}
        return witness.execute(self.shop.root, "library-call", value, reader, native)

    def host(self, frame):
        op, args = frame["operation"], frame["arguments"]
        common = {"source_url": "https://meny.no/varer", "authenticated": True, "ordinary_cart": True,
                  "account_sha256": self.shop.binding["account_sha256"], "address_sha256": "c" * 64}
        if op == "read_meny_delivery_renewal":
            result = {**common, "dialog_count": 1, "selected_slot_ref": self.slot, "selected_calendar_label": args["calendar_label"],
                      "selected_count": 1, "keep_controls": [{"label": args["keep_label"], "enabled": True, "unobscured": True}],
                      "confirm_count": 0, "hold_expires_at": None, **self.keep_changes}
        elif op == "renew_delivery_window":
            record = json.loads(self.storage.winner)
            self.assertEqual(record["phase"], "permit")
            self.assertEqual(record["permit"]["operation"], op)
            self.assertEqual(record["permit"]["frame_sha256"], dots.digest(dots.encoded(frame)))
            self.assertEqual(frame["effect"], "delivery_selection")
            self.assertEqual((args["allowed_clicks"], args["original_selected"], args["previous_hold_expires_at"]), (1, self.slot, self.old_expiry))
            self.assertEqual(self.shop.state()[delivery.STATE_KEY]["call_id"], frame["call_id"])
            if self.stop:
                result = frame["stop_before_first_click_result"]
            else:
                self.clicks += 1
                if self.lose_reply:
                    raise OSError("lost synthetic keep acknowledgement")
                result = {"dispatched": True}
        elif op == "read_meny_delivery_hold":
            self.assertEqual(frame["effect"], "read")
            result = {**common, "slot_ref": self.slot, "hold": self.hold, **self.hold_changes}
        else:
            self.assertNotEqual(op, "select_delivery_window")
            return self.ordinary(frame)
        return self.shop.native_payment_reply(frame, result)

    def review(self):
        result = self.call(self.prepare)
        self.assertTrue(result["ok"], result)
        return {**{k: result["result"][k] for k in ("review_id", "review_digest")}, "operation": "delivery"}

    def select(self, reference):
        return self.call({**reference, "action": "select", "reservation_approved": True})

    def test_one_keep_control_and_a_new_countdown_before_independent_readback(self):
        ordinary = {k: v for k, v in self.prepare.items() if k != "renew_selected"}
        self.assertEqual(self.call(ordinary)["result"]["status"], "delivery_already_selected")
        ids = self.review()
        result = self.select(ids)
        self.assertTrue(result["ok"], result)
        ending = result["result"]
        self.assertEqual(ending["status"], "delivery_hold_observed")
        self.assertEqual(ending["original_dispatch_outcome"], "host_acknowledged")
        self.assertEqual(dots.timestamp(ending["hold_expires_at"]) - dots.timestamp(ending["hold_observed_at"]), timedelta(seconds=2400))
        operations = [f["operation"] for f in self.frames]
        start = operations.index("renew_delivery_window")
        self.assertEqual(operations[start + 1:], ["read_meny_delivery_hold", "get_delivery_slots", "delivery_context", "get_cart"])
        self.assertEqual(self.clicks, 1)
        self.assertFalse(self.select(ids)["ok"])
        self.assertFalse(self.call(self.prepare)["ok"])
        self.assertEqual(self.call({**ids, "action": "reconcile"})["result"]["observation_scope"], "historical")
        self.assertEqual(self.clicks, 1)

    def test_other_cart_or_address_cannot_borrow_a_prior_hold_as_its_expired_baseline(self):
        from types import SimpleNamespace
        from core import HouseholdError
        ids = self.review()
        self.assertTrue(self.select(ids)["ok"])
        generic_state = {delivery.STATE_KEY: self.shop.state()[delivery.STATE_KEY]}
        previous = generic_state[delivery.STATE_KEY]
        def exchange(operation, arguments, **unused):
            frame = {"operation": operation, "arguments": arguments, "call_id": str(uuid4()), "effect": "read"}
            return self.host(frame)["result"], self.clock.now(timezone.utc)
        host = SimpleNamespace(config={"browser_binding": self.shop.binding}, exchange=exchange)
        for key in ("address_sha256", "goods_sha256"):
            with self.subTest(changed=key):
                binding = {**previous["binding"], key: "d" * 64}
                self.keep_changes = {"address_sha256": binding["address_sha256"], "hold_expires_at": self.old_expiry}
                self.offset = timedelta(minutes=10)
                with self.assertRaisesRegex(HouseholdError, "still active"):
                    delivery.renewal_review(host, generic_state, previous["review"], binding)
                self.offset = timedelta(hours=2)
                self.keep_changes["hold_expires_at"] = None
                with self.assertRaisesRegex(HouseholdError, "actual expiry"):
                    delivery.renewal_review(host, generic_state, previous["review"], binding)
                self.keep_changes["hold_expires_at"] = self.clock.now(timezone.utc).isoformat()
                self.assertIn("renewal", delivery.renewal_review(host, generic_state, previous["review"], binding))
        self.assertEqual(self.clicks, 1)

    def archive_missing_selection(self, alternate):
        ids = self.review()
        self.lose_reply = True
        self.assertFalse(self.select(ids)["ok"])
        self.offset += timedelta(minutes=2)
        self.store["selected"] = False
        current = self.slot.replace("09:00/12:00", "13:00/16:00") if alternate else None
        self.hold = {"status": "not_shown"}
        self.hold_changes = {"address_sha256": "d" * 64, "slot_ref": current}
        def changed(frame):
            result = self.host(frame)
            operation = frame["operation"]
            if operation == "read_meny_delivery_hold":
                self.assertIs(frame["arguments"]["observe_current_selection"], True)
            if operation == "delivery_context":
                result["result"]["address_sha256"] = "d" * 64
            if not alternate:
                return result
            if operation == "get_delivery_slots":
                first = result["result"]["slots"][0]
                label = first["display"].replace("09:00", "13:00").replace("12:00", "16:00")
                result["result"]["slots"].append({**first, "slot_id": label, "display": label, "start": "13:00", "end": "16:00", "selected": True})
            if operation in {"delivery_context", "get_cart"}:
                from meny import MENY_MONTH_NAMES, MENY_WEEKDAY_NAMES
                day = datetime.fromisoformat(current[5:15])
                display = f"{MENY_WEEKDAY_NAMES[day.weekday()]} {day.day}. {MENY_MONTH_NAMES[day.month - 1]} kl. 13:00-16:00"
                if operation == "delivery_context":
                    result["result"]["delivery"] = display
                else:
                    result["result"].update(delivery_count=1, delivery={"display": display})
            return result
        request = {**ids, "action": "accept_current", "owner_accepted_unknown": True, "original_executor_stopped": True}
        self.hold_changes["address_sha256"] = "e" * 64
        self.assertFalse(self.call(request, changed)["ok"])
        self.hold_changes["address_sha256"] = "d" * 64
        self.hold = {"status": "active", "remaining_seconds": 2400}
        self.assertFalse(self.call(request, changed)["ok"])
        self.hold = {"status": "not_shown"}
        before = len(self.frames)
        result = self.call(request, changed)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"]["status"], "delivery_archived_unknown")
        self.assertEqual(result["result"]["original_dispatch_outcome"], "unknown")
        self.assertIs(result["result"]["observed_address_changed"], True)
        self.assertEqual(result["result"]["observed_current_slot_ref"], current)
        self.assertEqual([f["operation"] for f in self.frames[before:]],
                         ["verify_observation_context", "read_meny_delivery_hold", "get_delivery_slots", "delivery_context", "get_cart", "verify_observation_context"])
        self.assertEqual(self.clicks, 1)

    def test_owner_accepts_unknown_only_after_independently_matching_no_selection_and_new_address(self):
        self.archive_missing_selection(False)

    def test_owner_accepts_unknown_only_after_independently_matching_another_selection_and_new_address(self):
        self.archive_missing_selection(True)

    def test_ambiguous_control_changed_hold_and_other_account_cannot_dispatch(self):
        for change in ({"confirm_count": 1}, {"selected_count": 2}, {"keep_controls": []},
                       {"keep_controls": [{"label": "Behold annen levering", "enabled": True, "unobscured": True}]},
                       {"hold_expires_at": (self.clock.now(timezone.utc) + timedelta(minutes=5)).isoformat()},
                       {"account_sha256": "d" * 64}, {"source_url": "https://example.invalid/varer"}):
            with self.subTest(change=change):
                self.keep_changes = change
                self.assertFalse(self.call(self.prepare)["ok"])
        self.keep_changes = {}
        ids = self.review()
        self.keep_changes = {"confirm_count": 1}
        self.assertFalse(self.select(ids)["ok"])
        self.assertFalse(any(f["operation"] == "renew_delivery_window" for f in self.frames))

    def test_lost_ack_without_a_timer_stays_pending_until_explicit_current_expiry(self):
        ids = self.review()
        self.lose_reply = True
        self.assertFalse(self.select(ids)["ok"])
        self.assertEqual(self.clicks, 1)
        self.offset += timedelta(minutes=2)
        self.hold = {"status": "not_shown"}
        self.assertFalse(self.call({**ids, "action": "reconcile"})["ok"])
        self.assertFalse(self.call(self.prepare)["ok"])
        self.assertIn(self.shop.state()[delivery.STATE_KEY]["status"], delivery.PENDING)
        original_click = dots.timestamp(self.shop.state()[delivery.STATE_KEY]["dispatch_emitted_at"])
        self.hold = {"status": "expired", "expires_at": (original_click - timedelta(seconds=30)).isoformat()}
        self.hold_changes = {"slot_ref": "meny:2001-01-01T09:00/12:00"}
        self.assertFalse(self.call({**ids, "action": "reconcile"})["ok"])
        self.hold_changes = {}
        ended = self.call({**ids, "action": "reconcile"})["result"]
        self.assertEqual((ended["status"], ended["original_dispatch_outcome"]), ("delivery_hold_expired_observed", "unknown"))
        self.assertNotIn(self.shop.state()[delivery.STATE_KEY]["status"], delivery.PENDING)
        self.assertFalse(self.call(self.prepare)["ok"])
        cart = self.call({"operation": "cart", "action": "get"})["result"]
        self.assertTrue(self.call({"operation": "native_cart_policy", "action": "set", "enabled": True, "browser_binding": self.shop.binding})["ok"])
        cleared = self.call({"operation": "cart", "action": "clear", "cart_digest": cart["cart_digest"]})
        self.assertTrue(cleared["ok"], cleared)
        self.assertEqual(self.shop.quantity, 0)
        self.assertEqual(self.call({"operation": "cart", "action": "get"})["result"]["count"], 0)
        self.assertEqual(self.clicks, 1)

    def test_explicit_preexisting_expiry_after_ack_does_not_enable_a_second_keep(self):
        ids = self.review()
        self.hold = {"status": "expired", "expires_at": (self.clock.now(timezone.utc) - timedelta(seconds=20)).isoformat()}
        result = self.select(ids)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"]["status"], "delivery_hold_expired_observed")
        self.assertFalse(self.call(self.prepare)["ok"])
        self.assertEqual(self.clicks, 1)

    def test_private_timer_survives_worker_loss_before_independent_picker_and_cannot_mask_a_contradiction(self):
        ids = self.review()
        submit = str(uuid4())
        state_file = self.shop.root / "state" / "state.json"
        before_hold = None
        def crash(frame):
            nonlocal before_hold
            if frame["operation"] == "read_meny_delivery_hold":
                before_hold = state_file.read_bytes()
            if self.clicks and frame["operation"] == "get_delivery_slots":
                proof = json.loads(self.storage.winner)["delivery_hold_evidence"]
                self.assertEqual(proof["call_id"], self.shop.state()[delivery.STATE_KEY]["call_id"])
                raise KeyboardInterrupt("worker stopped after private hold publication")
            return self.host(frame)
        with self.assertRaises(KeyboardInterrupt):
            self.call({**ids, "action": "select", "reservation_approved": True}, crash, submit)
        self.assertEqual(self.clicks, 1)
        self.assertTrue(before_hold)
        self.offset += timedelta(minutes=2)
        self.hold = {"status": "not_shown"}
        def recover(identifier):
            reader = type("Reader", (), {})()
            def reply(deadline):
                result = self.host(self.frames[-1])
                result["observed_at"] = self.clock.now(timezone.utc).isoformat()
                return result
            reader.line = reply
            value = {**self.storage.identity, "command": {"request_id": str(uuid4()), "request": {**ids, "action": "reconcile"}},
                     "original_executor_stopped": True, "original_request_id": identifier}
            return witness.execute(self.shop.root, "library-reconcile", value, reader, native)
        changed = self.shop.state()
        changed[delivery.STATE_KEY]["renewal_hold_observation"]["expires_at"] = self.old_expiry
        from core import _atomic_json
        _atomic_json(state_file, changed)
        with self.assertRaisesRegex(ValueError, "hold observation differs"):
            recover(submit)
        state_file.write_bytes(before_hold)
        self.hold_changes = {"address_sha256": "d" * 64}
        self.assertFalse(recover(submit)["ok"])
        self.hold_changes = {}
        result = self.call({**ids, "action": "reconcile"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"]["status"], "delivery_hold_observed")
        self.assertEqual(result["result"]["hold_observation_scope"], "previous_read")
        self.assertEqual(self.shop.state()[delivery.STATE_KEY]["renewal_hold_observation"], json.loads(self.storage.winner)["delivery_hold_evidence"])
        self.assertEqual(self.clicks, 1)

    def test_positive_pre_click_stop_and_unknown_timer_are_distinct(self):
        ids = self.review()
        self.stop = True
        result = self.select(ids)["result"]
        self.assertEqual((result["status"], result["original_dispatch_outcome"]), ("delivery_selection_not_dispatched", "host_stopped_before_first_click"))
        self.assertEqual(self.clicks, 0)
        self.assertFalse(self.select(ids)["ok"])
        historical = self.call({**ids, "action": "reconcile"})["result"]
        self.assertEqual((historical["status"], historical["observation_scope"]), ("delivery_selection_not_dispatched", "historical"))
        identifier = json.loads(self.storage.winner)["request_id"]
        receipt = witness.cold_receipt(self.storage.work, self.storage.identity["library_file_id"],
                                       self.storage.identity["registration"], identifier)
        self.assertEqual(receipt["evidence"]["original_dispatch_outcome"], "host_stopped_before_first_click")
        self.assertFalse(receipt["dispatch"])
        self.assertFalse(any(f["operation"] == "read_meny_delivery_hold" for f in self.frames))

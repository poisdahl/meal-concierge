"""Recover the original local edit draft without replaying its creation or any store action."""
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
from clients import dots_meny_edit as edit, dots_meny_library as witness, dots_session as native
from core import HouseholdError, _atomic_json


class StoppedEditDraftTests(unittest.TestCase):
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
        self.edit_id = str(uuid4())

    def call(self, request, host, identifier=None):
        command = {"request_id": identifier or str(uuid4()), "request": request}
        reader = type("Reader", (), {})()
        reader.line = lambda deadline: host(self.frames[-1])
        result = witness.execute(self.shop.root, "library-call", {**self.library.identity, "command": command}, reader, native)
        self.assertTrue(result["ok"], result)
        return result["result"]

    def interrupt_after_draft(self, kind):
        begin, edit_live, edit_host = self.shop.meny_edit_host(kind)
        purchase_live, purchase_host = self.shop.native_checkout_host()
        purchase_live.update(order_id=begin["order_id"], history=[])
        prepared = self.call({"operation": "checkout", "action": "prepare_native"}, purchase_host)
        checkout = {"operation": "checkout", "checkout_id": prepared["checkout_id"]}
        quote = prepared["quote"]
        self.call({**checkout, "action": "submit_native", "review_digest": prepared["review_digest"],
                   "approved_reservation_ore": quote["reservation_ore"]}, purchase_host)
        self.call({**checkout, "action": "request_vipps"}, purchase_host)
        purchase_live.update(phase="merchant_confirmed", history=[begin["order_id"]])
        self.assertEqual(self.call({**checkout, "action": "reconcile_native"}, purchase_host)["status"], "checkout_confirmed")
        self.shop.quantity = 0
        edit_live["cutoff"] = (datetime.fromisoformat(quote["delivery"]["start_at"]) - timedelta(hours=1)).isoformat()
        edit_live["original"].update(address_sha256=quote["address_sha256"], slot_ref=quote["delivery"]["slot_ref"],
                                     delivery_display=purchase_live["display"], reservation_ore=quote["reservation_ore"],
                                     items=[{"identity": key, "quantity": line["quantity"]} for key, line in quote["items"].items()])
        publish = native.publish_native_record
        def stop_before_ending(path, value, maximum=native.MAX_LINE):
            if path.name == "result.json":
                raise RuntimeError("stopped after saving the draft")
            return publish(path, value, maximum)
        with patch.object(native, "publish_native_record", side_effect=stop_before_ending):
            with self.assertRaisesRegex(RuntimeError, "stopped after saving"):
                self.call(begin, edit_host, self.edit_id)
        self.assertEqual(self.shop.state()[edit.STATE_KEY]["status"], "edit_draft")
        self.assertIsNone(json.loads(self.library.winner)["permit"])
        return begin, edit_host, edit_live["original"]

    def finish(self, stopped):
        return witness.execute(self.shop.root, "library-finish",
                               {**self.library.identity, "original_executor_stopped": stopped}, self.library.reader, native)

    def test_incomplete_begin_keeps_native_guard_until_exact_receipt_allows_discard_and_cancel(self):
        begin, host, original = self.interrupt_after_draft("addition")
        original_state = self.shop.state()
        count = len(self.frames)
        with self.assertRaisesRegex(ValueError, "no verified ending"):
            self.finish(False)
        self.assertEqual(self.finish(True)["result"]["phase"], "ready")
        self.assertEqual((self.shop.state(), len(self.frames)), (original_state, count))
        receipt = witness.cold_receipt(self.shop.root, self.library.identity["library_file_id"],
                                       self.library.identity["registration"], self.edit_id)
        self.assertEqual((receipt["command_status"], receipt["dispatch"]), ("incomplete", False))
        order = {"operation": "orders", "order_id": begin["order_id"]}
        def order_receipt(frame):
            reply = self.shop.canonical_order_layout_host(frame)
            reply["result"].update(delivery_display=original["delivery_display"], item_heading="Bestilte varer (1)",
                                   item_count=1, products=[{"name": item["identity"], "quantity": item["quantity"]}
                                                           for item in original["items"]],
                                   amounts={"Sum varer": "20,00 kr", "Reservert beløp": "69,00 kr"})
            return reply
        cancellation = self.shop.native_meny_cancellation_host(eventual="Bestillingen er kansellert", order_reader=order_receipt)
        with self.assertRaisesRegex(HouseholdError, "resolve the original MENY cart, delivery, checkout or edit"):
            self.call({**order, "action": "cancel_prepare"}, cancellation)
        discarded = self.call({"operation": "orders", "action": "change_discard", "edit_id": self.edit_id,
                               "owner_confirmed_no_submit": True}, host)
        self.assertEqual(discarded["status"], "edit_discarded")
        self.assertTrue(all(frame["effect"] == "read" for frame in self.frames[count:]))
        preview = self.call({**order, "action": "cancel_prepare"}, cancellation)
        cancelled = self.call({**order, "action": "cancel_confirm", "confirmation_id": preview["confirmation_id"]}, cancellation)
        self.assertEqual((cancelled["order_id"], cancelled["cancelled"]), (begin["order_id"], True))
        self.assertEqual(sum(frame["effect"] == "merchant_submission" for frame in self.frames), 1)

    def test_rejects_substituted_draft_guard_and_other_household_changes(self):
        self.interrupt_after_draft("delivery_change")
        path = self.shop.root / "state" / "state.json"
        original = path.read_bytes()
        version, count = self.library.version, len(self.frames)
        for keys, value in (
            ((edit.STATE_KEY, "edit_id"), str(uuid4())),
            ((edit.STATE_KEY, "tab"), "another-tab"),
            ((edit.STATE_KEY, "account", "account_sha256"), "f" * 64),
            ((edit.STATE_KEY, "original", "order_id"), "987000"),
            ((edit.STATE_KEY, "original", "reservation_ore"), 123456),
            ((edit.STATE_KEY, "merchant"), {"ending": "dispatched"}),
            ((edit.STATE_KEY, "delivery_change", "slot_ref"), "different-window"),
            (("order_change",), None),
            (("pending_checkout",), {"native_meny_payment": self.edit_id}),
            (("unrelated_household_key",), True),
        ):
            with self.subTest(field=keys):
                state = json.loads(original)
                parent = state
                for key in keys[:-1]:
                    parent = parent[key]
                parent[keys[-1]] = value
                _atomic_json(path, state)
                with self.assertRaisesRegex(ValueError, "no verified ending"):
                    self.finish(True)
                self.assertEqual((self.library.version, len(self.frames)), (version, count))
        path.write_bytes(original)
        self.assertEqual(self.finish(True)["result"]["phase"], "ready")
        self.assertEqual(self.shop.state()["order_change"], {"status": "native_meny_edit", "edit_id": self.edit_id})


if __name__ == "__main__":
    unittest.main()

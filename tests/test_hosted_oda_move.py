from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hosted_oda_cart as cart
import hosted_oda_move as move


class HostedOdaMoveTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(cart, "now"))
        self.clock.return_value = datetime(2030, 4, 1, 11, tzinfo=timezone.utc)
        self.key = "01" * 16
        self.addresses = [{"id": 7, "isSelected": True}]
        self.account = cart.account_fingerprint(self.addresses, self.key)
        self.intent = {"action": move.START, "order_id": "FAKE-123", "authorized_addresses": self.addresses,
                       "slot_ref": "oda:2030-04-09:4", "maximum_extra_ore": 0}
        self.record = {**move.begin(self.intent, self.account), "plugin_id": "fixture", "operation_id": str(uuid.uuid4())}
        self.record["frame"] = move.frame(self.record)

    def tick(self, seconds=46):
        self.clock.return_value += timedelta(seconds=seconds)

    def observation(self, kind="offer", *, changed=False):
        order_id = self.intent["order_id"]
        current_day = "2030-04-09" if changed else "2030-04-08"
        stamp = self.clock.return_value.isoformat()
        rows = [{"product_id": 101, "name": "Synthetic oats", "quantity": 2},
                {"product_id": 102, "name": "Synthetic pears", "quantity": 1}]
        receipt = {"url": f"https://oda.com/no/account/orders/{order_id}/", "order_number": order_id,
                   "address_edit_path": "/no/account/delivery/edit/7/", "address_label": "Synthetic address",
                   "browser_id": "fixture-browser", "tab_id": "fixture-tab", "rows": rows, "total_ore": 3400,
                   "delivery_date": current_day, "delivery_display": "10–12"}
        response = {"action": "observe_order_move", "frame_id": self.record["frame"]["frame_id"], "plugin_id": "fixture",
                    "address_observed_at": stamp, "observed_at": stamp, "addresses": self.addresses,
                    "tracking": {"orderNumber": order_id, "status": "paid_and_modifiable"},
                    "order": {"orderNumber": order_id, "deliveryDate": current_day, "deliveryAddressId": 7,
                              "deliverySlotDisplay": "10:00–12:00", "currency": "NOK", "grossAmount": 34.0,
                              "products": [{"product": {"id": row["product_id"], "name": row["name"]},
                                            "quantity": row["quantity"], "totalGrossAmount": price}
                                           for row, price in zip(rows, ["21.00", "13.00"])]}, "receipt": receipt}
        if kind in {"readback", "discard"}:
            receipt["original_tab_retired"] = False
            if kind == "discard":
                receipt["no_active_draft"] = True
            return response
        receipt.update(delivery_change_available=True, modifiable_until="2030-04-07T12:00:00+02:00")
        if kind == "offer":
            response.update(slot_arguments={"delivery_address_id": 7, "delivery_date": "2030-04-09"},
                            slots={"deliveryDate": "2030-04-09", "slots": [{"id": 4, "price": "kr\u00a00",
                                   "openDatetime": "2030-04-09T10:00:00+02:00", "closeDatetime": "2030-04-09T12:00:00+02:00",
                                   "cutoffTime": "2030-04-08T19:00:00+02:00", "isSelected": False,
                                   "isFull": False, "isUnavailable": False}]})
        if kind == "checkout":
            for line in response["order"]["products"]:
                line["uncreditedQuantity"] = line["quantity"]
            response["checkout"] = {"url": move.addition_url(order_id), "browser_id": "fixture-browser", "tab_id": "fixture-tab",
                                    "address_label": "Synthetic address", "delivery_date": "2030-04-09", "delivery_display": "10–12",
                                    "only_delivery": True, "added_lines": 0, "removed_lines": 0, "blocking_prompt": False,
                                    "amounts": {"original_minor": 3400, "original_count": 3, "combined_minor": 3400,
                                                "combined_count": 3, "payable_minor": 0},
                                    "payment": {"method": "saved_card", "selected": True, "masked_card": "•••• 0001"},
                                    "control": {"label": "Bekreft og betal 0,00 NOK", "enabled": True, "count": 1, "unobscured": True}}
        return response

    def step(self, value):
        return move.advance(self.record, value, self.key)

    def stage(self):
        self.assertFalse(self.step(self.observation()))
        self.assertFalse(self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                                    "approved_calendar_fee_ore": 0}))
        self.assertTrue(self.step(self.observation()))

    def submit(self):
        self.stage()
        with self.assertRaisesRegex(ValueError, "current Oda delivery move read frame"):
            self.step(self.observation("checkout"))
        self.tick()
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        self.assertFalse(self.step(self.observation("checkout")))
        self.assertFalse(self.step({"action": "approve_order_move", "review_digest": self.record["move"]["review_digest"],
                                    "approved_payable_ore": 0, "approved_total_ore": 3400}))
        intrusive = self.observation("checkout")
        intrusive["checkout"]["removed_lines"] = 1
        with self.assertRaisesRegex(ValueError, "only the approved"):
            self.step(intrusive)
        self.assertTrue(self.step(self.observation("checkout")))
        self.assertEqual(self.record["status"], "move_dispatched")

    def test_same_price_same_hours_new_day_requires_exact_fresh_readback(self):
        self.submit()
        with self.assertRaisesRegex(ValueError, "without repeating"):
            self.step({"action": "retry_read"})
        with self.assertRaisesRegex(ValueError, "original Oda browser action permit"):
            self.step({"action": "recheck_order_move"})
        self.tick()
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        self.assertFalse(self.step(self.observation("readback")))
        self.assertEqual(self.record["status"], "move_readback")
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        wrong_time = self.observation("readback", changed=True)
        wrong_time["order"]["deliverySlotDisplay"] = "11–13"
        self.assertFalse(self.step(wrong_time))
        self.assertEqual(self.record["status"], "move_readback")
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        self.assertFalse(self.step(self.observation("readback", changed=True)))
        self.assertEqual(self.record["status"], "move_verified")
        self.assertTrue(self.record["move"]["result"]["delivery_change_verified"])
        self.assertEqual(self.record["move"]["result"]["payment_adjustment"], "unknown")

    def test_wrong_order_context_and_fee_drift_never_grant_staging(self):
        bad = self.observation()
        bad["order"]["deliverySlotDisplay"] = "13–15"
        with self.assertRaisesRegex(ValueError, "hours do not agree"):
            self.step(bad)
        expired = self.observation()
        expired["receipt"]["modifiable_until"] = None
        expired["tracking"]["modificationDeadline"] = "2030-04-01T06:00:00+02:00"
        with self.assertRaisesRegex(ValueError, "deadline expired"):
            self.step(expired)
        no_op = self.observation(changed=True)
        with self.assertRaisesRegex(ValueError, "different"):
            self.step(no_op)
        self.assertFalse(self.step(self.observation()))
        self.assertFalse(self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                                    "approved_calendar_fee_ore": 0}))
        drift = self.observation()
        drift["slots"]["slots"][0]["price"] = "kr\u00a010"
        with self.assertRaisesRegex(ValueError, "offer or original order changed"):
            self.step(drift)
        self.assertEqual(self.record["status"], "move_slot_preflight")

    def test_abandon_requires_no_submission_and_closed_original_draft(self):
        self.stage()
        abandon = {"action": "abandon_order_move", "owner_confirmed_no_submit": True}
        with self.assertRaisesRegex(ValueError, "assuming it was unsubmitted"):
            self.step(abandon)
        self.tick()
        self.assertFalse(self.step(abandon))
        open_draft = self.observation("discard")
        open_draft["receipt"]["no_active_draft"] = False
        with self.assertRaisesRegex(ValueError, "closed delivery draft"):
            self.step(open_draft)
        self.assertFalse(self.step({"action": "retry_read"}))
        self.assertFalse(self.step(self.observation("discard")))
        self.assertEqual(self.record["status"], "move_aborted")

    def test_effective_goods_change_blocks_verified_move_but_can_retire_delivered_order(self):
        self.submit()
        self.tick()
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        current = self.observation("readback", changed=True)
        current["order"]["products"][0]["uncreditedQuantity"] = 1
        self.assertFalse(self.step(current))
        self.assertEqual(self.record["status"], "move_readback")
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        current["frame_id"] = self.record["frame"]["frame_id"]
        current["tracking"]["status"] = "delivered"
        self.assertFalse(self.step(current))
        self.assertEqual(self.record["status"], "move_inactive")
        self.assertFalse(self.record["move"]["result"]["delivery_change_verified"])

    def archive_evidence(self):
        response = self.observation("readback")
        receipt = response["receipt"]
        response["merchant_status"] = {field: receipt[field] for field in ("url", "order_number", "browser_id", "tab_id")}
        response["merchant_status"]["observed_at"] = response["observed_at"]
        for field, state in {"draft": "no_active_draft", "amendment": "no_active_or_pending_amendment",
                             "payment": "no_pending_payment", "bank": "no_pending_bank_action"}.items():
            response["merchant_status"][field] = {"source": "visible_signed_in_order_status", "field_ref": "fixture/" + field,
                                                "displayed_text": f"No pending {field} (fixture)", "explicit_state": state}
        for line in response["order"]["products"]:
            line["uncreditedQuantity"] = line["quantity"]
        return response

    def test_shared_registry_replays_neither_stage_nor_submit(self):
        build = {"source_commit": "f" * 40, "source_sha256": "e" * 64, "installed_runtime_sha256": "d" * 64}
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            home = workspace / "state"
            home.mkdir(mode=0o700)
            registry = workspace / cart.REGISTRY_NAME
            operation_id = self.record["operation_id"]
            with patch.object(cart, "DOT_WORKSPACE", workspace):
                def step(request):
                    result = cart.run(home, registry, operation_id, deepcopy(request), "fixture", build)
                    if frame := result.get("hosted_request"):
                        self.record["frame"] = frame
                    return result

                self.assertFalse(step(self.intent)["dispatch"])
                offer = step(self.observation())
                preflight = step({"action": "approve_order_move_slot", "offer_digest": offer["offer_digest"],
                                  "approved_calendar_fee_ore": 0})
                self.assertFalse(preflight["dispatch"])
                staged = step(self.observation())
                self.assertTrue(staged["dispatch"])
                self.assertEqual(staged["hosted_request"]["native_browser"]["action"], "stage_order_move_slot")
                self.assertNotIn("hosted_request", step(self.intent))
                self.assertNotIn("hosted_request", step({"action": "status"}))
                with self.assertRaisesRegex(ValueError, "reconcile the original Oda"):
                    cart.require_no_pending_write(home)
                self.tick()
                self.assertFalse(step({"action": "recheck_order_move"})["dispatch"])
                review = step(self.observation("checkout"))
                self.assertEqual(review["status"], "move_checkout_review")
                step({"action": "approve_order_move", "review_digest": review["review_digest"],
                      "approved_payable_ore": 0, "approved_total_ore": 3400})
                final = step(self.observation("checkout"))
                self.assertTrue(final["dispatch"])
                self.assertEqual(final["hosted_request"]["native_browser"]["action"], "submit_order_move")
                self.assertFalse(step({"action": "status"})["dispatch"])
                self.tick()
                step({"action": "review_order_move_archive", "review_digest": review["review_digest"]})
                preview = step(self.archive_evidence())
                self.assertFalse(preview["dispatch"])
                self.assertNotIn("hosted_request", preview)
                with self.assertRaises(ValueError):
                    cart.require_no_pending_write(home)
                step({"action": "archive_order_move_unknown", "archive_digest": preview["archive_review"]["archive_digest"],
                      "owner_accepted_unknown": True, "original_executor_stopped": True, "owner_confirmed_no_pending_payment": True})
                self.tick(1)
                ending = step(self.archive_evidence())
                self.assertEqual(ending["status"], "move_archived_unknown")
                self.assertEqual(ending, step({"action": "status"}))
                self.assertFalse(ending["dispatch"])
                self.assertNotIn("hosted_request", ending)
                self.assertEqual(cart.read_private(registry / "ledger.json", cart.JOURNAL_LIMIT)["write_generation"], 2)
                cart.require_no_pending_write(home)

    def test_full_order_move_archive_requires_final_lease_and_complete_unchanged_effective_goods(self):
        target = self.record["move"]
        preview_action = "review_order_move_archive"
        self.stage()
        self.tick()
        with self.assertRaisesRegex(ValueError, "final submission"):
            self.step({"action": preview_action, "review_digest": "unsubmitted"})
        self.step({"action": "recheck_order_move"})
        self.step(self.observation("checkout"))
        self.step({"action": "approve_order_move", "review_digest": target["review_digest"],
                   "approved_payable_ore": 0, "approved_total_ore": 3400})
        self.assertTrue(self.step(self.observation("checkout")))
        self.tick()
        self.assertFalse(self.step({"action": preview_action, "review_digest": target["review_digest"]}))

        response = self.archive_evidence()
        del response["order"]["products"][0]["uncreditedQuantity"]
        with self.assertRaises(ValueError):
            self.step(response)
        response = self.archive_evidence()
        response["order"]["products"][0]["uncreditedQuantity"] = 1
        with self.assertRaisesRegex(ValueError, "effective quantity"):
            self.step(response)
        response = self.archive_evidence()
        response["tracking"]["status"] = "unpaid_order_change"
        with self.assertRaisesRegex(ValueError, "original Oda order"):
            self.step(response)
        self.assertFalse(self.step(self.archive_evidence()))
        self.assertFalse(self.step({"action": "archive_order_move_unknown", "archive_digest": target["archive_review"]["archive_digest"],
                                    "owner_accepted_unknown": True, "original_executor_stopped": True, "owner_confirmed_no_pending_payment": True}))
        self.tick(1)
        self.assertFalse(self.step(self.archive_evidence()))
        self.assertEqual(self.record["status"], "move_archived_unknown")
        self.assertEqual(target["result"]["original_dispatch_outcome"], "unknown")
        self.assertEqual(target["result"]["payment_adjustment"], "unknown")
        self.assertNotIn("frame", self.record)

    def test_move_without_effective_goods_at_final_preflight_cannot_archive_unknown(self):
        self.stage()
        self.tick()
        self.step({"action": "recheck_order_move"})
        self.step(self.observation("checkout"))
        target = self.record["move"]
        self.step({"action": "approve_order_move", "review_digest": target["review_digest"],
                   "approved_payable_ore": 0, "approved_total_ore": 3400})
        preflight = self.observation("checkout")
        del preflight["order"]["products"][0]["uncreditedQuantity"]
        self.assertTrue(self.step(preflight))
        self.tick()
        with self.assertRaisesRegex(ValueError, "original effective quantity"):
            self.step({"action": "review_order_move_archive", "review_digest": target["review_digest"]})
        self.assertFalse(self.step({"action": "recheck_order_move"}))

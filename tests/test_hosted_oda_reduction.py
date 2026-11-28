"""Synthetic Oda order and browser observations. No native click is executed."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hosted_oda_cart as cart
import hosted_oda_reduction as reduction
from core import HouseholdError


class HostedOrderReductionTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(cart, "now"))
        self.clock.return_value = datetime(2030, 4, 1, 11, tzinfo=timezone.utc)
        self.key = "01" * 16
        self.addresses = [{"id": 7, "isSelected": True}]
        self.account = cart.account_fingerprint(self.addresses, self.key)
        self.intent = {"action": reduction.START, "order_id": "FAKE-123", "product_id": 101,
                       "remaining_quantity": 1, "authorized_addresses": self.addresses}
        self.record = {**reduction.begin(self.intent, self.account), "plugin_id": "fixture",
                       "operation_id": "00000000-0000-4000-8000-000000000001"}
        self.record["frame"] = reduction.frame(self.record)

    def observation(self, *, readback=False, applied=False):
        order_id = self.intent["order_id"]
        quantity = 1 if applied else 2
        total = 2350 if applied else 3400
        rows = [{"product_id": 101, "name": "Fixture oats", "quantity": quantity},
                {"product_id": 102, "name": "Fixture pears", "quantity": 1}]
        products = [{"product": {"id": row["product_id"], "name": row["name"]}, "quantity": row["quantity"],
                     "totalGrossAmount": price} for row, price in zip(rows, ["10.50" if applied else "21.00", "13.00"])]
        receipt = {"url": f"https://oda.com/no/account/orders/{order_id}/", "order_number": order_id,
                   "address_edit_path": "/no/account/delivery/edit/7/", "address_label": "Synthetic address",
                   "browser_id": "fixture-browser", "tab_id": "fixture-tab", "rows": rows,
                   "delivery_date": "2030-04-08", "delivery_display": "Hjemlevering 10-12, 8. april", "total_ore": total}
        value = {"action": "observe_order_reduction", "frame_id": self.record["frame"]["frame_id"],
                 "plugin_id": "fixture", "address_observed_at": self.clock.return_value.isoformat(),
                 "observed_at": self.clock.return_value.isoformat(), "addresses": deepcopy(self.addresses),
                 "tracking": {"orderNumber": order_id, "status": "paid_and_modifiable"},
                 "order": {"orderNumber": order_id, "deliveryDate": "2030-04-08", "deliveryAddressId": 7, "deliverySlotDisplay": "10-12",
                           "currency": "NOK", "grossAmount": total / 100, "products": products}, "receipt": receipt}
        if readback:
            receipt["original_tab_retired"] = False
        else:
            receipt["remove_items_url"] = reduction.form_url(order_id)
            receipt["modifiable_until"] = "2030-04-07T12:00:00+02:00"
            value["form"] = {"browser_id": "fixture-browser", "tab_id": "fixture-tab",
                             "url": receipt["remove_items_url"], "credit_ore": 1050, "warnings": [],
                             "initial_observed_at": self.clock.return_value.isoformat(),
                             "rows": [{"name": row["name"], "initial_quantity": row["quantity"],
                                       "selected_quantity": 1} for row in rows],
                             "dialog_count": 1,
                             "dialog_text": ("Er du sikker på at du vil fjerne disse varene fra bestillingen din? "
                                             "Prisen på de fjernede varene blir trukket fra totalen nederst på bestillingen."),
                             "control": {"label": "Fjern varer", "count": 1, "enabled": True, "unobscured": True}}
        return value

    def call(self, value):
        return reduction.advance(self.record, value, self.key)

    def review(self):
        self.assertFalse(self.call(self.observation()))
        self.assertEqual(self.record["status"], "reduction_review")
        return {"action": "approve_order_reduction", "review_digest": self.record["reduction"]["review_digest"],
                "approved_credit_ore": 1050}

    def dispatch(self):
        self.assertFalse(self.call(self.review()))
        self.assertTrue(self.call(self.observation()))
        self.assertEqual(self.record["status"], "reduction_dispatched")

    def recheck(self):
        self.clock.return_value += timedelta(minutes=1)
        self.assertFalse(self.call({"action": "recheck_order_reduction"}))

    def test_one_permit_then_same_order_readback_confirms_units_without_claiming_refund(self):
        self.dispatch()
        frame = self.record["frame"]
        self.assertEqual(frame["native_browser"]["control"], "Fjern varer")
        self.assertEqual(frame["native_browser"]["review"]["expected_total_ore"], 2350)
        self.assertEqual(frame["native_browser"]["expected_form_rows"][0]["selected_quantity"], 1)
        self.assertNotIn("native_browser", reduction.view(self.record))
        self.assertNotIn("frame", reduction.view(self.record))
        with self.assertRaisesRegex(ValueError, "expires"):
            self.call({"action": "recheck_order_reduction"})
        for action in ("abort", "retry_read", "observe_order_reduction"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.call({"action": action})
        self.recheck()
        self.assertEqual(self.record["frame"]["native_browser"]["action"], "read_order_reduction_receipt")
        observed = self.observation(readback=True, applied=True)
        self.assertFalse(self.call(observed))
        self.assertEqual(self.record["status"], "reduction_verified")
        self.assertEqual(self.record["reduction"]["result"]["refund"], "unknown")
        self.assertNotIn("frame", self.record)
        self.assertTrue(reduction.matches(self.record, self.intent, self.account))
        self.assertFalse(reduction.matches(self.record, {**self.intent, "remaining_quantity": 2}, self.account))
        self.assertFalse(reduction.matches(self.record, self.intent, "another-account"))

    def test_rejects_account_identity_quantities_dialog_and_unavailable_evidence(self):
        cases = [
            ("addresses", [{"id": 9, "isSelected": True}]), ("order.orderNumber", "OTHER"),
            ("tracking.status", "paid_and_not_modifiable"), ("receipt.address_edit_path", "/no/account/delivery/edit/9/"),
            ("order.deliverySlotDisplay", "11-13"), ("receipt.delivery_display", "8. april"),
            ("receipt.order_number", "OTHER"), ("receipt.rows", []), ("form.tab_id", "other"),
            ("form.rows", [{"name": "Fixture oats", "selected_quantity": 1}]),
            ("form.credit_ore", 999), ("form.dialog_count", True), ("form.dialog_text", "Fjern varer"),
            ("form.control", {"label": "Fjern varer", "count": 2, "enabled": True, "unobscured": True}),
            ("form.warnings", ["stock changed"]),
        ]
        for field, change in cases:
            with self.subTest(field=field):
                value = self.observation()
                destination = value
                *parents, last = field.split(".")
                for parent in parents:
                    destination = destination[parent]
                destination[last] = change
                with self.assertRaises((ValueError, HouseholdError)):
                    self.call(value)
                self.assertEqual(self.record["status"], "reduction_read")
        for remaining in (-1, True):
            with self.subTest(remaining=remaining), self.assertRaises(ValueError):
                reduction.begin({**self.intent, "remaining_quantity": remaining}, self.account)

    def test_approval_and_fresh_preflight_bind_unchanged_order(self):
        approval = self.review()
        for change in ({"review_digest": "different"}, {"approved_credit_ore": 1049}):
            with self.assertRaisesRegex(ValueError, "owner"):
                self.call({**approval, **change})
        self.assertFalse(self.call(approval))
        changed = self.observation()
        changed["receipt"]["address_label"] = "Different address"
        with self.assertRaisesRegex(ValueError, "changed"):
            self.call(changed)
        self.clock.return_value += timedelta(minutes=6)
        self.call({"action": "retry_read"})
        with self.assertRaisesRegex(ValueError, "expired"):
            self.call(self.observation())
        self.assertFalse(self.call({"action": "abort"}))
        self.assertEqual(self.record["status"], "reduction_aborted")

    def test_live_removal_dialog_variant_requires_the_full_approved_copy(self):
        value = self.observation()
        visible_dialog = ("Er du sikker på at du vil fjerne disse varene fra bestillingen din? "
                          "Endringene vil vises i ordresammendraget. "
                          "Prisen på de fjernede varene blir trukket fra totalen nederst på bestillingen. Fjern varer Avbryt")
        value["form"]["dialog_text"] = visible_dialog.replace(" Endringene", "\nEndringene")
        invalid = deepcopy(value)
        invalid["form"]["dialog_text"] = visible_dialog.replace("Fjern varer", "Nytt gebyr på 10 kr. Fjern varer")
        with self.assertRaisesRegex(ValueError, "changed terms"):
            self.call(invalid)
        self.assertFalse(self.call(value))
        review = self.record["reduction"]
        self.assertEqual(review["review"]["dialog_text"], visible_dialog)
        self.assertFalse(self.call({"action": "approve_order_reduction", "review_digest": review["review_digest"],
                                    "approved_credit_ore": 1050}))
        legacy_variant = self.observation()
        with self.assertRaisesRegex(ValueError, "changed or expired"):
            self.call(legacy_variant)
        legacy_variant["form"]["dialog_text"] = visible_dialog
        self.assertTrue(self.call(legacy_variant))
        self.assertEqual(self.record["frame"]["native_browser"]["required_dialog_text"], visible_dialog)

    def test_form_effective_quantity_deadline_sources_and_cutoff_limit(self):
        value = self.observation()
        value["form"]["rows"][0]["initial_quantity"] = 1
        with self.assertRaisesRegex(ValueError, "effective"):
            self.call(value)
        value = self.observation()
        value["form"]["initial_observed_at"] = (self.clock.return_value - timedelta(seconds=2)).isoformat()
        with self.assertRaisesRegex(ValueError, "before staging"):
            self.call(value)
        value = self.observation()
        value["receipt"]["modifiable_until"] = None
        value["order"]["modificationDeadline"] = self.clock.return_value.isoformat()
        with self.assertRaisesRegex(ValueError, "expired"):
            self.call(value)
        value["order"]["modificationDeadline"] = (self.clock.return_value + timedelta(seconds=12)).isoformat()
        value["tracking"]["modificationDeadline"] = (self.clock.return_value + timedelta(minutes=10)).isoformat()
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.call(value)
        del value["tracking"]["modificationDeadline"]
        self.assertFalse(self.call(value))
        target = self.record["reduction"]
        cutoff = value["order"]["modificationDeadline"]
        self.assertEqual(target["review_expires_at"], cutoff)
        self.assertFalse(self.call({"action": "approve_order_reduction", "review_digest": target["review_digest"],
                                    "approved_credit_ore": 1050}))
        value = self.observation()
        value["receipt"]["modifiable_until"] = cutoff
        self.assertTrue(self.call(value))
        self.assertEqual(self.record["frame"]["expires_at"], cutoff)

    def test_reduction_uses_fresh_eligibility_when_the_provider_omits_its_deadline(self):
        value = self.observation()
        value["receipt"]["modifiable_until"] = None
        self.assertFalse(self.call(value))
        review = self.record["reduction"]
        self.assertIsNone(review["review"]["modifiable_until"])
        self.assertFalse(self.call({"action": "approve_order_reduction", "review_digest": review["review_digest"],
                                    "approved_credit_ore": 1050}))
        value = self.observation()
        value["receipt"]["modifiable_until"] = None
        value["form"]["control"]["enabled"] = False
        with self.assertRaisesRegex(ValueError, "unique enabled"):
            self.call(value)
        value["form"]["control"]["enabled"] = True
        self.assertTrue(self.call(value))
        self.assertEqual(reduction.hosted_oda.response_time(self.record["frame"]["expires_at"]),
                         self.clock.return_value + timedelta(seconds=45))

    def test_extra_dialog_terms_or_changed_terminal_address_do_not_authorize_or_retire(self):
        value = self.observation()
        value["form"]["dialog_text"] += " Tilleggsgebyr 5 kr."
        with self.assertRaisesRegex(ValueError, "additional"):
            self.call(value)
        self.dispatch()
        self.recheck()
        terminal = self.observation(readback=True)
        terminal["tracking"]["status"] = "delivered"
        terminal["receipt"]["address_label"] = "Another synthetic address"
        with self.assertRaisesRegex(ValueError, "address"):
            self.call(terminal)
        self.assertEqual(self.record["status"], "reduction_readback")

    def test_conflicting_effective_quantity_cannot_close_a_reduction(self):
        self.dispatch()
        self.recheck()
        conflicting = self.observation(readback=True, applied=True)
        conflicting["order"]["products"][0]["uncredited_quantity"] = 0
        self.assertFalse(self.call(conflicting))
        self.assertFalse(reduction.view(self.record)["last_readback"]["verified"]["target_quantity"])
        self.assertEqual(self.record["status"], "reduction_readback")

    def test_effective_form_verifies_an_immutable_ordered_quantity(self):
        self.dispatch()
        self.recheck()
        receipt = self.observation(readback=True)
        receipt["receipt"]["total_ore"] = 2350
        receipt["order"]["grossAmount"] = 23.50
        receipt["order"]["products"][0]["uncredited_quantity"] = 1
        receipt["effective_form"] = self.effective_form(receipt, 1)
        self.assertFalse(self.call(receipt))
        self.assertEqual(self.record["status"], "reduction_verified")
        self.assertEqual(reduction.view(self.record)["last_readback"]["quantity_scope"], "effective_form")

    def effective_form(self, response, remaining):
        return {"url": reduction.form_url(self.intent["order_id"]), "browser_id": "fixture-browser", "tab_id": "fixture-tab",
                "observed_at": response["observed_at"], "unstaged": True, "credit_ore": 0,
                "rows": [{"name": "Fixture oats", "quantity": remaining}, {"name": "Fixture pears", "quantity": 1}]}

    def archive_evidence(self, *, applied=False):
        response = self.observation(readback=True, applied=applied)
        receipt = response["receipt"]
        response["merchant_status"] = {field: receipt[field] for field in ("url", "order_number", "browser_id", "tab_id")}
        response["merchant_status"]["observed_at"] = response["observed_at"]
        for field, state in {"draft": "no_active_draft", "amendment": "no_active_or_pending_amendment",
                             "payment": "no_pending_payment", "bank": "no_pending_bank_action"}.items():
            response["merchant_status"][field] = {"source": "visible_signed_in_order_status", "field_ref": "fixture/" + field,
                                                "displayed_text": f"No pending {field} (fixture)", "explicit_state": state}
        response["effective_form"] = self.effective_form(response, 1 if applied else 2)
        return response

    def test_archive_unknown_requires_preview_approval_and_fresh_direct_merchant_evidence(self):
        self.dispatch()
        target = self.record["reduction"]
        preview = {"action": "review_order_reduction_archive", "review_digest": target["review_digest"]}
        with self.assertRaisesRegex(ValueError, "expire"):
            self.call(preview)
        self.clock.return_value += timedelta(minutes=1)
        self.assertFalse(self.call(preview))
        for field in ("draft", "amendment", "bank", "payment"):
            response = self.archive_evidence()
            response["merchant_status"][field]["explicit_state"] = "not_displayed"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "affirmative merchant"):
                self.call(response)
        changed = self.archive_evidence()
        changed["effective_form"]["rows"][0]["quantity"] = 1
        with self.assertRaisesRegex(ValueError, "effective quantity"):
            self.call(changed)
        response = self.archive_evidence()
        self.assertFalse(self.call(response))
        self.assertEqual(self.record["status"], "reduction_readback")
        self.assertNotIn("frame", self.record)
        self.assertNotIn("result", target)
        digest = target["archive_review"]["archive_digest"]
        self.assertFalse(self.call(preview))
        self.assertFalse(self.call(self.archive_evidence()))
        old_digest, digest = digest, target["archive_review"]["archive_digest"]
        self.assertNotEqual(old_digest, digest)
        accept = {"action": "archive_order_reduction_unknown", "archive_digest": digest,
                  "owner_accepted_unknown": True, "original_executor_stopped": True, "owner_confirmed_no_pending_payment": True}
        for wrong in ({"archive_digest": old_digest}, {"owner_accepted_unknown": 1},
                      {"original_executor_stopped": False}, {"owner_confirmed_no_pending_payment": False}):
            with self.assertRaisesRegex(ValueError, "retire"):
                self.call({**accept, **wrong})
        self.assertFalse(self.call(accept))
        with self.assertRaisesRegex(ValueError, "frame"):
            self.call(response)
        with self.assertRaisesRegex(ValueError, "preview changed"):
            self.call(self.archive_evidence())
        self.clock.return_value += timedelta(seconds=1)
        fresh = self.archive_evidence()
        fresh["merchant_status"]["draft"]["field_ref"] = "different fixture reference"
        with self.assertRaisesRegex(ValueError, "preview changed"):
            self.call(fresh)
        self.assertFalse(self.call(self.archive_evidence()))
        self.assertEqual(self.record["status"], "reduction_archived_unknown")
        self.assertEqual(target["result"]["original_dispatch_outcome"], "unknown")
        self.assertTrue(target["result"]["current_order_matches_original"])
        self.assertNotIn("frame", self.record)
        with self.assertRaises(ValueError):
            self.call(preview)

    def test_changed_order_on_archive_read_uses_regular_verified_result(self):
        self.dispatch()
        self.clock.return_value += timedelta(minutes=1)
        self.call({"action": "review_order_reduction_archive", "review_digest": self.record["reduction"]["review_digest"]})
        self.call(self.observation(readback=True, applied=True))
        self.assertEqual(self.record["status"], "reduction_verified")
        self.assertNotIn("archive_review", self.record["reduction"])

    def test_zero_removal_requires_affirmative_zero_and_preserves_the_other_product(self):
        self.intent["remaining_quantity"] = 0
        self.record.update(reduction.begin(self.intent, self.account))
        self.record["frame"] = reduction.frame(self.record)
        for phase in ("reduction_read", "reduction_preflight"):
            value = self.observation()
            value["form"]["rows"][0]["selected_quantity"] = 0
            value["form"]["credit_ore"] = 2100
            self.assertEqual(self.record["status"], phase)
            self.assertEqual(self.call(value), phase == "reduction_preflight")
            if phase == "reduction_read":
                self.assertFalse(self.call({"action": "approve_order_reduction", "review_digest": self.record["reduction"]["review_digest"],
                                            "approved_credit_ore": 2100}))
        self.recheck()
        receipt = self.observation(readback=True)
        receipt["receipt"]["total_ore"] = 1300
        receipt["receipt"]["rows"].pop(0)
        receipt["order"]["grossAmount"] = 13.0
        receipt["order"]["products"].pop(0)
        self.assertFalse(self.call(receipt))
        self.assertEqual(self.record["status"], "reduction_readback")
        self.assertFalse(self.call({"action": "recheck_order_reduction"}))
        receipt["frame_id"] = self.record["frame"]["frame_id"]
        receipt["effective_form"] = self.effective_form(receipt, 0)
        self.assertFalse(self.call(receipt))
        self.assertEqual(self.record["status"], "reduction_verified")

    def test_lost_reply_never_grants_next_click_and_delivered_mismatch_retires_unknown(self):
        self.dispatch()
        self.recheck()
        unchanged = self.observation(readback=True)
        self.assertFalse(self.call(unchanged))
        self.assertEqual(self.record["status"], "reduction_readback")
        readback = reduction.view(self.record)["last_readback"]
        self.assertEqual(readback["observed_target_quantity"], 2)
        self.assertFalse(readback["verified"]["target_quantity"])
        self.assertNotIn("frame", self.record)
        self.recheck()
        changed = self.observation(readback=True, applied=True)
        changed["order"]["products"][1]["totalGrossAmount"] = "14.00"
        changed["receipt"]["tab_id"] = "replacement"
        with self.assertRaisesRegex(ValueError, "retired"):
            self.call(changed)
        changed["receipt"]["original_tab_retired"] = True
        self.assertFalse(self.call(changed))
        self.assertEqual(self.record["status"], "reduction_readback")
        self.recheck()
        final = self.observation(readback=True)
        final["receipt"].update(tab_id="replacement", original_tab_retired=True)
        final["tracking"]["status"] = "delivered"
        self.assertFalse(self.call(final))
        self.assertEqual(self.record["status"], "reduction_inactive")
        self.assertFalse(self.record["reduction"]["result"]["quantity_change_verified"])

    def test_disappearing_row_and_then_empty_cancelled_order_never_verify_reduction(self):
        self.dispatch()
        self.recheck()
        missing = self.observation(readback=True, applied=True)
        missing["receipt"]["rows"].pop(0)
        missing["order"]["products"].pop(0)
        self.assertFalse(self.call(missing))
        self.assertEqual(self.record["status"], "reduction_readback")
        self.recheck()
        inactive = self.observation(readback=True)
        inactive["tracking"]["status"] = "cancelled"
        inactive["receipt"]["rows"] = []
        inactive["order"]["products"] = []
        self.assertFalse(self.call(inactive))
        self.assertEqual(self.record["status"], "reduction_inactive")
        self.assertFalse(self.record["reduction"]["result"]["quantity_change_verified"])

    def test_shared_registry_fences_other_operations_and_history_never_reopens_permit(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        state = root / "state"
        state.mkdir(mode=0o700)
        self.enterContext(patch.object(cart, "DOT_WORKSPACE", root))
        registry = cart.workspace_registry(state)
        identifier = self.record["operation_id"]
        build = {"source_commit": "a" * 40, "source_sha256": "b" * 64, "installed_runtime_sha256": "c" * 64}

        def step(value, operation_id=identifier):
            result = cart.run(state, registry, operation_id, value, "fixture", build)
            if "hosted_request" in result:
                self.record["frame"] = result["hosted_request"]
            return result

        opened = step(self.intent)
        self.assertFalse(opened["dispatch"])
        with self.assertRaises(ValueError):
            step({**self.intent, "product_id": 555})
        with self.assertRaises(ValueError):
            step({"action": "begin", "product_id": 101, "authorized_addresses": self.addresses,
                  "isolated_new_cart": True}, "00000000-0000-4000-8000-000000000002")
        with self.assertRaises(ValueError):
            cart.require_no_pending_write(state)
        review = step(self.observation())
        step({"action": "approve_order_reduction", "review_digest": review["review_digest"], "approved_credit_ore": 1050})
        original = self.observation()
        self.assertTrue(step(original)["dispatch"])
        self.assertEqual(cart.read_private(registry / "ledger.json", cart.JOURNAL_LIMIT)["write_generation"], 1)
        for request in ({"action": "status"}, self.intent):
            replay = step(request)
            self.assertFalse(replay["dispatch"])
            self.assertNotIn("hosted_request", replay)
        with self.assertRaises(ValueError):
            step(original)
        with self.assertRaises(ValueError):
            cart.require_idle(state, check_target_later=True)
        self.clock.return_value += timedelta(minutes=1)
        self.assertFalse(step({"action": "recheck_order_reduction"})["dispatch"])
        result = step(self.observation(readback=True, applied=True))
        self.assertEqual(result["status"], "reduction_verified")
        self.assertFalse(result["dispatch"])
        self.assertEqual(step({"action": "status"})["status"], "reduction_verified")
        self.assertIsNone(cart.read_private(registry / "ledger.json", cart.JOURNAL_LIMIT)["current"])
        cart.require_no_pending_write(state)


if __name__ == "__main__":
    unittest.main()

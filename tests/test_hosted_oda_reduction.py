"""Synthetic Oda order and browser observations. No native click is executed."""
from copy import deepcopy
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hosted_oda_cart as cart
import hosted_oda_reduction as reduction
import install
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
                 "plugin_id": self.record["frame"]["plugin_id"], "address_observed_at": self.clock.return_value.isoformat(),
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

    def test_oda_address_and_deadline_aliases_cannot_bypass_order_guards(self):
        value = self.observation()
        value["order"].pop("deliveryAddressId")
        value["order"]["delivery_address_id"] = 8
        with self.assertRaisesRegex(ValueError, "exact Oda order"):
            self.call(cart.provider_observations(value))
        value["order"]["delivery_address_id"] = 7
        value["tracking"]["modification_deadline"] = "2030-04-01T10:00:00+00:00"
        with self.assertRaisesRegex(ValueError, "deadline is ambiguous"):
            self.call(cart.provider_observations(value))
        value["receipt"]["modifiable_until"] = None
        with self.assertRaisesRegex(ValueError, "deadline expired"):
            self.call(cart.provider_observations(value))
        value["order"]["deliveryAddressId"] = 7
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            cart.provider_observations(value)
        self.assertEqual(self.record["status"], "reduction_read")

    def test_library_round_trip_can_finish_initial_review_after_two_minutes(self):
        issued = self.clock.return_value
        self.clock.return_value = issued + timedelta(seconds=104)
        value = self.observation()
        value["address_observed_at"] = (issued + timedelta(seconds=29)).isoformat()
        value["form"]["initial_observed_at"] = (issued + timedelta(seconds=100)).isoformat()
        self.clock.return_value = issued + timedelta(seconds=123)
        self.assertFalse(self.call(value))
        self.assertEqual(self.record["status"], "reduction_review")
        review = self.record["reduction"]
        self.assertFalse(self.call({"action": "approve_order_reduction", "review_digest": review["review_digest"],
                                    "approved_credit_ore": 1050}))
        preflight = self.record["frame"]
        self.assertEqual(preflight["expires_at"], (self.clock.return_value + timedelta(minutes=2)).isoformat())
        self.clock.return_value += timedelta(minutes=2)
        with self.assertRaisesRegex(ValueError, "times or read frame"):
            self.call(self.observation())
        self.assertEqual(self.record["status"], "reduction_preflight")

    def test_initial_review_rejects_stale_facts_and_expired_issued_frames(self):
        issued = self.clock.return_value
        self.assertEqual(self.record["frame"]["expires_at"], (issued + timedelta(seconds=180)).isoformat())
        self.clock.return_value += timedelta(seconds=120)
        value = self.observation()
        value["address_observed_at"] = issued.isoformat()
        with self.assertRaisesRegex(ValueError, "fresh address"):
            self.call(value)
        for window in (180, 120):
            with self.subTest(frame_seconds=window):
                self.record["frame"]["expires_at"] = (issued + timedelta(seconds=window)).isoformat()
                self.clock.return_value = issued + timedelta(seconds=window)
                with self.assertRaisesRegex(ValueError, "times or read frame"):
                    self.call(self.observation())
                self.assertEqual(self.record["status"], "reduction_read")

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

    def signed_readback(self):
        value = self.observation(readback=True)
        value["order"]["products"].append({"product": {"id": 101, "name": "Fixture oats"},
                                           "quantity": -1, "totalGrossAmount": "-10.50"})
        value["order"]["grossAmount"] = 23.50
        value["receipt"].update(total_ore=2350, rows=[
            {"product_id": None, "name": "Fixture pears", "quantity": 1, "amount_ore": 1300},
            {"product_id": None, "name": "Fixture oats", "quantity": 2, "amount_ore": 2100},
            {"product_id": None, "name": "Fixture oats", "quantity": -1, "amount_ore": -1050, "label": "Fjernet"},
        ])
        return value

    def test_signed_credit_receipt_verifies_and_projects_observed_rows(self):
        # Receipt totals include delivery and other non-product charges.
        # The merchant's original purchase remains at its original price.
        def original():
            value = self.observation()
            value["order"]["products"][0]["totalGrossAmount"] = "35.80"
            value["order"]["products"][1]["totalGrossAmount"] = "27.10"
            value["order"]["grossAmount"], value["receipt"]["total_ore"] = 273.60, 27360
            value["form"]["credit_ore"] = 1790
            return value

        self.assertFalse(self.call(original()))
        self.call({"action": "approve_order_reduction", "review_digest": self.record["reduction"]["review_digest"],
                   "approved_credit_ore": 1790})
        self.assertTrue(self.call(original()))
        self.recheck()
        value = self.signed_readback()
        product, unaffected, credit = value["order"]["products"]
        product["totalGrossAmount"], unaffected["totalGrossAmount"], credit["totalGrossAmount"] = "35.80", "27.10", "-17.90"
        value["order"]["products"] = [unaffected, product, credit]
        value["order"]["grossAmount"], value["receipt"]["total_ore"] = 255.70, 25570
        for row, amount in zip(value["receipt"]["rows"], (2710, 3580, -1790), strict=True):
            row["amount_ore"] = amount
        detail = reduction.hosted_oda.orders_view("get_order", value["order"], {"order_number": self.intent["order_id"]})
        self.assertEqual([(row["product_id"], row["quantity"], row["price"]) for row in detail["order_items"]["items"]],
                         [(102, 1, "27.10"), (101, 2, "35.80"), (101, -1, "-17.90")])
        with self.assertRaises(ValueError):
            reduction.hosted_oda.cart_line(value["order"]["products"][-1])
        with self.assertRaises(ValueError):
            reduction.hosted_oda.order_row(value["order"], include_products=True)
        self.assertFalse(self.call(value))
        self.assertEqual(self.record["status"], "reduction_verified")
        self.assertEqual(self.record["reduction"]["last_readback"]["quantity_scope"], "signed_receipt")
        self.assertEqual(self.record["reduction"]["result"]["refund"], "unknown")

    def test_signed_credit_requires_exact_native_rows_and_only_the_approved_delta(self):
        self.dispatch()
        self.recheck()
        pending = deepcopy(self.record)
        for change in ("orphan", "renamed", "bad sign", "overcredit", "wrong credit", "compensating credit",
                       "missing row", "missing label", "ambiguous name", "browser amount", "browser ID",
                       "bad official count", "conflicting form"):
            with self.subTest(change=change):
                self.record = deepcopy(pending)
                value = self.signed_readback()
                products, rows = value["order"]["products"], value["receipt"]["rows"]
                credit, removed = products[-1], rows[-1]
                if change == "orphan":
                    credit["product"]["id"] = 999
                elif change == "renamed":
                    credit["product"]["name"] = removed["name"] = "Other oats"
                elif change == "bad sign":
                    credit["totalGrossAmount"] = "10.50"
                elif change == "overcredit":
                    credit["quantity"] = removed["quantity"] = -3
                elif change == "wrong credit":
                    credit["totalGrossAmount"], removed["amount_ore"] = "-10.49", -1049
                elif change == "compensating credit":
                    # Both surfaces agree on the desired net count and amount
                    # for each product, including the unrelated product.
                    products[1].update(quantity=2, totalGrossAmount="26.00")
                    products.append({**products[1], "quantity": -1, "totalGrossAmount": "-13.00"})
                    rows[0].update(quantity=2, amount_ore=2600)
                    rows.append({**rows[0], "quantity": -1, "amount_ore": -1300, "label": "Fjernet"})
                elif change == "missing row":
                    rows.pop()
                elif change == "missing label":
                    del removed["label"]
                elif change == "ambiguous name":
                    products[1]["product"]["name"] = rows[0]["name"] = "Fixture oats"
                elif change == "browser amount":
                    removed["amount_ore"] = 1050
                elif change == "browser ID":
                    removed["product_id"] = 102
                elif change == "bad official count":
                    products[0]["uncreditedQuantity"] = 2
                value["effective_form"] = self.effective_form(value, 2 if change == "conflicting form" else 1)
                try:
                    self.assertFalse(self.call(value))
                except (ValueError, HouseholdError):
                    pass
                self.assertEqual(self.record["status"], "reduction_readback")

    def test_second_signed_credit_uses_reviewed_rounding_and_binds_prior_history(self):
        # 3 for 100.00, then 2 for 66.67, then 1 for 33.33.
        def observation(*, readback=False):
            value = self.observation(readback=readback)
            value["order"]["products"][0].update(quantity=3, totalGrossAmount="100.00")
            value["order"]["products"].append({"product": {"id": 101, "name": "Fixture oats"},
                                               "quantity": -1, "totalGrossAmount": "-33.33"})
            rows = [{"product_id": None, "name": "Fixture oats", "quantity": 3, "amount_ore": 10000},
                    {"product_id": None, "name": "Fixture pears", "quantity": 1, "amount_ore": 1300},
                    {"product_id": None, "name": "Fixture oats", "quantity": -1, "amount_ore": -3333, "label": "Fjernet"}]
            if readback:
                value["order"]["products"].append({"product": {"id": 101, "name": "Fixture oats"},
                                                   "quantity": -1, "totalGrossAmount": "-33.34"})
                rows.append({**rows[-1], "amount_ore": -3334})
            else:
                value["form"]["credit_ore"] = 3334
            value["order"]["grossAmount"] = 46.33 if readback else 79.67
            value["receipt"].update(rows=rows, total_ore=4633 if readback else 7967)
            return value

        self.assertFalse(self.call(observation()))
        self.call({"action": "approve_order_reduction", "review_digest": self.record["reduction"]["review_digest"],
                   "approved_credit_ore": 3334})
        self.assertTrue(self.call(observation()))
        self.recheck()
        changed = observation(readback=True)
        changed["order"]["products"][0]["totalGrossAmount"] = "100.01"
        changed["order"]["products"][2]["totalGrossAmount"] = "-33.34"
        changed["receipt"]["rows"][0]["amount_ore"] = 10001
        changed["receipt"]["rows"][2]["amount_ore"] = -3334
        self.assertFalse(self.call(changed))
        self.assertEqual(self.record["status"], "reduction_readback")
        self.recheck()
        self.assertFalse(self.call(observation(readback=True)))
        self.assertEqual(self.record["status"], "reduction_verified")

    def test_receipt_with_32_purchases_can_verify_its_33rd_row(self):
        def full_order(value, *, credited=False):
            for pid in range(103, 133):
                name = f"Fixture item {pid}"
                value["order"]["products"].append({"product": {"id": pid, "name": name}, "quantity": 1,
                                                   "totalGrossAmount": "0.00"})
                row = {"product_id": pid, "name": name, "quantity": 1}
                if credited:
                    row["amount_ore"] = 0
                else:
                    value["form"]["rows"].append({"name": name, "initial_quantity": 1, "selected_quantity": 1})
                value["receipt"]["rows"].append(row)
            return value

        self.assertFalse(self.call(full_order(self.observation())))
        self.call({"action": "approve_order_reduction", "review_digest": self.record["reduction"]["review_digest"],
                   "approved_credit_ore": 1050})
        self.assertTrue(self.call(full_order(self.observation())))
        self.recheck()
        self.assertFalse(self.call(full_order(self.signed_readback(), credited=True)))
        self.assertEqual(self.record["status"], "reduction_verified")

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
        signed = self.signed_readback()
        signed["order"]["products"][-1].update(quantity=-2, totalGrossAmount="-21.00")
        signed["order"]["grossAmount"] = 13.00
        signed["receipt"]["rows"][-1].update(quantity=-2, amount_ore=-2100)
        signed["receipt"]["total_ore"] = 1300
        self.assertFalse(self.call(signed))
        self.assertEqual(self.record["status"], "reduction_readback")
        self.recheck()
        # Independently exercise both the existing receipt that omits the
        # target and the paired receipt that still displays the full credit.
        signed_pending = deepcopy(self.record)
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
        self.record = signed_pending
        signed["frame_id"] = self.record["frame"]["frame_id"]
        signed["observed_at"] = signed["address_observed_at"] = self.clock.return_value.isoformat()
        signed["effective_form"] = self.effective_form(signed, 0)
        self.assertFalse(self.call(signed))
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

    def terminal_receipt_with_unmodeled_lines(self, *, residual=False):
        if residual:
            value = self.signed_readback()
            value["order"]["products"][-1].update(quantity=-2, totalGrossAmount="-20.99")
            value["receipt"]["rows"][-1].update(quantity=-2, amount_ore=-2099)
            value["order"]["grossAmount"], value["receipt"]["total_ore"] = 13.01, 1301
            status, label = "delivered", "Levert"
        else:
            value = self.observation(readback=True)
            products, rows = value["order"]["products"], value["receipt"]["rows"]
            products[0].update(quantity=1, totalGrossAmount="10.50")
            rows[0].update(quantity=1)
            products.append(deepcopy(products[0]))
            rows.append(dict(rows[0]))
            status, label = "cancelled", "Kansellert"
        value["tracking"]["status"] = status
        value["receipt"]["terminal_status_label"] = label
        return value

    def test_terminal_receipt_can_close_an_unmodeled_ledger_without_claiming_the_reduction(self):
        self.dispatch()
        self.recheck()
        self.assertFalse(self.call(self.observation(readback=True)))
        self.assertEqual(self.record["reduction"]["last_readback"]["observed_target_quantity"], 2)
        self.recheck()
        pending = deepcopy(self.record)
        for residual in (False, True):
            with self.subTest(residual=residual):
                self.record = deepcopy(pending)
                value = self.terminal_receipt_with_unmodeled_lines(residual=residual)
                self.assertFalse(self.call(value))
                self.assertEqual(self.record["status"], "reduction_inactive")
                target = self.record["reduction"]
                self.assertFalse(target["result"]["quantity_change_verified"])
                self.assertEqual(target["result"]["refund"], "unknown")
                self.assertEqual(target["result"].get("original_dispatch_outcome", "unknown"), "unknown")
                self.assertEqual(target["result"]["evidence_scope"], "terminal_status_only")
                self.assertEqual(target["result"]["tracking"], value["tracking"]["status"])
                self.assertIsNone(target.get("last_readback", {}).get("observed_target_quantity"))
                self.assertNotIn("frame", self.record)
                with self.assertRaises(ValueError):
                    self.call(value)

        self.record = pending
        strong = self.signed_readback()
        strong["tracking"]["status"] = "delivered"
        strong["receipt"]["terminal_status_label"] = "Levert"
        self.assertFalse(self.call(strong))
        self.assertEqual(self.record["status"], "reduction_verified")
        self.assertTrue(self.record["reduction"]["result"]["quantity_change_verified"])
        self.assertEqual(self.record["reduction"]["result"]["refund"], "unknown")

    def test_terminal_fallback_requires_fresh_matching_order_context_and_raw_credit_rows(self):
        self.dispatch()
        stale = self.terminal_receipt_with_unmodeled_lines(residual=True)
        with self.assertRaises(ValueError):
            self.call(stale)
        self.recheck()
        value = self.terminal_receipt_with_unmodeled_lines(residual=True)
        missing_label = deepcopy(value)
        del missing_label["receipt"]["terminal_status_label"]
        invalid_observations = [
            missing_label, stale, {**value, "addresses": [{"id": 9, "isSelected": True}]},
            {**value, "order": {**value["order"], "orderNumber": "OTHER-123"}},
            {**value, "tracking": {**value["tracking"], "status": "paid_and_modifiable"}},
            {**value, "tracking": {**value["tracking"], "orderNumber": "OTHER-123"}},
        ]
        for changes in ({"terminal_status_label": "Kansellert"}, {"terminal_status_label": "Levert?"},
                        {"tab_id": "another-open-tab"}, {"browser_id": "another-browser"},
                        {"address_label": "Other fixture address"}, {"total_ore": 1302}):
            invalid_observations.append({**value, "receipt": {**value["receipt"], **changes}})
        contradictory_rows = deepcopy(value)
        contradictory_rows["receipt"]["rows"][-1]["amount_ore"] = -2100
        invalid_observations.append(contradictory_rows)
        larger_residual = deepcopy(value)
        larger_residual["order"]["products"][-1]["totalGrossAmount"] = "-20.98"
        larger_residual["receipt"]["rows"][-1]["amount_ore"] = -2098
        larger_residual["order"]["grossAmount"], larger_residual["receipt"]["total_ore"] = 13.02, 1302
        invalid_observations.append(larger_residual)
        invalid_observations.append({**value, "effective_form": self.effective_form(value, 1)})
        for invalid in invalid_observations:
            with self.subTest(receipt=invalid["receipt"]), self.assertRaises((ValueError, HouseholdError)):
                self.call(invalid)
            self.assertEqual(self.record["status"], "reduction_readback")
        active = self.observation(readback=True)
        active["receipt"]["terminal_status_label"] = "Levert"
        try:
            self.assertFalse(self.call(active))
        except (ValueError, HouseholdError):
            pass
        self.assertEqual(self.record["status"], "reduction_readback")
        self.call({"action": "review_order_reduction_archive", "review_digest": self.record["reduction"]["review_digest"]})
        with self.assertRaises((ValueError, HouseholdError)):
            self.call(self.terminal_receipt_with_unmodeled_lines(residual=True))
        self.assertEqual(self.record["status"], "reduction_readback")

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


    def mount_dispatched_reduction(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(cart, "DOT_WORKSPACE", root))
        self.state = root / "state"
        self.state.mkdir(mode=0o700)
        self.registry = cart.workspace_registry(self.state)
        self.ledger = self.registry / "ledger.json"
        self.issuing_build = {"source_commit": "a" * 40, "source_sha256": "b" * 64, "installed_runtime_sha256": "c" * 64}
        self.new_build = {**self.issuing_build, "source_commit": "d" * 40}
        self.mounted_step(self.intent)
        review = self.mounted_step(self.observation())
        self.mounted_step({"action": "approve_order_reduction", "review_digest": review["review_digest"],
                           "approved_credit_ore": 1050})
        self.submitted = self.observation()
        self.assertTrue(self.mounted_step(self.submitted)["dispatch"])

    def mounted_step(self, value, *, build=None):
        result = cart.run(self.state, self.registry, self.record["operation_id"], value, "plugin_fixture", build or self.issuing_build)
        if "hosted_request" in result:
            self.record["frame"] = result["hosted_request"]
        return result

    def test_legacy_readback_stays_guarded_until_compatible_installer_publication(self):
        self.mount_dispatched_reduction()
        self.clock.return_value += timedelta(minutes=1)
        # Even an expired dispatch is ineligible until the issuing build enters readback.
        with self.assertRaisesRegex(ValueError, "recheck"):
            cart.require_idle(self.state, check_target_later=True)
        self.mounted_step({"action": "recheck_order_reduction"})
        self.clock.return_value -= timedelta(minutes=1)
        with self.assertRaisesRegex(ValueError, "expire"):
            cart.require_idle(self.state, check_target_later=True)
        self.clock.return_value += timedelta(minutes=1)
        original = self.ledger.read_bytes()
        home = self.state.parent / "home"
        code = self.state.parent / "code"
        home.mkdir()
        code.mkdir()
        target = code / ("release-" + "e" * 32)
        target.mkdir()
        config, manifest = home / "config.json", home / "runtime.json"
        cart.write_json(config, {"household": "Fixture", "provider": "oda", "hosted_oda_plugin": "plugin_fixture"})
        cart.write_json(manifest, {"manager": "external", "hosted_oda_plugin": "plugin_fixture", "code_root": str(code),
                                   "paths": {"config": str(config), "state": str(self.state)}})
        with (patch.object(sys, "argv", ["install.py", "update", "--home", str(home)]),
              patch.object(install.os, "umask"), patch.object(install, "assert_stopped"),
              patch.object(install, "stage_release", return_value=target),
              patch.object(install, "offline", side_effect=RuntimeError("interrupted before publication"))):
            with self.assertRaisesRegex(ValueError, "compatible release"):
                install.main()
            (target / "hosted_oda_cart.py").write_bytes(Path(cart.__file__).read_bytes())
            with self.assertRaisesRegex(RuntimeError, "interrupted before publication"):
                install.main()
        self.assertEqual(self.ledger.read_bytes(), original)
        with self.assertRaisesRegex(ValueError, "original active"):
            self.mounted_step({"action": "recheck_order_reduction"}, build=self.new_build)

        published = {**cart.read_private(manifest), "release": str(target)}
        cart.write_json(manifest, published)
        (code / "current").symlink_to(target.name)
        maintenance, pending = home / "maintenance.json", home / "pending-install.json"
        cart.write_json(maintenance, {"candidate": str(target)})
        cart.write_json(pending, {"update_operation": {"format": 2, "id": "f" * 32, "candidate": str(target),
                       "candidate_identity": self.new_build, "phase": "published", "published_manifest": published}})
        with (patch.object(install, "candidate_identity", return_value=self.new_build),
              patch.object(install, "offline", return_value=nullcontext())):
            with patch.object(cart, "write_record", side_effect=RuntimeError("interrupted activation")):
                with self.assertRaisesRegex(RuntimeError, "interrupted activation"):
                    install.publish(published, manifest, home, None)
            self.assertEqual(self.ledger.read_bytes(), original)
            self.assertTrue(maintenance.exists() and pending.exists())
            install.publish(published, manifest, home, None)
        self.assertFalse(maintenance.exists() or pending.exists())
        self.assertFalse(self.mounted_step({"action": "recheck_order_reduction"}, build=self.new_build)["dispatch"])
        with self.assertRaisesRegex(ValueError, "compatible release"):
            cart.require_idle(self.state, target_program=code)
        with self.assertRaises(ValueError):
            cart.require_no_pending_write(self.state)

        review = self.mounted_step({"action": "status"})
        preview = {"action": "review_order_reduction_archive", "review_digest": review["review_digest"]}
        self.assertFalse(self.mounted_step(preview, build=self.new_build)["dispatch"])
        archived = self.mounted_step(self.archive_evidence(), build=self.new_build)["archive_review"]
        accept = {"action": "archive_order_reduction_unknown", "archive_digest": archived["archive_digest"],
                  "owner_accepted_unknown": True, "original_executor_stopped": True, "owner_confirmed_no_pending_payment": True}
        with self.assertRaisesRegex(ValueError, "recovery build"):
            self.mounted_step(accept, build={**self.new_build, "source_sha256": "e" * 64})
        self.assertFalse(self.mounted_step(accept, build=self.new_build)["dispatch"])
        with self.assertRaisesRegex(ValueError, "fresh evidence"):
            self.mounted_step(self.archive_evidence(), build=self.new_build)
        self.clock.return_value += timedelta(seconds=1)
        result = self.mounted_step(self.archive_evidence(), build=self.new_build)
        self.assertEqual(result["status"], "reduction_archived_unknown")
        self.assertFalse(result["dispatch"])
        self.assertEqual(result["result"]["original_dispatch_outcome"], "unknown")
        self.assertEqual(cart.read_private(self.ledger)["write_generation"], 1)

    def test_recovery_build_closes_original_signed_cancelled_receipt_without_another_permit(self):
        self.mount_dispatched_reduction()
        self.clock.return_value += timedelta(minutes=1)
        self.mounted_step({"action": "recheck_order_reduction"})
        stale = self.observation(readback=True)
        original = cart.read_private(self.ledger, cart.JOURNAL_LIMIT)
        target = original["current"]["reduction"]
        # Reproduce the old journal format even if newer issuers store additional proofs.
        legacy_fields = {"order_id", "product_id", "remaining_quantity", "review", "review_digest", "binding",
                         "expected_goods_sha256", "original_goods_sha256", "expected_effective_quantities",
                         "original_window", "review_expires_at", "dispatch_expires_at"}
        original["current"]["reduction"] = {field: target[field] for field in legacy_fields}
        cart.write_json(self.ledger, original)
        anchor = self.state.parent / cart.ANCHOR_NAME
        witness = self.state / cart.GENERATION_NAME
        authority = anchor.read_bytes(), witness.read_bytes()
        cart.require_idle(self.state, target_program=Path(cart.__file__).parent, activate_checkout=True)
        activated = cart.read_private(self.ledger, cart.JOURNAL_LIMIT)
        expected = deepcopy(original)
        expected["current"].pop("frame")
        expected["current"]["reduction_readback_build"] = None
        self.assertEqual(activated, expected)
        with self.assertRaisesRegex(ValueError, "still owns"):
            cart.run(self.state, self.registry, "00000000-0000-4000-8000-000000000002",
                     self.intent, "plugin_fixture", self.new_build)
        cart.write_json(self.ledger, {**activated, "write_generation": 0})
        with self.assertRaisesRegex(ValueError, "generation disagree"):
            self.mounted_step({"action": "recheck_order_reduction"}, build=self.new_build)
        cart.write_json(self.ledger, activated)
        for request in (stale, self.submitted, {"action": "approve_order_reduction"}, {"action": "abort"},
                        {"action": "defer"}, {"action": "recheck_checkout"}):
            with self.subTest(action=request["action"]), self.assertRaises(ValueError):
                self.mounted_step(request, build=self.new_build)
        self.assertEqual(cart.read_private(self.ledger, cart.JOURNAL_LIMIT), activated)
        opened = self.mounted_step({"action": "recheck_order_reduction"}, build=self.new_build)
        self.assertFalse(opened["dispatch"])
        self.assertEqual(opened["hosted_request"]["native_browser"]["action"], "read_order_reduction_receipt")
        self.assertEqual([row["tool"] for row in opened["hosted_request"]["tools"]],
                         ["get_delivery_addresses", "get_order", "order_tracking"])

        receipt = self.observation(readback=True)
        receipt["tracking"]["status"] = "cancelled"
        receipt["order"]["grossAmount"] = 23.5
        receipt["receipt"]["total_ore"] = 2350
        products = receipt["order"]["products"]
        products.append({**products[0], "quantity": -1, "totalGrossAmount": "-10.50"})
        rows = receipt["receipt"]["rows"]
        for row, amount in zip(rows, (2100, 1300)):
            row.update(product_id=None, amount_ore=amount)
        rows.append({**rows[0], "quantity": -1, "amount_ore": -1050, "label": "Fjernet"})
        for value in (stale, {**receipt, "addresses": [{"id": 8, "isSelected": True}]},
                      {**receipt, "receipt": {**receipt["receipt"], "tab_id": "unrelated-tab"}},
                      {**receipt, "receipt": {**receipt["receipt"], "browser_id": "other-browser"}}):
            with self.assertRaises(ValueError):
                self.mounted_step(value, build=self.new_build)
        with self.assertRaisesRegex(ValueError, "recovery build"):
            self.mounted_step(receipt, build={**self.new_build, "source_sha256": "e" * 64})
        result = self.mounted_step(receipt, build=self.new_build)
        self.assertEqual(result["status"], "reduction_inactive")
        self.assertFalse(result["dispatch"] or result["result"]["quantity_change_verified"])
        self.assertEqual(result["result"]["refund"], "unknown")
        self.assertEqual(result["source_commit"], self.issuing_build["source_commit"])
        self.assertEqual(cart.read_private(self.ledger), {**original, "current": None})
        self.assertEqual((anchor.read_bytes(), witness.read_bytes()), authority)
        cart.require_no_pending_write(self.state)
        with self.assertRaises(ValueError):
            self.mounted_step(self.submitted, build=self.new_build)


if __name__ == "__main__":
    unittest.main()

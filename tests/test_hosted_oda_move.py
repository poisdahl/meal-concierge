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
import hosted_oda_reduction as reduction
from hosted_oda_reduction import form_url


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
                                            "quantity": row["quantity"], "uncreditedQuantity": row["quantity"], "totalGrossAmount": price}
                                           for row, price in zip(rows, ["21.00", "13.00"])]}, "receipt": receipt}
        if kind in {"readback", "discard"}:
            receipt["original_tab_retired"] = False
            if kind == "discard":
                receipt["no_active_draft"] = True
            return response
        receipt["modifiable_until"] = "2030-04-07T12:00:00+02:00"
        native = self.record["frame"]["native_browser"]
        calendar_preflight = native["action"] == "read_order_move_calendar"
        if kind == "checkout" or calendar_preflight:
            receipt["tab_id"] = "fixture-read-tab"
        href = f"{move.CHECKOUT_URL}?modal=fixture-value&modal-id=fixture-opaque&modal-screen=fixture%2Fscreen&orderNumber={order_id}"
        response["receipt_observed_at"] = stamp
        response["home_card"] = {
            "url": "https://oda.com/no/", "browser_id": receipt["browser_id"], "tab_id": receipt["tab_id"],
            "address_edit_path": receipt["address_edit_path"], "observed_at": stamp,
            "receipt_link": {"href": receipt["url"], "visible_count": 1, "in_article": True},
            "menu_button": {"label": "Vis mulige handlinger", "visible_count": 1, "in_same_article": True,
                            "enabled": True, "has_popup": "menu", "expanded_before": False, "expanded_after": True},
            "visible_menu_count": 1,
            "entry": {"label": "Endre leveringstid", "visible_count": 1, "role": "menuitem", "enabled": True,
                      "in_visible_menu": True, "href": href},
        }
        if kind == "offer":
            response.update(slot_arguments={"delivery_address_id": 7, "delivery_date": "2030-04-09"},
                            slots={"deliveryDate": "2030-04-09", "slots": [{"id": 4, "price": "kr\u00a00",
                                   "openDatetime": "2030-04-09T10:00:00+02:00", "closeDatetime": "2030-04-09T12:00:00+02:00",
                                   "cutoffTime": "2030-04-08T19:00:00+02:00", "isSelected": False,
                                   "isFull": False, "isUnavailable": False}]})
            if calendar_preflight:
                response["calendar"] = {
                    "url": native["url"], "browser_id": "fixture-browser", "tab_id": "fixture-tab",
                    "address_edit_path": receipt["address_edit_path"], "ready_at": stamp, "observed_at": stamp,
                    "selection_dispatched": False,
                    "dialog_heading": "Bytt leveringstid", "dialog_count": 1, "table_count": 1,
                    "date_column_count": 1, "time_row_count": 1, "cell_button_count": 1,
                    "delivery_date": "2030-04-09", "delivery_display": "10 - 12", "price_text": "kr 0 Laveste pris", "price_ore": 0,
                    "enabled": True, "unobscured": True,
                }
        if kind == "checkout":
            response["checkout"] = {"url": move.addition_url(order_id), "browser_id": "fixture-browser", "tab_id": "fixture-tab", "observed_at": stamp,
                                    "address_label": "Synthetic address", "delivery_date": "2030-04-09", "delivery_display": "10–12",
                                    "only_delivery": True, "added_lines": 0, "removed_lines": 0, "blocking_prompt": False,
                                    "amounts": {"original_minor": 3400, "original_count": 3, "combined_minor": 3400,
                                                "combined_count": 3, "payable_minor": 0},
                                    "payment": {"method": "saved_card", "selected": True, "masked_card": "•••• 0001"},
                                    "control": {"label": "Bekreft og betal 0,00 NOK", "enabled": True, "count": 1, "unobscured": True}}
        return response

    def step(self, value):
        return move.advance(self.record, value, self.key)

    def credited_observation(self, kind="offer", *, changed=False):
        value = self.observation(kind, changed=changed)
        receipt, order = value["receipt"], value["order"]
        receipt["total_ore"], order["grossAmount"] = 3090, 30.90
        # The paid receipt keeps the original two packages and original line
        # amounts. Only the order total and effective quantities reflect the credit.
        order["products"][0].update(uncreditedQuantity=1, totalGrossAmount="35.80")
        value["effective_form"] = {"url": form_url(self.intent["order_id"]), "browser_id": receipt["browser_id"],
                                   "tab_id": receipt["tab_id"], "observed_at": value["observed_at"],
                                   "unstaged": True, "credit_ore": 0,
                                   "rows": [{"name": row["name"], "quantity": 1} for row in receipt["rows"]]}
        if kind == "checkout":
            value["checkout"]["amounts"].update(original_minor=3090, original_count=2, combined_minor=3090, combined_count=2)
        return value

    def dispatch_credited_move(self, observation=None):
        observation = observation or self.credited_observation
        self.assertFalse(self.step(observation()))
        target = self.record["move"]
        self.assertEqual(target["baseline"]["effective_quantities"], {"101": 1, "102": 1})
        self.step({"action": "approve_order_move_slot", "offer_digest": target["offer_digest"], "approved_calendar_fee_ore": 0})
        no_form = observation()
        del no_form["effective_form"]
        with self.assertRaisesRegex(ValueError, "effective quantity"):
            self.step(no_form)
        self.assertTrue(self.step(observation()))
        self.tick()
        self.step({"action": "recheck_order_move"})
        raw = observation("checkout")
        raw["checkout"]["amounts"].update(original_count=3, combined_count=3)
        with self.assertRaisesRegex(ValueError, "changed goods"):
            self.step(raw)
        self.step(observation("checkout"))
        self.step({"action": "approve_order_move", "review_digest": target["review_digest"],
                   "approved_payable_ore": 0, "approved_total_ore": 3090})
        conflicting = observation("checkout")
        conflicting["order"]["products"][0]["uncreditedQuantity"] = 2
        with self.assertRaisesRegex(ValueError, "effective quantity"):
            self.step(conflicting)
        final = observation("checkout")
        del final["order"]["products"][0]["uncreditedQuantity"]
        self.assertTrue(self.step(final))
        self.assertEqual(self.record["frame"]["native_browser"]["tab_id"], "fixture-tab")

    def test_move_after_signed_credit_binds_raw_history_active_counts_and_checkout(self):
        def observation(kind="offer", *, changed=False):
            value = self.credited_observation(kind, changed=changed)
            value["order"]["products"].append({"product": {"id": 101, "name": "Synthetic oats"},
                                               "quantity": -1, "totalGrossAmount": "-17.90"})
            value["receipt"]["rows"] = [
                {"product_id": None, "name": "Synthetic oats", "quantity": 2, "amount_ore": 3580},
                {"product_id": None, "name": "Synthetic pears", "quantity": 1, "amount_ore": 1300},
                {"product_id": None, "name": "Synthetic oats", "quantity": -1, "amount_ore": -1790, "label": "Fjernet"},
            ]
            return value

        self.dispatch_credited_move(observation)
        self.tick()
        self.step({"action": "recheck_order_move"})
        changed = observation("readback", changed=True)
        # Same effective goods and prices, different original purchase/credit.
        changed["order"]["products"][0]["totalGrossAmount"] = "35.81"
        changed["order"]["products"][-1]["totalGrossAmount"] = "-17.91"
        changed["receipt"]["rows"][0]["amount_ore"] = 3581
        changed["receipt"]["rows"][-1]["amount_ore"] = -1791
        self.assertFalse(self.step(changed))
        self.assertEqual(self.record["status"], "move_readback")
        self.step({"action": "recheck_order_move"})
        exact = observation("readback", changed=True)
        for line in exact["order"]["products"]:
            line.pop("uncreditedQuantity", None)
        self.assertFalse(self.step(exact))
        self.assertEqual(self.record["status"], "move_verified")

    def test_verified_reduction_then_move_keeps_immutable_receipt_and_active_counts(self):
        intent = {"action": reduction.START, "order_id": self.intent["order_id"], "authorized_addresses": self.addresses,
                  "product_id": 101, "remaining_quantity": 1}
        record = {**reduction.begin(intent, self.account), "plugin_id": "fixture", "operation_id": str(uuid.uuid4())}
        record["frame"] = reduction.frame(record)
        value = self.observation("readback")
        receipt = value["receipt"]
        receipt["total_ore"], value["order"]["grossAmount"] = 4880, 48.80
        value["order"]["products"][0]["totalGrossAmount"] = "35.80"
        del receipt["original_tab_retired"]
        receipt.update(modifiable_until=None, remove_items_url=form_url(intent["order_id"]))
        value.update(action="observe_order_reduction", frame_id=record["frame"]["frame_id"],
                     form={"url": receipt["remove_items_url"], "browser_id": receipt["browser_id"], "tab_id": receipt["tab_id"],
                           "initial_observed_at": value["observed_at"], "credit_ore": 1790, "dialog_count": 1, "warnings": [],
                           "dialog_text": ("Er du sikker på at du vil fjerne disse varene fra bestillingen din? "
                                           "Endringene vil vises i ordresammendraget. "
                                           "Prisen på de fjernede varene blir trukket fra totalen nederst på bestillingen. "
                                           "Fjern varer Avbryt"),
                           "control": {"label": "Fjern varer", "count": 1, "enabled": True, "unobscured": True},
                           "rows": [{"name": row["name"], "initial_quantity": row["quantity"], "selected_quantity": 1}
                                    for row in receipt["rows"]]})
        self.assertFalse(reduction.advance(record, value, self.key))
        self.assertFalse(reduction.advance(record, {"action": "approve_order_reduction", "approved_credit_ore": 1790,
                                                    "review_digest": record["reduction"]["review_digest"]}, self.key))
        value["frame_id"] = record["frame"]["frame_id"]
        self.assertTrue(reduction.advance(record, value, self.key))
        self.tick()
        reduction.advance(record, {"action": "recheck_order_reduction"}, self.key)
        reduced = self.credited_observation("readback")
        reduced.update(action="observe_order_reduction", frame_id=record["frame"]["frame_id"])
        self.assertFalse(reduction.advance(record, reduced, self.key))
        self.assertEqual(record["status"], "reduction_verified")
        self.dispatch_credited_move()
        self.tick()
        self.step({"action": "recheck_order_move"})
        missing = self.credited_observation("readback", changed=True)
        del missing["effective_form"]
        self.assertFalse(self.step(missing))
        self.assertEqual(self.record["status"], "move_readback")
        self.step({"action": "recheck_order_move"})
        self.assertFalse(self.step(self.credited_observation("readback", changed=True)))
        self.assertEqual(self.record["status"], "move_verified")

    def test_credited_move_archive_requires_original_effective_and_historical_goods(self):
        self.dispatch_credited_move()
        self.tick()
        target = self.record["move"]
        self.step({"action": "review_order_move_archive", "review_digest": target["review_digest"]})
        def evidence():
            value = self.credited_observation("readback")
            value["merchant_status"] = self.archive_evidence()["merchant_status"]
            return value
        response = evidence()
        response["order"]["products"][0]["totalGrossAmount"] = "10.50"
        with self.assertRaisesRegex(ValueError, "original Oda order"):
            self.step(response)
        response = evidence()
        response["effective_form"]["rows"][0]["quantity"] = 2
        with self.assertRaisesRegex(ValueError, "effective quantity"):
            self.step(response)
        self.assertFalse(self.step(evidence()))
        self.step({"action": "archive_order_move_unknown", "archive_digest": target["archive_review"]["archive_digest"],
                   "owner_accepted_unknown": True, "original_executor_stopped": True, "owner_confirmed_no_pending_payment": True})
        self.tick(1)
        self.assertFalse(self.step(evidence()))
        self.assertEqual(self.record["status"], "move_archived_unknown")

    def test_credited_move_form_is_complete_same_order_and_current_before_home(self):
        for field, value in (("tab_id", "other-tab"), ("browser_id", "other-browser"),
                             ("url", form_url("OTHER")), ("credit_ore", 1), ("unstaged", False)):
            with self.subTest(field=field):
                obs = self.credited_observation()
                obs["effective_form"][field] = value
                with self.assertRaisesRegex(ValueError, "unstaged effective-quantity"):
                    self.step(obs)
        for rows in ([{"name": "Synthetic oats", "quantity": 1}],
                     [{"name": "Synthetic oats", "quantity": 1}, {"name": "Other", "quantity": 1}],
                     [{"name": "Synthetic oats", "quantity": 1}, {"name": "Synthetic pears", "quantity": 2}]):
            with self.subTest(rows=rows):
                obs = self.credited_observation()
                obs["effective_form"]["rows"] = rows
                with self.assertRaises(ValueError):
                    self.step(obs)
        self.step(self.credited_observation())
        self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                   "approved_calendar_fee_ore": 0})
        obs = self.credited_observation()
        self.tick(55)
        obs["calendar"]["observed_at"] = obs["home_card"]["observed_at"] = obs["observed_at"] = self.clock.return_value.isoformat()
        with self.assertRaisesRegex(ValueError, "expired"):
            self.step(obs)
        obs["receipt_observed_at"] = obs["observed_at"]
        with self.assertRaisesRegex(ValueError, "unstaged effective-quantity"):
            self.step(obs)
        obs = self.credited_observation()
        obs["effective_form"]["observed_at"] = (self.clock.return_value + timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "unstaged effective-quantity"):
            self.step(obs)
        self.assertEqual(self.record["status"], "move_slot_preflight")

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

    def test_fresh_outer_reply_cannot_extend_an_old_home_card_or_checkout(self):
        self.assertFalse(self.step(self.observation()))
        self.assertFalse(self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                                    "approved_calendar_fee_ore": 0}))
        old_card = self.observation()
        self.tick(80)
        old_card["observed_at"] = self.clock.return_value.isoformat()
        with self.assertRaisesRegex(ValueError, "expired"):
            self.step(old_card)
        old_card["calendar"]["observed_at"] = old_card["home_card"]["observed_at"] = old_card["observed_at"]
        with self.assertRaisesRegex(ValueError, "expired"):
            self.step(old_card)  # A fresh card cannot extend the underlying quantity and total proof.
        self.assertEqual(self.record["status"], "move_slot_preflight")
        self.assertTrue(self.step(self.observation()))
        self.tick()
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        self.assertFalse(self.step(self.observation("checkout")))
        self.assertFalse(self.step({"action": "approve_order_move", "review_digest": self.record["move"]["review_digest"],
                                    "approved_payable_ore": 0, "approved_total_ore": 3400}))
        old_checkout = self.observation("checkout")
        self.tick(80)
        old_checkout["observed_at"] = self.clock.return_value.isoformat()
        with self.assertRaisesRegex(ValueError, "expired"):
            self.step(old_checkout)
        self.assertEqual(self.record["status"], "move_preflight")

    def test_live_homepage_menu_label_is_bound_to_the_approved_slot(self):
        label = "Velg annen leveringstid"
        self.assertIn(label, self.record["frame"]["native_browser"]["entry_labels"])
        actual = self.observation()
        actual["home_card"]["entry"]["label"] = label
        self.assertFalse(self.step(actual))
        self.assertFalse(self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                                    "approved_calendar_fee_ore": 0}))
        original_label = self.observation()
        with self.assertRaisesRegex(ValueError, "approved Oda slot offer or original order changed"):
            self.step(original_label)
        rechecked = self.observation()
        rechecked["home_card"]["entry"]["label"] = label
        self.assertTrue(self.step(rechecked))
        self.assertEqual(self.record["frame"]["native_browser"]["entry_label"], label)

    def test_slow_calendar_preload_preserves_the_short_one_click_grant(self):
        offer = self.observation()
        href = offer["home_card"]["entry"]["href"]
        self.assertFalse(self.step(offer))
        self.assertNotIn(href, str(move.view(self.record)))
        self.assertFalse(self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                                    "approved_calendar_fee_ore": 0}))
        frame = self.record["frame"]["native_browser"]
        self.assertEqual((frame["action"], frame["url"], frame["tab_id"]), ("read_order_move_calendar", href, "fixture-tab"))
        self.assertTrue(frame["separate_read_tab"])
        self.assertIs(frame["select_slot"], False)
        self.assertNotIn("stage_expires_at", self.record["move"])
        self.tick(125)  # Rendering outlives the first read frame, with no slot click.
        self.assertFalse(self.step({"action": "retry_read"}))
        self.assertEqual(self.record["frame"]["native_browser"], frame)
        ready = self.clock.return_value.isoformat()  # Re-observe the already loaded calendar.
        self.tick(55)
        fresh = self.observation()
        fresh["calendar"]["ready_at"] = ready
        self.assertNotEqual(fresh["receipt"]["tab_id"], frame["tab_id"])
        self.assertTrue(self.step(fresh))
        permit = self.record["frame"]
        self.assertTrue(permit["native_browser"]["require_open_calendar"])
        self.assertEqual(permit["native_browser"]["calendar_cell"], {"delivery_date": "2030-04-09",
                                                                     "delivery_display": "10 - 12", "price_ore": 0,
                                                                     "price_text": "kr 0 Laveste pris"})
        self.assertEqual(move.hosted_oda.response_time(permit["expires_at"]), self.clock.return_value + timedelta(seconds=45))
        with self.assertRaises(ValueError):
            self.step({"action": "retry_read"})

    def test_calendar_preflight_rejects_other_orders_tabs_cells_prices_and_stale_reads(self):
        self.step(self.observation())
        self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                   "approved_calendar_fee_ore": 0})
        obs = self.observation()
        stale = (self.clock.return_value - timedelta(seconds=1)).isoformat()
        later = (self.clock.return_value + timedelta(seconds=1)).isoformat()
        changes = {"url": obs["calendar"]["url"].replace("FAKE-123", "OTHER"), "tab_id": obs["receipt"]["tab_id"],
                   "browser_id": "other", "address_edit_path": "/no/account/delivery/edit/9/", "dialog_heading": "Other",
                   "dialog_count": 2, "table_count": 0, "date_column_count": 2, "time_row_count": 2, "cell_button_count": True,
                   "delivery_date": "2030-04-10", "delivery_display": "07 – 13", "price_ore": 1, "enabled": False,
                   "unobscured": False, "observed_at": stale, "selection_dispatched": True}
        for field, change in [*changes.items(), ("ready_at", stale), ("ready_at", later), ("price_ore", False),
                              ("price_text", "kr 2 Laveste pris"), ("price_text", "kr 0 pluss gebyr"),
                              ("price_text", "kr 0 kr 49")]:
            with self.subTest(field=field, change=change):
                bad = deepcopy(obs)
                bad["calendar"][field] = change
                with self.assertRaisesRegex(ValueError, "visible target cell"):
                    self.step(bad)
        for field in ("browser_id", "tab_id", "address_edit_path"):
            bad = deepcopy(obs)
            bad["receipt"][field] = bad["home_card"][field] = ("fixture-tab" if field == "tab_id" else "other")
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.step(bad)
        del obs["calendar"]
        with self.assertRaises(ValueError):
            self.step(obs)
        self.assertNotIn("stage_expires_at", self.record["move"])

    def test_prior_approved_offer_preserves_its_original_issuing_route(self):
        self.step(self.observation())
        target = self.record["move"]
        del target["calendar_url"]  # An offer journal produced before calendar preloading.
        self.step({"action": "approve_order_move_slot", "offer_digest": target["offer_digest"], "approved_calendar_fee_ore": 0})
        native = self.record["frame"]["native_browser"]
        self.assertEqual(native["action"], "read_order_move_offer")
        self.assertFalse(native["separate_read_tab"])
        original = self.observation()
        self.assertNotIn("calendar", original)
        self.assertTrue(self.step(original))
        self.assertNotIn("calendar_cell", self.record["frame"]["native_browser"])

    def test_calendar_cell_matches_only_one_available_provider_id_at_oslo_time_and_fee(self):
        self.step(self.observation())
        self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                   "approved_calendar_fee_ore": 0})
        value = self.observation()
        slots = value["slots"]["slots"]
        duplicate = {**slots[0], "id": 9, "openDatetime": "2030-04-09T08:00:00Z", "closeDatetime": "2030-04-09T10:00:00Z"}
        slots.append(duplicate)
        for fee in ("kr\u00a00", "price unavailable"):
            with self.subTest(fee=fee):
                duplicate["price"] = fee
                with self.assertRaisesRegex(ValueError, "exactly one available Oda slot"):
                    self.step(value)
                self.assertNotIn("stage_expires_at", self.record["move"])
        duplicate["price"] = "kr\u00a010"
        self.assertTrue(self.step(value))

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

    def test_home_card_requires_same_account_receipt_unique_controls_and_fresh_reads(self):
        old = self.observation()
        del old["home_card"]
        old["receipt"]["delivery_change_available"] = True
        with self.assertRaises(ValueError):
            self.step(old)
        before = (self.clock.return_value - timedelta(seconds=1)).isoformat()
        after = (self.clock.return_value + timedelta(seconds=1)).isoformat()
        changes = [
            ("", "url", "https://oda.com/no/account/orders/"), ("", "tab_id", "other-tab"),
            ("", "browser_id", "other-browser"), ("", "address_edit_path", "/no/account/delivery/edit/8/"),
            ("", "observed_at", after), ("receipt_link", "href", "https://oda.com/no/account/orders/OTHER/"),
            ("receipt_link", "visible_count", 2), ("receipt_link", "in_article", False),
            ("menu_button", "in_same_article", False), ("menu_button", "label", "Andre handlinger"),
            ("menu_button", "enabled", False), ("menu_button", "has_popup", "dialog"),
            ("menu_button", "expanded_before", True), ("menu_button", "visible_count", True),
            ("", "visible_menu_count", 2), ("entry", "visible_count", 0), ("entry", "in_visible_menu", False),
            ("entry", "role", "link"), ("entry", "enabled", False), ("entry", "label", "Avbryt"),
        ]
        for nested, key, changed in changes:
            with self.subTest(nested=nested, key=key, changed=changed):
                obs = self.observation()
                card = obs["home_card"]
                (card[nested] if nested else card)[key] = changed
                with self.assertRaises(ValueError):
                    self.step(obs)
        for stamp in (before, after):
            obs = self.observation()
            obs["receipt_observed_at"] = stamp
            with self.assertRaises(ValueError):
                self.step(obs)
        self.assertEqual(self.record["status"], "move_read")

    def test_stage_uses_exact_current_entry_and_rejects_unreviewed_or_unscoped_urls(self):
        obs = self.observation()
        href = obs["home_card"]["entry"]["href"]
        for invalid in (move.addition_url(self.intent["order_id"]), href.replace("oda.com", "oda.com.invalid"),
                        href.replace("oda.com", "user@oda.com"), href.replace("/confirm/", "/cart/"),
                        href.replace("FAKE-123", "OTHER"), href + "#part", href + "&extra=1",
                        href.replace("modal-screen", "modal-id"), href.replace("fixture-opaque", ""),
                        href.replace("fixture-opaque", "%0A"), href.replace("fixture%2Fscreen", "%XX")):
            with self.subTest(invalid=invalid):
                obs["home_card"]["entry"]["href"] = invalid
                with self.assertRaises(ValueError):
                    self.step(obs)
        obs["home_card"]["entry"]["href"] = href
        self.step(obs)
        self.step({"action": "approve_order_move_slot", "offer_digest": self.record["move"]["offer_digest"],
                   "approved_calendar_fee_ore": 0})
        preflight = self.observation()
        entry = preflight["home_card"]["entry"]
        entry["href"] = href.replace("fixture-opaque", "changed")
        with self.assertRaisesRegex(ValueError, "offer or original order changed"):
            self.step(preflight)
        base, query = href.split("?", 1)
        entry["href"] = base + "?" + "&".join(reversed(query.split("&")))
        self.assertTrue(self.step(preflight))
        permit = self.record["frame"]["native_browser"]
        self.assertEqual(permit["url"], href)  # The open work tab retains the originally verified merchant URL.
        self.assertEqual(permit["checkout_url"], move.addition_url(self.intent["order_id"]))
        self.assertEqual(permit["dialog_heading"], "Bytt leveringstid")

    def test_review_and_final_read_preserve_original_staged_checkout(self):
        self.stage()
        self.tick()
        self.step({"action": "recheck_order_move"})
        frame = self.record["frame"]["native_browser"]
        self.assertTrue(frame["separate_read_tab"])
        self.assertEqual(frame["tab_id"], "fixture-tab")
        for change in ("using_work_tab", "different_browser", "checkout_moved", "checkout_first"):
            with self.subTest(change=change):
                obs = self.observation("checkout")
                if change == "using_work_tab":
                    obs["home_card"]["tab_id"] = obs["receipt"]["tab_id"] = frame["tab_id"]
                elif change == "different_browser":
                    obs["home_card"]["browser_id"] = obs["receipt"]["browser_id"] = "different"
                elif change == "checkout_moved":
                    obs["checkout"]["tab_id"] = obs["receipt"]["tab_id"]
                else:
                    obs["checkout"]["observed_at"] = (self.clock.return_value - timedelta(seconds=1)).isoformat()
                with self.assertRaises(ValueError):
                    self.step(obs)
        self.step(self.observation("checkout"))
        self.step({"action": "approve_order_move", "review_digest": self.record["move"]["review_digest"],
                   "approved_payable_ore": 0, "approved_total_ore": 3400})
        reviewed = self.observation("checkout")
        drift = deepcopy(reviewed)
        drift["home_card"]["entry"]["href"] = drift["home_card"]["entry"]["href"].replace("fixture-opaque", "changed")
        with self.assertRaisesRegex(ValueError, "quote changed"):
            self.step(drift)
        form = {"url": form_url(self.intent["order_id"]), "browser_id": frame["browser_id"], "tab_id": frame["tab_id"],
                "observed_at": reviewed["observed_at"], "unstaged": True, "credit_ore": 0,
                "rows": [{key: row[key] for key in ("name", "quantity")} for row in reviewed["receipt"]["rows"]]}
        reviewed["effective_form"] = form
        for line in reviewed["order"]["products"]:
            del line["uncreditedQuantity"]
        with self.assertRaisesRegex(ValueError, "unstaged effective-quantity form"):
            self.step(reviewed)
        form["tab_id"] = reviewed["receipt"]["tab_id"]
        self.assertTrue(self.step(reviewed))
        self.assertTrue(self.record["move"]["original_effective_verified"])
        self.assertEqual(self.record["frame"]["native_browser"]["tab_id"], frame["tab_id"])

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

    def delivered_receipt_with_split_purchase(self):
        value = self.observation("readback", changed=True)
        products, rows = value["order"]["products"], value["receipt"]["rows"]
        products[0].update(quantity=1, uncreditedQuantity=1, totalGrossAmount="10.50")
        rows[0].update(quantity=1)
        products.append(deepcopy(products[0]))
        rows.append(dict(rows[0]))
        value["tracking"]["status"] = "delivered"
        value["receipt"]["terminal_status_label"] = "Levert"
        return value

    def test_explicit_terminal_order_cannot_verify_a_move_with_an_unmodeled_purchase(self):
        self.submit()
        self.tick()
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        value = self.delivered_receipt_with_split_purchase()
        for tracking, label in (("shipped", "Levert"), ("delivered", "Kansellert")):
            invalid = deepcopy(value)
            invalid["tracking"]["status"], invalid["receipt"]["terminal_status_label"] = tracking, label
            with self.subTest(tracking=tracking, label=label), self.assertRaises(ValueError):
                self.step(invalid)
        self.assertFalse(self.step(value))
        self.assertEqual(self.record["status"], "move_inactive")
        self.assertFalse(self.record["move"]["result"]["delivery_change_verified"])
        self.assertEqual(self.record["move"]["result"]["payment_adjustment"], "unknown")
        self.assertEqual(self.record["move"]["result"]["evidence_scope"], "terminal_status_only")
        self.assertNotIn("frame", self.record)

    def test_stage_only_move_has_no_terminal_fallback_after_cutoff(self):
        self.stage()
        self.clock.return_value = datetime.fromisoformat(self.record["move"]["baseline"]["cutoff_at"])
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        self.assertEqual(self.record["status"], "move_readback")
        self.assertNotIn("dispatch_expires_at", self.record["move"])
        with self.assertRaises(ValueError):
            self.step(self.delivered_receipt_with_split_purchase())
        self.assertEqual(self.record["status"], "move_readback")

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

    def test_new_move_requires_effective_goods_throughout(self):
        offer = self.observation()
        del offer["order"]["products"][0]["uncreditedQuantity"]
        with self.assertRaisesRegex(ValueError, "effective quantity"):
            self.step(offer)
        self.stage()
        self.tick()
        self.step({"action": "recheck_order_move"})
        self.step(self.observation("checkout"))
        target = self.record["move"]
        self.step({"action": "approve_order_move", "review_digest": target["review_digest"],
                   "approved_payable_ore": 0, "approved_total_ore": 3400})
        preflight = self.observation("checkout")
        del preflight["order"]["products"][0]["uncreditedQuantity"]
        with self.assertRaisesRegex(ValueError, "effective quantity"):
            self.step(preflight)
        self.assertTrue(self.step(self.observation("checkout")))
        self.tick()
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        missing = self.observation("readback", changed=True)
        del missing["order"]["products"][0]["uncreditedQuantity"]
        self.assertFalse(self.step(missing))
        self.assertEqual(self.record["status"], "move_readback")

    def test_legacy_move_without_effective_counts_still_reconciles(self):
        self.submit()
        target = self.record["move"]
        del target["calendar_url"]
        del target["baseline"]["effective_quantities"]
        target["original_effective_verified"] = False
        self.tick()
        with self.assertRaisesRegex(ValueError, "original effective quantity"):
            self.step({"action": "review_order_move_archive", "review_digest": target["review_digest"]})
        self.assertFalse(self.step({"action": "recheck_order_move"}))
        immutable = self.observation("readback", changed=True)
        for item in immutable["order"]["products"]:
            del item["uncreditedQuantity"]
        self.assertFalse(self.step(immutable))
        self.assertEqual(self.record["status"], "move_verified")

"""Managed delivery writes use synthetic retailers and private temporary state."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import HouseholdError, StateStore
from retail_mcp import RetailMcpClient
from service import Application
from test_meal_concierge import CONFIG, FakeBrowser, FakeMeny, FakeOda


class DeliveryRecoveryTests(unittest.TestCase):
    def fixture(self, provider="oda"):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = StateStore(Path(temp), {**CONFIG, "provider": provider})
        self.shop = FakeMeny() if provider == "meny" else FakeOda()
        self.address = 7
        self.cutoff = None
        self.lose_reply = True
        self.selected = {"operation": "delivery", "action": "select", "operation_id": "reservation",
                         "slot_ref": f"{provider}:2026-09-12:77"}
        self.reconcile = {"operation": "delivery", "action": "reconcile", "operation_id": "reservation"}
        for slot in self.shop.delivery_slots["slots"]:
            slot["slot_ref"] = slot["slot_ref"].replace("oda:", provider + ":")
        self.shop.delivery_displays = {k.replace("oda:", provider + ":"): v for k, v in self.shop.delivery_displays.items()}
        call = self.shop.call
        self.shop.cart["id"] = "original"

        def retailer(tool, arguments, **kwargs):
            if tool == "get_delivery_addresses":
                return {"result": [{"id": self.address, "isSelected": True, "address": self.shop.cart["deliveryAddress"]}]}
            if tool == "select_delivery_slot":
                pending = self.store.read()["pending_delivery_selection"]
                self.assertTrue(pending["operation_id"])
                if "operation_id" in self.selected:
                    self.assertEqual(pending["operation_id"], self.selected["operation_id"])
                self.assertEqual(pending["candidate"]["slot_ref"], self.selected["slot_ref"])
                if provider == "meny":
                    arguments = {"delivery_slot_id": pending["candidate"]["provider_slot_id"]}
                elif "is_unattended_delivery" in arguments:
                    self.shop.cart["isUnattendedDelivery"] = arguments["is_unattended_delivery"]
                reply = call(tool, arguments, **kwargs)
                if self.lose_reply:
                    raise HouseholdError("lost acknowledgement")
                return reply
            reply = call(tool, arguments, **kwargs)
            if tool == "get_delivery_slots" and self.cutoff:
                reply["booking_cutoffs"] = {self.selected["slot_ref"]: self.cutoff}
            return reply

        self.shop.call = retailer
        self.restart()

    def restart(self):
        self.store = StateStore(self.store.directory, self.store.config)
        self.app = Application(self.store, self.shop, FakeBrowser())
        self.app._now = lambda: datetime(2026, 9, 4, 7, tzinfo=timezone.utc)

    def writes(self):
        return sum(tool == "select_delivery_slot" for tool, _ in self.shop.calls)

    def lose(self):
        with self.assertRaisesRegex(HouseholdError, "lost acknowledgement") as failure:
            self.app.handle(self.selected)
        self.assertTrue(failure.exception.outcome_unknown)
        self.restart()
        self.assertEqual(self.writes(), 1)

    def test_managed_providers_hold_one_claim_and_replay_one_receipt(self):
        for provider in ("oda", "mathem", "meny"):
            with self.subTest(provider=provider):
                self.fixture(provider)
                self.lose()
                status = self.app.handle({"operation": "status", "response_view": "agent"})["workflow"]
                self.assertEqual(status["delivery_status"], "outcome_unknown")
                self.assertEqual(status["next_action"]["arguments"], {"action": "reconcile", "operation_id": "reservation"})
                for request in (self.selected, {**self.selected, "operation_id": "new"},
                                {**self.reconcile, "operation_id": "other"}, {"operation": "checkout"},
                                {"operation": "orders", "action": "change_begin", "order_id": "99"},
                                {"operation": "cart", "action": "change"}, {"operation": "products", "action": "apply"}):
                    with self.assertRaises(HouseholdError):
                        self.app.handle(request)
                result = self.app.handle(self.reconcile)
                self.assertTrue(result["target_observed"])
                self.assertEqual(result["dispatch_outcome"], "unknown")
                self.assertFalse(result["retry_allowed"])
                self.restart()
                self.assertNotIn("pending_delivery_selection", self.store.read())
                self.assertEqual(self.store.read()["delivery_selection"]["slot"], result["selected"])
                reads = len(self.shop.calls)
                for request in (self.selected, self.reconcile):
                    self.assertTrue(self.app.handle(request)["historical"])
                with self.assertRaises(HouseholdError):
                    self.app.handle({**self.selected, "slot_ref": "different"})
                self.assertEqual(len(self.shop.calls), reads)
                self.assertEqual(self.writes(), 1)

    def test_cart_address_and_unattended_must_be_verified_before_release(self):
        self.fixture()
        self.selected.update(address_id=7, unattended=False)
        self.lose()
        self.address = 8
        with self.assertRaisesRegex(HouseholdError, "address"):
            self.app.handle(self.reconcile)
        self.address = 7
        original = self.shop.cart["deliveryAddress"]
        self.shop.cart["deliveryAddress"] = "Other address"
        with self.assertRaisesRegex(HouseholdError, "address"):
            self.app.handle(self.reconcile)
        self.shop.cart["deliveryAddress"] = original
        self.shop.cart["isUnattendedDelivery"] = True
        with self.assertRaisesRegex(HouseholdError, "unattended"):
            self.app.handle(self.reconcile)
        self.shop.cart["isUnattendedDelivery"] = False
        self.shop.cart["id"] = "another"
        with self.assertRaisesRegex(HouseholdError, "cart changed"):
            self.app.handle(self.reconcile)
        self.shop.cart["id"] = "original"
        self.assertTrue(self.app.handle(self.reconcile)["target_observed"])
        self.assertEqual(self.writes(), 1)

    def test_default_address_is_pinned_and_active_cart_address_must_not_disappear(self):
        for provider in ("oda", "mathem"):
            with self.subTest(provider=provider):
                self.fixture(provider)
                address = self.shop.cart["deliveryAddress"]
                call = self.shop.call

                def retailer(tool, arguments, **kwargs):
                    if tool == "get_delivery_addresses":
                        return {"result": [{"id": 7, "isSelected": True, "address": address}]}
                    return call(tool, arguments, **kwargs)

                self.shop.call = retailer
                self.lose()
                self.assertEqual([args["delivery_address_id"] for tool, args in self.shop.calls
                                  if tool == "select_delivery_slot"], [7])
                self.shop.cart["deliveryAddress"] = None
                with self.assertRaisesRegex(HouseholdError, "address is missing"):
                    self.app.handle(self.reconcile)
                self.shop.delivery_slots["slots"][1]["selected"] = False
                self.shop.cart["delivery"] = None
                review = self.app.handle(self.reconcile)
                self.assertIsNone(review["current_selection"])
                self.assertIn("current_digest", review)
                self.assertEqual(self.writes(), 1)

    def test_full_selected_oda_slot_is_only_readback_evidence(self):
        self.fixture()
        self.lose()
        cart_delivery = self.shop.cart.pop("delivery")
        self.shop.cart["delivery"] = None
        adapter = RetailMcpClient(self.store.directory, provider="oda")
        response = {"deliveryDate": "2026-09-12", "slots": [{
            "id": 77, "openDatetime": "2026-09-12T09:00:00+02:00", "closeDatetime": "2026-09-12T12:00:00+02:00",
            "isFull": True, "isSelected": True, "isUnavailable": False, "price": "kr\u00a029",
        }]}
        call = self.shop.call

        def retailer(tool, arguments, **kwargs):
            if tool == "get_delivery_slots":
                return adapter._normalize_result(tool, arguments, response)
            return call(tool, arguments, **kwargs)

        self.shop.call = retailer
        with self.assertRaisesRegex(HouseholdError, "disagree"):
            self.app.handle(self.reconcile)
        self.shop.cart["delivery"] = cart_delivery
        self.assertTrue(self.app.handle(self.reconcile)["target_observed"])
        self.assertEqual(self.app._normalized_provider_slots(["2026-09-12"]), [])
        self.assertTrue(self.app._current_delivery_choice(occurrence=None, deadline=None)["ready"])
        with self.assertRaisesRegex(HouseholdError, "no longer available"):
            self.app.handle({**self.selected, "operation_id": "renewal"})
        self.assertEqual(self.writes(), 1)

    def test_different_reservation_or_its_absence_needs_fresh_owner_acceptance(self):
        self.fixture()
        self.lose()
        old, target = self.shop.delivery_slots["slots"]
        target["selected"] = False
        old["selected"] = True
        self.shop.cart["delivery"] = {"slot_id": 70, "display": "Hjemlevering mellom kl 09 og 12, 5. sep"}
        with self.assertRaisesRegex(HouseholdError, "current_delivery_date"):
            self.app.handle(self.reconcile)
        read = {**self.reconcile, "current_delivery_date": "2026-09-05"}
        offer = self.app.handle(read)
        self.assertFalse(offer["reconciled"])
        accept = {**read, "action": "accept_current", "current_digest": offer["current_digest"]}
        old["selected"] = False
        del self.shop.cart["delivery"]
        with self.assertRaises(HouseholdError):
            self.app.handle(accept)
        self.shop.cart["delivery"] = None
        with self.assertRaisesRegex(HouseholdError, "changed after review"):
            self.app.handle(accept)
        self.assertIsNotNone(self.store.read()["pending_delivery_selection"])
        accept["current_digest"] = self.app.handle(read)["current_digest"]
        self.assertTrue(self.app.handle(accept)["accepted_current"])
        self.assertIsNone(self.store.read()["delivery_selection"])
        self.assertTrue(self.app.handle(accept)["idempotent"])
        self.assertEqual(self.writes(), 1)

    def test_order_price_authority_applies_only_to_unchanged_target(self):
        for drift in (False, True):
            with self.subTest(drift=drift):
                self.fixture()
                self.shop.cart.update(items=[], count=0, subtotal=0)
                with self.store.locked() as state:
                    state["order_change"] = {"provider": "oda", "order_id": "99", "status": "editing", "delivery_only": True}
                self.selected.update(max_total_ore=10000)
                self.lose()
                self.assertNotIn("requested_delivery", self.store.read()["order_change"])
                if drift:
                    self.shop.delivery_slots["slots"][1]["price_ore"] += 100
                outcome = self.app.handle(self.reconcile)
                if drift:
                    self.assertFalse(outcome["reconciled"])
                    self.app.handle({**self.reconcile, "action": "accept_current", "current_digest": outcome["current_digest"]})
                    self.assertNotIn("requested_delivery", self.store.read()["order_change"])
                else:
                    self.assertEqual(outcome["staged_for_order"], "99")
                    self.assertEqual(self.store.read()["order_change"]["requested_delivery"]["max_total_ore"], 10000)
                self.assertEqual(self.writes(), 1)

    def test_order_address_conflicts_stop_before_booking(self):
        self.fixture()
        self.shop.cart.update(items=[], count=0, subtotal=0)
        for aliases in ({"deliveryAddressId": 7, "addressId": 42}, {"delivery_address_id": "42"},
                        {"deliveryAddress": "Another place"}):
            with self.store.locked() as state:
                state["order_change"] = {"provider": "oda", "order_id": "99", "status": "editing",
                                         "delivery_only": True, "before": {"order": aliases}}
            for options in ({}, {"address_id": 7}):
                with self.assertRaisesRegex(HouseholdError, "address"):
                    self.app.handle({**self.selected, **options, "max_total_ore": 10000})
        self.assertEqual(self.writes(), 0)
        self.assertNotIn("pending_delivery_selection", self.store.read())

    def test_conflicting_absence_fields_do_not_offer_acceptance(self):
        self.fixture()
        self.lose()
        self.shop.delivery_slots["slots"][1]["selected"] = False
        self.shop.cart["deliverySlot"] = None
        with self.assertRaises(HouseholdError):
            self.app.handle(self.reconcile)
        self.assertIn("pending_delivery_selection", self.store.read())
        self.assertEqual(self.writes(), 1)

    def test_past_slot_without_provider_cutoff_is_never_bookable(self):
        self.fixture()
        self.app._now = lambda: datetime(2026, 9, 13, 7, tzinfo=timezone.utc)
        with self.assertRaisesRegex(HouseholdError, "no longer available"):
            self.app.handle(self.selected)
        self.assertEqual(self.writes(), 0)

    def test_cutoff_never_authorizes_fresh_booking_or_stale_approval(self):
        self.fixture()
        self.cutoff = "2026-09-04T07:00:00Z"
        with self.assertRaisesRegex(HouseholdError, "no longer available"):
            self.app.handle(self.selected)
        self.assertNotIn("pending_delivery_selection", self.store.read())
        self.cutoff = None
        self.lose()
        self.cutoff = "2026-09-04T07:00:00Z"
        report = self.app.handle(self.reconcile)
        self.assertTrue(report["booking_closed"])
        self.assertFalse(report["reconciled"])
        self.assertEqual(self.writes(), 1)

    def test_lost_result_after_local_commit_cannot_repeat_selection(self):
        for keyed in (False, True):
            with self.subTest(keyed=keyed):
                self.fixture()
                self.lose_reply = False
                if not keyed:
                    self.selected.pop("operation_id")
                with patch.object(self.app, "_menu_start_context", side_effect=RuntimeError("lost reply")):
                    with self.assertRaises(RuntimeError):
                        self.app.handle(self.selected)
                self.restart()
                self.assertTrue(self.app.handle(self.selected)["historical"])
                self.assertEqual(self.writes(), 1)

    def test_generated_id_replays_the_original_window_after_a_different_selection(self):
        for provider in ("oda", "mathem", "meny"):
            with self.subTest(provider=provider):
                self.fixture(provider)
                self.lose_reply = False
                self.selected.pop("operation_id")
                first = self.app.handle(self.selected)
                token = first["operation_id"]
                original = {**self.selected, "operation_id": token}
                self.assertEqual(self.store.read()["delivery_receipts"][token]["result"], first)
                self.selected.update(slot_ref=self.shop.delivery_slots["slots"][0]["slot_ref"], operation_id="next")
                latest = self.app.handle(self.selected)
                self.assertNotEqual(first["price_display"], latest["price_display"])
                self.restart()
                before = self.store.read()
                reads = len(self.shop.calls)
                for request in (original, {**self.reconcile, "operation_id": token}):
                    self.assertEqual(self.app.handle(request), {
                        **first, "historical": True, "idempotent": True, "superseded": True})
                with self.assertRaisesRegex(HouseholdError, "another selection"):
                    self.app.handle({**self.selected, "operation_id": token})
                self.assertEqual(self.app.handle({**self.selected, "operation_id": None})["operation_id"], "next")
                self.assertEqual(before["delivery_selection"]["slot"], latest["selected"])
                self.assertEqual(before, self.store.read())
                self.assertEqual(len(self.shop.calls), reads)
                self.assertEqual(self.writes(), 2)

    def test_legacy_generated_receipt_survives_a_pending_and_then_reconciled_renewal(self):
        self.fixture()
        self.selected.pop("operation_id")
        self.lose_reply = False
        first = self.app.handle(self.selected)
        token = first["operation_id"]
        with self.store.locked() as state:
            # Earlier builds kept a generated ID only on the last receipt.
            state.pop("delivery_receipts", None)
        self.restart()
        self.lose_reply = True
        with self.assertRaisesRegex(HouseholdError, "lost acknowledgement"):
            self.app.handle({**self.selected, "operation_id": "renewal"})
        self.restart()
        pending = self.store.read()
        old_read = {**self.reconcile, "operation_id": token}
        previous = self.app.handle(old_read)
        self.assertTrue(previous["historical"])
        self.assertNotIn("superseded", previous)
        with self.assertRaisesRegex(HouseholdError, "original delivery selection"):
            self.app.handle({**self.selected, "operation_id": token})
        self.assertEqual(self.store.read(), pending)
        self.assertTrue(self.app.handle({**self.reconcile, "operation_id": "renewal"})["reconciled"])
        self.restart()
        saved = self.store.read()
        self.assertEqual(saved["delivery_receipts"][token], pending["last_delivery_receipt"])
        self.assertEqual(saved["last_delivery_receipt"]["operation_id"], "renewal")
        self.assertTrue(self.app.handle({**self.selected, "operation_id": token})["historical"])
        self.assertEqual(self.writes(), 2)

    def test_generated_id_keeps_the_exact_accepted_review_after_renewal(self):
        self.fixture()
        self.selected.pop("operation_id")
        self.lose()
        token = self.store.read()["pending_delivery_selection"]["operation_id"]
        self.shop.delivery_slots["slots"][1]["price_ore"] += 100
        request = {**self.reconcile, "operation_id": token}
        review = self.app.handle(request)
        accept = {**request, "action": "accept_current", "current_digest": review["current_digest"]}
        accepted = self.app.handle(accept)
        self.assertTrue(accepted["accepted_current"])
        self.lose_reply = False
        self.app.handle({**self.selected, "operation_id": "renewal"})
        self.restart()
        calls = len(self.shop.calls)
        self.assertEqual(self.app.handle(accept), {
            **accepted, "historical": True, "idempotent": True, "superseded": True})
        with self.assertRaisesRegex(HouseholdError, "original review"):
            self.app.handle({**accept, "current_digest": "stale"})
        self.assertEqual(len(self.shop.calls), calls)
        self.assertEqual(self.writes(), 2)

    def test_unattended_preference_preserved_when_omitted(self):
        self.fixture()
        self.shop.cart["isUnattendedDelivery"] = False
        self.lose()
        self.shop.cart["isUnattendedDelivery"] = True
        with self.assertRaisesRegex(HouseholdError, "unattended"):
            self.app.handle(self.reconcile)
        self.assertIn("pending_delivery_selection", self.store.read())
        self.assertEqual(self.writes(), 1)

    def test_original_cutoff_survives_calendar_omission(self):
        self.fixture()
        self.cutoff = "2026-09-04T07:01:00Z"
        self.lose()
        self.cutoff = None
        self.app._now = lambda: datetime(2026, 9, 4, 7, 2, tzinfo=timezone.utc)
        self.assertTrue(self.app.handle(self.reconcile)["booking_closed"])
        self.shop.delivery_slots["slots"][1]["price_ore"] += 100
        self.assertTrue(self.app.handle(self.reconcile)["booking_closed"])
        self.assertIn("pending_delivery_selection", self.store.read())
        self.assertEqual(self.writes(), 1)

    def test_cart_hold_expiry_or_cutoff_never_grants_a_live_selection(self):
        for key in ("expireAt", "cutoffTime"):
            with self.subTest(key=key):
                self.fixture()
                self.lose()
                display = self.shop.cart.pop("delivery")["display"]
                self.shop.cart["deliverySlot"] = {"id": 77, "name": display, key: "2026-09-04T07:00:30Z"}
                self.app._now = lambda: datetime(2026, 9, 4, 7, 1, tzinfo=timezone.utc)
                review = self.app.handle(self.reconcile)
                self.assertTrue(review["booking_closed"])
                self.assertFalse(review["reconciled"])
                self.app.handle({**self.reconcile, "action": "accept_current", "current_digest": review["current_digest"]})
                self.assertIsNone(self.store.read()["delivery_selection"])
                self.assertEqual(self.writes(), 1)

    def assert_hold_unusable(self):
        with self.assertRaisesRegex(HouseholdError, "cutoff"):
            self.app._current_delivery_choice(occurrence=None, deadline=None)
        choice = self.app._scheduled_delivery_choice(
            {"delivery": {"strategy": "keep_selected"}}, occurrence="2026-W37", deadline=None)
        self.assertFalse(choice["ready"])
        self.assertIn("cutoff", choice["reason"])

    def test_closed_manual_hold_cannot_reappear_as_an_external_selection(self):
        for provider in ("oda", "mathem", "meny"):
            with self.subTest(provider=provider):
                self.fixture(provider)
                self.lose()
                self.app._now = lambda: datetime(2026, 9, 12, 7, 1, tzinfo=timezone.utc)
                review = self.app.handle(self.reconcile)
                self.assertTrue(review["booking_closed"])
                self.app.handle({**self.reconcile, "action": "accept_current", "current_digest": review["current_digest"]})
                self.restart()
                self.app._now = lambda: datetime(2026, 9, 12, 7, 1, tzinfo=timezone.utc)
                self.assert_hold_unusable()
                self.assertEqual(self.writes(), 1)

    def test_expired_cart_without_a_local_selection_is_not_ready(self):
        for key in ("expireAt", "cutoffTime"):
            with self.subTest(key=key):
                self.fixture()
                display = self.shop.cart.pop("delivery")["display"]
                self.shop.cart["deliverySlot"] = {"id": 70, "name": display, key: "2026-09-04T07:00:00Z"}
                self.assert_hold_unusable()
                self.assertEqual(self.writes(), 0)

    def test_manual_hold_deadline_survives_later_calendar_omission(self):
        self.fixture()
        self.cutoff = "2026-09-04T07:00:30Z"
        self.lose()
        self.assertTrue(self.app.handle(self.reconcile)["target_observed"])
        self.restart()
        self.cutoff = None
        self.assertTrue(self.app._current_delivery_choice(occurrence=None, deadline=None)["ready"])
        self.app._now = lambda: datetime(2026, 9, 4, 7, 1, tzinfo=timezone.utc)
        self.assert_hold_unusable()
        self.assertEqual(self.writes(), 1)

    def test_cutoff_crossed_while_recording_claim_is_a_proved_non_dispatch(self):
        self.fixture()
        self.cutoff = "2026-09-04T07:00:30Z"
        save = self.app._claim_delivery_selection

        def delayed(*args):
            save(*args)
            self.app._now = lambda: datetime(2026, 9, 4, 7, 1, tzinfo=timezone.utc)

        with patch.object(self.app, "_claim_delivery_selection", side_effect=delayed):
            with self.assertRaisesRegex(HouseholdError, "cutoff passed") as failure:
                self.app.handle(self.selected)
        self.assertFalse(getattr(failure.exception, "outcome_unknown", False))
        self.assertNotIn("pending_delivery_selection", self.store.read())
        self.assertEqual(self.writes(), 0)

    def test_meny_without_slot_id_or_cart_id_requires_the_exact_dated_display(self):
        self.fixture("meny")
        self.shop.cart.pop("id")
        target = self.shop.delivery_slots["slots"][1]
        target.update(provider_slot_id=None, slot_ref="meny:2026-09-12T09:00/12:00")
        self.selected["slot_ref"] = target["slot_ref"]
        call = self.shop.call

        def retailer(tool, arguments, **kwargs):
            if tool != "select_delivery_slot":
                return call(tool, arguments, **kwargs)
            self.shop.calls.append((tool, arguments))
            self.assertEqual(arguments["delivery_slot_id"], target["slot_ref"])
            self.shop.delivery_slots["slots"][0]["selected"] = False
            target["selected"] = True
            self.shop.cart["delivery"] = {"slot_id": None, "display": "lørdag 12. september kl. 12:00-15:00"}
            raise HouseholdError("lost acknowledgement")

        self.shop.call = retailer
        self.lose()
        with self.assertRaisesRegex(HouseholdError, "disagree"):
            self.app.handle(self.reconcile)
        self.shop.cart["delivery"]["display"] = "lørdag 12. september kl. 09:00-12:00"
        self.assertTrue(self.app.handle(self.reconcile)["target_observed"])
        self.assertEqual(self.writes(), 1)

    def test_meny_absence_requires_a_loaded_picker_and_cart_without_a_hold(self):
        self.fixture("meny")
        self.lose()
        for slot in self.shop.delivery_slots["slots"]:
            slot["selected"] = False
        with self.assertRaisesRegex(HouseholdError, "disagree"):
            self.app.handle(self.reconcile)
        self.shop.cart["delivery"] = None
        slots, self.shop.delivery_slots["slots"] = self.shop.delivery_slots["slots"], []
        with self.assertRaisesRegex(HouseholdError, "unavailable"):
            self.app.handle(self.reconcile)
        self.shop.delivery_slots["slots"] = slots
        review = self.app.handle(self.reconcile)
        self.assertIsNone(review["current_selection"])
        accepted = self.app.handle({**self.reconcile, "action": "accept_current", "current_digest": review["current_digest"]})
        self.assertTrue(accepted["accepted_current"])
        self.assertEqual(self.writes(), 1)

    def test_internal_scheduling_flags_or_unsupported_meny_overrides_stop_before_select(self):
        self.fixture("meny")
        for arguments in ({"address_id": 7}, {"unattended": True}, {"_defer_record": True}, {"_scheduler_context": {}}):
            with self.assertRaises(HouseholdError):
                self.app.handle({**self.selected, **arguments})
        self.assertEqual(self.writes(), 0)
        self.assertNotIn("pending_delivery_selection", self.store.read())

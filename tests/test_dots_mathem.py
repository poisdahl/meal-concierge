"""Synthetic attached-app protocol, one private Mathem household, no merchant calls."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

import dots_mathem as native
from core import HouseholdError


class Host:
    def __init__(self):
        future = datetime.now(timezone.utc).date() + timedelta(days=10)
        self.delivery_day = future.isoformat()
        self.following_day = (future + timedelta(days=1)).isoformat()
        self.slot_ref = f"mathem:{self.delivery_day}:8"
        self.address_id = 7
        self.quantity = 0
        self.slot_selected = False
        self.frames = []
        self.first = None
        self.reply_filter = None

    def cart(self):
        total = f"{self.quantity * 30}.00"
        breakdown = dict.fromkeys(("subtotal", "productDiscounts", "couponDiscount", "surcharge",
                                  "bottleDeposit", "packaging", "deliveryFee", "total"), "0.00")
        breakdown.update(subtotal=total, total=total)
        items = [{"product": {"id": 12, "name": "Ägg"}, "quantity": self.quantity,
                  "totalGrossAmount": total}] if self.quantity else []
        slot = {"id": 8, "name": "Hemleverans mellan 09 och 12"} if self.slot_selected else None
        return {"groups": [{"items": items}] if items else [], "url": "https://www.mathem.se/se/cart/",
                "productQuantityCount": self.quantity, "totalGrossAmount": total, "totalBreakdown": breakdown,
                "deliverySlot": slot, "deliveryAddress": "Testgatan 1"}

    def emit(self, frame):
        self.frames.append(frame)

    def line(self, deadline):
        if self.first is not None:
            command, self.first = self.first, None
            return command
        frame = self.frames[-1]
        tool = frame.get("tool", frame.get("operation"))
        arguments = frame["arguments"]
        if tool == "mathem_connect":
            result = {"signed_in": True, "account_url": native.ORIGIN + "/se/account/delivery/",
                      "address_edit_urls": [f"{native.ORIGIN}/se/account/delivery/edit/{self.address_id}/"],
                      "cart_url": native.ORIGIN + "/se/cart/", "ordinary_cart": True, "complete": True,
                      "items": [{"product_id": 12, "quantity": self.quantity}] if self.quantity else []}
            reply = {"reply_to": frame["call_id"], "browser_binding": frame["browser_binding"], "operation": tool,
                     "arguments_sha256": frame["arguments_sha256"], "observed_at": datetime.now(timezone.utc).isoformat(),
                     "isError": False, "result": result}
            if self.reply_filter:
                self.reply_filter(frame, reply)
            return reply
        if tool == "get_delivery_addresses":
            result = {"result": [{"id": self.address_id, "address": "Testgatan 1", "isSelected": True}]}
        elif tool == "get_cart":
            result = self.cart()
        elif tool == "product_search":
            result = {"result": [{"query": arguments["queries"][0], "hasMore": False, "products": [
                {"id": 12, "name": "Ägg", "description": "6 st", "price": "30,00 kr", "availability": True}]}]}
        elif tool == "manipulate_cart":
            self.quantity += sum(row["quantity"] for row in arguments["operations"])
            result = {"result": self.cart()}
        elif tool == "get_delivery_slots":
            result = {"deliveryDate": self.delivery_day, "slots": [{"id": 8,
                      "openDatetime": self.delivery_day + "T09:00:00Z", "closeDatetime": self.delivery_day + "T12:00:00Z",
                      "price": "19,90 kr", "isSelected": self.slot_selected, "isFull": False,
                      "isUnavailable": False}]}
        elif tool == "select_delivery_slot":
            self.slot_selected = True
            result = {"selected": True}
        elif tool == "get_order":
            result = {"orderNumber": "123456", "currency": "SEK"}
        elif tool == "order_tracking":
            result = {"order_id": "123456", "status": "paid_and_modifiable"}
        else:
            raise AssertionError(tool)
        reply = {"reply_to": frame["call_id"], "plugin_id": frame["plugin_id"], "tool": tool,
                 "arguments_sha256": frame["arguments_sha256"], "observed_at": datetime.now(timezone.utc).isoformat(),
                 "isError": False, "structuredContent": result}
        if self.reply_filter:
            self.reply_filter(frame, reply)
        return reply


class MathemTransportTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch("dots_mathem_planning.seed_planning_state"))
        self.config = {"household": "Swedish test kitchen", "plugin_id": "plugin_mathem-test",
                       "selected_address_id": 7, "browser_binding": {"origin": native.ORIGIN,
                           "browser_id": "test-browser", "tab_id": "test-tab", "account_sha256": "a"*64,
                           "cart_context_sha256": "b"*64}}
        self.host = Host()

    def run_action(self, action, value):
        self.host.first = value
        return native.run(self.home, action, self.host, emit=self.host.emit)

    def connect(self):
        return self.run_action("init", deepcopy(self.config))

    def call(self, request, identifier=None):
        return self.run_action("call", {"request_id": identifier or str(uuid.uuid4()), "request": request})

    def client(self):
        provider = native.AttachedMathem(self.config, self.host, "unit", emit=self.host.emit,
                                         deadline=time.monotonic()+60)
        provider.store = native.StateStore(self.home / str(uuid.uuid4()), native.settings_for(self.config))
        return provider

    def test_desktop_link_uses_the_mathem_plugin_name_in_host_frames(self):
        plugin = "plugin_asdk_app_" + "a" * 32
        link = ("app://-/plugins/dev-" + "b" * 32 + "@created-by-me-remote"
                "?directoryTab=personal&remoteMarketplaceName=created-by-me-remote&pluginName=" + plugin + "&hostId=local")
        initialized = self.run_action("init", {**self.config, "plugin_id": link})
        self.assertTrue(initialized["ok"])
        self.assertIn("library-bind before the first native-mathem call", initialized["next"])
        self.assertEqual({frame["plugin_id"] for frame in self.host.frames if "tool" in frame}, {plugin})
        self.assertEqual(native.read_record(self.home / "native-mathem" / "config.json")["plugin_id"], plugin)

    def test_init_accepts_a_chatgpt_details_link_and_reopens_the_same_plugin(self):
        plugin = self.config["plugin_id"]
        link = f"https://chatgpt.com/plugins/{plugin}?directoryTab=personal"
        for invalid in (link.replace("chatgpt.com", "chatgpt.com.example"),
                        link.replace("directoryTab=personal", "plugin=other"), None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "ChatGPT plugin details link"):
                self.run_action("init", {**self.config, "plugin_id": invalid})
        self.assertFalse(self.host.frames)
        from_link = {**self.config, "plugin_id": link}
        self.assertTrue(self.run_action("init", from_link)["ok"])
        stored = self.home / "native-mathem" / "config.json"
        self.assertEqual(native.read_record(stored), self.config)
        self.assertTrue(self.connect()["ok"])
        self.assertTrue(self.run_action("init", from_link)["ok"])
        self.assertEqual({frame["plugin_id"] for frame in self.host.frames if "tool" in frame}, {plugin})
        frames = len(self.host.frames)
        with self.assertRaisesRegex(HouseholdError, "original Mathem household, app and account"):
            self.run_action("init", {**self.config, "plugin_id": link.replace(plugin, "plugin_other")})
        self.assertEqual(len(self.host.frames), frames)
        with self.assertRaisesRegex(ValueError, "restore the installed official Mathem plugin entry ID"):
            native.configuration(from_link)

    def test_init_search_swedish_goods_and_receipt_replay_without_contact(self):
        self.assertTrue(self.connect()["ok"])
        self.assertEqual([f.get("tool", f.get("operation")) for f in self.host.frames], ["get_delivery_addresses", "get_cart", "mathem_connect"])
        request = {"operation": "catalog", "action": "products", "query": "ägg"}
        identifier = str(uuid.uuid4())
        result = self.call(request, identifier)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"]["provider"], "mathem")
        self.assertEqual(result["result"]["products"][0]["purchase_options"][0]["merchandise_ore"], 3000)
        self.assertEqual(result["result"]["products"][0]["package"]["unit"], "count")
        count = len(self.host.frames)
        self.assertTrue(self.call(request, identifier)["historical"])
        self.assertTrue(self.run_action("receipt", {"request_id": identifier})["historical"])
        self.assertEqual(len(self.host.frames), count)
        with self.assertRaisesRegex(HouseholdError, "another operation"):
            self.call({**request, "query": "ost"}, identifier)

    def test_native_delivery_options_are_scoped_to_the_checked_date_and_never_reserve(self):
        self.assertTrue(self.connect()["ok"])
        self.host.frames.clear()
        result = self.call({"operation": "delivery", "action": "options", "dates": [self.host.delivery_day]})
        self.assertTrue(result["ok"], result)
        view = result["result"]
        self.assertEqual(view["checked_dates"], [self.host.delivery_day])
        self.assertEqual(view["currency"], "SEK")
        self.assertEqual(view["options"][0]["slot_ref"], self.host.slot_ref)
        self.assertEqual(view["options"][0]["price_ore"], 1990)
        self.assertFalse(view["selection_changed"])
        self.assertFalse(self.host.slot_selected)
        self.assertEqual([f["tool"] for f in self.host.frames], ["get_delivery_addresses", "get_delivery_slots", "get_cart"])
        count = len(self.host.frames)
        refused = self.call({"operation": "delivery", "action": "options", "address_id": 9, "dates": [self.host.delivery_day]})
        self.assertFalse(refused["ok"], refused)
        self.assertTrue(all(frame["tool"] == "get_delivery_addresses" for frame in self.host.frames[count:]))
        def closed(frame, reply):
            if frame.get("tool") == "get_delivery_slots":
                reply["structuredContent"]["slots"][0]["cutoffTime"] = "2000-01-01T00:00:00Z"
        self.host.reply_filter = closed
        expired = self.call({"operation": "delivery", "action": "options", "dates": [self.host.delivery_day]})
        self.assertTrue(expired["ok"], expired)
        self.assertEqual(expired["result"]["options"], [])
        ordinary = self.call({"operation": "delivery", "action": "list", "dates": [self.host.delivery_day]})
        self.assertEqual(ordinary["result"]["slots"][0]["slot_ref"], self.host.slot_ref)

    def test_native_setup_and_status_describe_dot_connection_and_scope(self):
        initial = self.connect()["setup"]
        self.assertEqual(initial["store_readiness"]["browser_check"]["status"], "verified")
        for request in ({"operation": "setup", "action": "show"}, {"operation": "status"}):
            result = self.call(request)["result"]
            guidance = result["store_readiness"]
            self.assertIn("attached", guidance["connection_check"]["scope"])
            self.assertIn("ChatGPT", guidance["connection"])
            self.assertIn("Mathem cloud", guidance["connection"])
            self.assertNotIn("store-login", str(result))
            self.assertNotIn("provider_oauth", str(result))
            self.assertEqual(guidance["connection_check"]["status"], "verified")
            self.assertEqual(guidance["browser_check"]["status"], "unknown")
            self.assertEqual(guidance["payment_check"]["status"], "unknown")
        self.host.address_id = 8
        retry = self.call({"operation": "status"})["result"]["store_readiness"]
        self.assertEqual(retry["connection_check"]["status"], "unknown")
        self.assertIn("attached Mathem app", retry["connection_check"]["next_action"])

    def test_init_matches_app_to_independent_complete_signed_in_browser_observation(self):
        for change in ({"signed_in": False}, {"account_url": "https://oda.com/no/account/delivery/"},
                       {"address_edit_urls": []}, {"address_edit_urls": [native.ORIGIN + "/se/account/delivery/edit/8/"]},
                       {"cart_url": "https://oda.com/no/cart/"}, {"ordinary_cart": False}, {"complete": False},
                       {"items": [{"product_id": 12, "quantity": 1}]}, {"items": [{"product_id": True, "quantity": 1}]}):
            with self.subTest(change=change):
                self.host.reply_filter = lambda f, r: r["result"].update(change) if f.get("operation") == "mathem_connect" else None
                with self.assertRaises(HouseholdError):
                    self.connect()
                self.assertFalse((self.home / "native-mathem").exists())
        self.host.reply_filter = None
        self.host.quantity = 3
        self.assertTrue(self.connect()["ok"])

    def test_first_enrollment_resumes_exact_staging_after_interrupted_publication(self):
        real_rename = Path.rename
        def interrupted(path, target):
            if path.name == ".native-mathem-prepared":
                raise OSError("interrupted before publishing the ready household")
            return real_rename(path, target)
        with patch.object(Path, "rename", interrupted), self.assertRaisesRegex(OSError, "interrupted"):
            self.connect()
        self.assertTrue((self.home / ".native-mathem-prepared/state/recipes.sqlite3").is_file())
        with self.assertRaisesRegex(HouseholdError, "original"):
            self.run_action("init", {**self.config, "household": "wrong"})
        with patch("dots_mathem_planning.seed_planning_state", side_effect=AssertionError("duplicate seed")):
            self.assertTrue(self.connect()["ok"])
        self.assertFalse((self.home / ".native-mathem-prepared").exists())

    def test_unclaimed_prepared_enrollment_can_switch_tabs_after_interruption(self):
        original = native.dots_session.publish_native_record
        def lost_before_claim(path, value, *args):
            if path.name == "native-mathem-enrollment.json":
                raise OSError("stopped before first claim")
            return original(path, value, *args)
        with patch.object(native.dots_session, "publish_native_record", lost_before_claim), self.assertRaises(OSError):
            self.connect()
        self.assertFalse((self.home / "native-mathem-enrollment.json").exists())
        replacement = deepcopy(self.config)
        replacement["browser_binding"]["tab_id"] = "new-tab"
        ready = self.run_action("init", replacement)
        self.assertTrue(ready["ok"], ready)
        self.assertEqual(native.read_record(self.home / "native-mathem/config.json"), replacement)
        self.assertFalse((self.home / ".native-mathem-prepared").exists())

    def test_even_an_unclaimed_draft_with_commerce_records_is_not_replaced(self):
        original = native.dots_session.publish_native_record
        def stop_before_claim(path, value, *args):
            if path.name == "native-mathem-enrollment.json":
                raise OSError("interrupted")
            return original(path, value, *args)
        with patch.object(native.dots_session, "publish_native_record", stop_before_claim), self.assertRaises(OSError):
            self.connect()
        path = self.home / ".native-mathem-prepared/state/state.json"
        from core import _atomic_json
        state = native.read_record(path)
        state["protected_results"] = {"prior": {"confirmed": True}}
        _atomic_json(path, state)
        replacement = deepcopy(self.config)
        replacement["browser_binding"]["tab_id"] = "replacement-tab"
        with self.assertRaisesRegex(HouseholdError, "shopping records"):
            self.run_action("init", replacement)
        self.assertEqual(native.read_record(path), state)

    def test_seconds_precision_exact_unique_frame_and_incomplete_or_future_reply(self):
        def seconds(_frame, reply):
            reply["observed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.host.reply_filter = seconds
        self.assertTrue(self.connect()["ok"])
        for change in ("incomplete", "future"):
            def bad(frame, reply):
                if frame.get("tool") == "get_cart":
                    if change == "incomplete":
                        del reply["arguments_sha256"]
                    else:
                        reply["observed_at"] = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
            self.host.reply_filter = bad
            result = self.call({"operation": "cart", "action": "get"})
            self.assertFalse(result["ok"])
            self.assertTrue(self.run_action("receipt", {"request_id": result["request_id"]})["historical"])

    def test_connection_rejects_wrong_origin_account_currency_and_query(self):
        altered = deepcopy(self.config)
        altered["browser_binding"]["origin"] = "https://oda.com"
        with self.assertRaises(ValueError):
            self.run_action("init", altered)
        with self.assertRaisesRegex(ValueError, "plugin entry ID"):
            self.run_action("init", {**self.config, "plugin_id": "mathem"})
        self.host.address_id = 9
        with self.assertRaisesRegex(HouseholdError, "enrolled address"):
            self.connect()
        self.assertFalse((self.home / "native-mathem").exists())
        self.host.address_id = 7
        for tool, arguments, change in (
                ("get_cart", {}, {"url": "https://oda.com/no/cart/"}),
                ("get_cart", {}, {"url": []}),
                ("get_order", {"order_number": "123456"}, {"currency": "NOK"}),
                ("get_order", {"order_number": "123456"}, {"orderNumber": "foreign"}),
                ("product_search", {"queries": ["ägg"], "size": 1},
                 {"result": [{"query": "socker", "hasMore": False, "products": []}]})):
            with self.subTest(tool=tool, change=change):
                self.host.reply_filter = lambda f, r: r["structuredContent"].update(change) if f["tool"] == tool else None
                with self.assertRaises(HouseholdError):
                    self.client().call(tool, arguments)

    def test_write_checks_account_and_binds_actual_reply_to_frame(self):
        for field, wrong in (("reply_to", "earlier"), ("plugin_id", "oda"), ("tool", "get_cart"),
                             ("arguments_sha256", "0"*64), ("isError", True),
                             ("observed_at", (datetime.now(timezone.utc)-timedelta(minutes=6)).isoformat())):
            with self.subTest(field=field):
                provider = self.client()
                self.host.reply_filter = lambda frame, reply: reply.update({field: wrong}) if frame["effect"] == "write" else None
                with self.assertRaises(HouseholdError):
                    provider.call("manipulate_cart", {"operations": [{"productId": 12, "quantity": 1}]})
                self.assertEqual([f["tool"] for f in self.host.frames[-2:]], ["get_delivery_addresses", "manipulate_cart"])
        self.host.reply_filter = None
        self.host.address_id = 82
        with self.assertRaisesRegex(HouseholdError, "enrolled address"):
            provider.call("manipulate_cart", {"operations": [{"productId": 12, "quantity": 1}]})
        self.assertEqual(self.host.frames[-1]["tool"], "get_delivery_addresses")

    def test_lost_cart_result_reuses_core_journal_and_never_repeats_delta(self):
        self.connect()
        identifier = str(uuid.uuid4())
        def lose_reply(frame, reply):
            if frame["tool"] == "manipulate_cart" or (self.host.quantity and frame["tool"] == "get_cart"):
                raise HouseholdError("lost original cart reply and immediate readback")
        self.host.reply_filter = lose_reply
        change = {"operation": "cart", "action": "change", "operations": [{"productId": 12, "quantity": 2}]}
        original = self.call(change, identifier)
        self.assertFalse(original["ok"], original)
        self.assertEqual(self.host.quantity, 2)
        self.assertTrue(self.call(change, identifier)["historical"])
        self.assertFalse(self.call(change)["ok"])
        self.host.reply_filter = None
        cart = self.call({"operation": "cart", "action": "get"})
        self.assertTrue(cart["ok"], cart)
        reconciled = self.call({"operation": "cart", "action": "reconcile_change"})
        self.assertTrue(reconciled["ok"], reconciled)
        self.assertTrue(reconciled["result"]["reconciled"])
        self.call(change)
        self.assertEqual(self.host.quantity, 2)
        self.assertEqual([f.get("tool", f.get("operation")) for f in self.host.frames].count("manipulate_cart"), 1)

    def test_selected_delivery_lost_reply_is_read_back_without_second_dispatch(self):
        self.connect()
        identifier = str(uuid.uuid4())
        def no_ack(frame, reply):
            if frame["tool"] == "select_delivery_slot":
                raise HouseholdError("lost acknowledgement")
        self.host.reply_filter = no_ack
        request = {"operation": "delivery", "action": "select", "slot_ref": self.host.slot_ref}
        original = self.call(request, identifier)
        self.assertFalse(original["ok"], original)
        self.assertTrue(self.host.slot_selected)
        self.assertFalse(self.call(request)["ok"])
        self.assertTrue(self.call(request, identifier)["historical"])
        reading = self.call({"operation": "cart"})
        self.assertTrue(reading["ok"], reading)
        guard = reading["result"]["mathem_delivery_recovery"]
        self.assertEqual(guard["operation_id"], identifier)
        self.assertIn("expires_at", guard)
        def price_moved(frame, reply):
            if frame.get("tool") == "get_delivery_slots":
                reply["structuredContent"]["slots"][0]["price"] = "19,91 kr"
        self.host.reply_filter = price_moved
        refused = self.call({"operation": "delivery", "action": "reconcile", "operation_id": identifier})
        self.assertFalse(refused["result"]["reconciled"])
        self.host.reply_filter = None
        reconcile = {"operation": "delivery", "action": "reconcile", "operation_id": identifier}
        still_live = self.call(reconcile)["result"]
        self.assertTrue(still_live["target_observed"])
        self.assertFalse(still_live["reconciled"])
        with patch.object(native, "wall_now", return_value=native.dots.timestamp(guard["expires_at"])):
            reconciled = self.call(reconcile)
        self.assertTrue(reconciled["ok"], reconciled)
        self.assertTrue(reconciled["result"]["reconciled"])
        self.assertEqual([f.get("tool", f.get("operation")) for f in self.host.frames].count("select_delivery_slot"), 1)
        self.assertNotIn("mathem_delivery_recovery", self.call({"operation":"status"})["result"])

    def test_full_selected_reservation_is_evidence_only_and_requires_matching_cart(self):
        self.connect()
        identifier = str(uuid.uuid4())

        def lose_reply(frame, reply):
            if frame.get("tool") == "select_delivery_slot":
                raise HouseholdError("lost acknowledgement")

        self.host.reply_filter = lose_reply
        self.assertFalse(self.call({"operation": "delivery", "action": "select",
                                    "slot_ref": self.host.slot_ref}, identifier)["ok"])
        guard = self.call({"operation": "status"})["result"]["mathem_delivery_recovery"]
        reconcile = {"operation": "delivery", "action": "reconcile", "operation_id": identifier}

        def reservation(frame, reply):
            if frame.get("tool") == "get_delivery_slots":
                slots = reply["structuredContent"]["slots"]
                slots[0].update(isSelected=True, isFull=True, isUnavailable=unavailable)
                if ambiguous:
                    slots.append({**slots[0], "id": 9, "isFull": False})

        self.host.reply_filter = reservation
        with patch.object(native, "wall_now", return_value=native.dots.timestamp(guard["expires_at"])):
            for cart_selected, unavailable, ambiguous in (
                    (False, False, False), (True, True, False), (True, False, True)):
                self.host.slot_selected = cart_selected
                self.assertFalse(self.call(reconcile)["ok"])
            self.host.slot_selected = True
            unavailable = ambiguous = False
            result = self.call(reconcile)["result"]
            self.assertTrue(result["reconciled"])
            self.assertTrue(result["target_observed"])
        self.assertEqual(sum(f.get("tool") == "select_delivery_slot" for f in self.host.frames), 1)

    def test_last_seat_is_verified_but_never_offered_again(self):
        self.connect()

        def last_seat(frame, reply):
            if frame.get("tool") == "get_delivery_slots" and self.host.slot_selected:
                reply["structuredContent"]["slots"][0]["isFull"] = True

        self.host.reply_filter = last_seat
        select = {"operation": "delivery", "action": "select", "slot_ref": self.host.slot_ref}
        selected = self.call(select)
        self.assertTrue(selected["ok"], selected)
        dates = {"operation": "delivery", "dates": [self.host.delivery_day]}
        self.assertEqual(self.call({**dates, "action": "list"})["result"]["slots"], [])
        options = self.call({**dates, "action": "options"})["result"]
        self.assertEqual(options["options"], [])
        self.assertEqual(options["availability"][0]["selectable"], 0)
        self.assertFalse(self.call(select)["ok"])
        self.assertEqual(sum(f.get("tool") == "select_delivery_slot" for f in self.host.frames), 1)

    def test_definite_predispatch_delivery_stop_releases_guard_and_already_selected_keeps_slot(self):
        self.connect()
        request = {"operation": "delivery", "action": "select", "slot_ref": self.host.slot_ref}
        def fail_before(frame):
            if frame.get("tool") == "select_delivery_slot":
                raise native.RetailPreDispatchError("Cloud checkpoint could not publish; frame was never released")
            self.host.emit(frame)
        self.host.first = {"request_id": str(uuid.uuid4()), "request": request}
        result = native.run(self.home, "call", self.host, emit=fail_before)
        self.assertFalse(result["ok"], result)
        self.assertNotIn("mathem_delivery_recovery", self.call({"operation":"status"})["result"])
        self.assertNotIn("select_delivery_slot", [f.get("tool") for f in self.host.frames])
        self.assertTrue(self.call(request)["ok"])
        self.assertTrue(self.call(request)["ok"])
        self.assertEqual([f.get("tool") for f in self.host.frames].count("select_delivery_slot"), 1)

    def test_adopting_a_different_current_delivery_rechecks_its_price_and_cart_digest(self):
        self.connect()
        original = str(uuid.uuid4())
        def lose(frame, reply):
            if frame.get("tool") == "select_delivery_slot":
                raise HouseholdError("lost slot response")
        self.host.reply_filter = lose
        self.call({"operation":"delivery", "action":"select", "slot_ref":self.host.slot_ref}, original)
        def moved(frame, reply):
            if frame.get("tool") == "get_cart":
                reply["structuredContent"]["deliverySlot"]["id"] = 9
            if frame.get("tool") == "get_delivery_slots":
                slots = reply["structuredContent"]
                slots["deliveryDate"] = frame["arguments"]["delivery_date"]
                slot = slots["slots"][0]
                if slots["deliveryDate"] == self.host.delivery_day:
                    slot["isSelected"] = False
                else:
                    slot.update(id=9, openDatetime=self.host.following_day + "T09:00:00Z", closeDatetime=self.host.following_day + "T12:00:00Z")
        self.host.reply_filter = moved
        request = {"operation":"delivery", "action":"reconcile", "operation_id":original}
        with patch.object(native, "wall_now", return_value=datetime.now(timezone.utc)+timedelta(hours=1)):
            self.assertFalse(self.call(request)["ok"])
            request["current_delivery_date"] = self.host.following_day
            review = self.call(request)["result"]
            self.assertEqual(review["current_selection"]["slot_ref"], f"mathem:{self.host.following_day}:9")
            accept = {**request, "action":"accept_current", "current_digest":review["current_digest"]}
            self.host.quantity = 1
            self.assertFalse(self.call(accept)["ok"])  # Changing the original cart invalidates the acceptance.
            current = self.call(request)["result"]
            ending = self.call({**accept, "current_digest":current["current_digest"]})["result"]
            self.assertTrue(ending["accepted_current"])
            self.assertEqual(ending["dispatch_outcome"], "unknown")
            self.assertFalse(ending["target_observed"])
            self.assertFalse(ending["retry_allowed"])
        self.assertEqual(sum(frame.get("tool") == "select_delivery_slot" for frame in self.host.frames), 1)

    def test_missing_state_and_ambiguous_library_ownership_fail_before_calls(self):
        self.connect()
        pointer = self.home / "native-mathem-library.json"
        pointer.touch()
        with self.assertRaisesRegex(HouseholdError, "private Library"):
            self.call({"operation": "status"})
        pointer.unlink()
        marker = self.home / ".meal-concierge-dots-targets" / (native.cart_target(self.config) + ".mathem-library.json")
        marker.touch()
        with self.assertRaisesRegex(HouseholdError, "private Library"):
            self.call({"operation": "status"})
        marker.unlink()
        (self.home / "native-mathem/state/state.json").unlink()
        before = len(self.host.frames)
        with self.assertRaises(FileNotFoundError):
            self.call({"operation": "status"})
        with self.assertRaises(FileNotFoundError):
            self.connect()
        self.assertEqual(len(self.host.frames), before)

    def test_missing_household_cannot_be_reinitialized_from_stale_target_claims(self):
        self.connect()
        (self.home / "native-mathem").rename(self.home / "retained")
        (self.home / "native-mathem-enrollment.json").unlink()
        with self.assertRaisesRegex(HouseholdError, "restore the Mathem journal"):
            self.connect()
        self.assertFalse((self.home / "native-mathem").exists())


if __name__ == "__main__":
    unittest.main()

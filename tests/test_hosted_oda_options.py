"""One official Oda cart observation plus a bounded series of official dated reads."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import foreground
import hosted_oda


class Clock(datetime):
    instant = datetime(2026, 12, 5, 9, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz)


class DeliveryOptionsTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = foreground.receipt_directory(root, create=True)
        self.plugin = "plugin_synthetic"
        self.build = {"source_commit": "a"*40, "source_modified": False,
                      "installed_runtime_sha256": "b"*64, "source_sha256": "c"*64}
        self.request = {"operation": "delivery", "action": "options", "response_view": "agent"}
        self.identifier = str(uuid.uuid4())
        self.enterContext(patch.object(hosted_oda, "datetime", Clock))
        self.binding = self.begin()[0]["hosted_request"]
        self.frames = self.binding["additional_reads"]

    def begin(self):
        return foreground.hosted_call(self.directory, self.identifier, self.request, self.plugin, self.build)

    def slot(self, day, number, **override):
        date = self.frames[day]["arguments"]["delivery_date"]
        return {"id": number, "isFull": False, "isSelected": False, "isUnavailable": False,
                "openDatetime": date + "T16:00:00+01:00", "closeDatetime": date + "T18:00:00+01:00",
                "cutoffTime": date + "T15:00:00+01:00", "price": "kr\u00a039", **override}

    def reply(self, days, selected=None):
        def echo(frame):
            return {**{k: frame[k] for k in ("read_id", "plugin_id", "tool", "arguments")},
                    "observed_at": Clock.instant.isoformat()}
        return {**echo(self.binding), "cart": {"url": "https://oda.com/no/cart/", "deliverySlot": selected},
                "delivery_reads": [{**echo(frame), "delivery": {"deliveryDate": frame["arguments"]["delivery_date"], "slots": slots}}
                                   for frame, slots in zip(self.frames, days)]}

    def finish(self, value):
        result, code = foreground.hosted_complete(self.directory, self.identifier, value, self.plugin, self.build)
        self.assertEqual((code, result["status"]), (0, "delivery_options_read"))
        return result["result"]

    def test_available_today_and_tomorrow_and_held_monday_outside_search(self):
        self.assertEqual(self.binding["tool"], "get_cart")
        self.assertEqual({f["tool"] for f in self.frames}, {"get_delivery_slots"})
        self.assertEqual([f["when"] for f in self.frames[:2]], ["required", "required"])
        self.assertEqual(len({f["read_id"] for f in self.frames}), 7)
        monday = {"id": 8, "name": "Hjemlevering mellom kl 04 og 09, 7. des",
                  "cutoffTime": "2026-12-06T20:00:00+01:00", "expireAt": None}
        reply = self.reply([[self.slot(0, 4, price="fra kr\u00a019")],
                            [self.slot(1, 5), self.slot(1, 6, price=None)]], monday)
        result = self.finish(reply)
        self.assertEqual(result["checked_dates"], ["2026-12-05", "2026-12-06"])
        self.assertEqual(result["account_address_continuity"], "unverified")
        self.assertIn("account, address, cart and exact slot", result["before_selection"])
        self.assertEqual(result["tomorrow_status"], "available")
        self.assertEqual(result["current_selected"]["slot_ref"], "oda:2026-12-07:8")
        self.assertEqual(result["current_selected"]["reservation_status"], "expiry_unknown")
        self.assertEqual(result["current_selected"]["source"], "cart")
        self.assertFalse(result["selection_changed"])
        self.assertEqual([(s["provider_slot_id"], s["price_kind"]) for s in result["options"]],
                         [(4, "from"), (5, "exact"), (6, "unavailable")])
        self.assertNotIn("lowest_observed_exact_fee", result["options"][0]["reasons"])
        self.assertNotIn(monday["name"], (self.directory / (self.identifier + ".json")).read_text())
        self.assertEqual(self.begin()[0]["status"], "historical_delivery_options_read")
        with self.assertRaisesRegex(ValueError, "already ended"):
            self.finish(reply)

    def test_later_alternative_ignores_closed_windows_and_reports_expired_hold(self):
        full = self.slot(0, 2, isFull=True)
        past = self.slot(0, 3, openDatetime="2026-12-05T08:00:00+01:00")
        closed = self.slot(1, 4, cutoffTime="2026-12-04T10:00:00+01:00")
        expired = {"id": 5, "name": "Hjemlevering mellom kl 16 og 18, 7. des",
                   "cutoffTime": "2026-12-07T15:00:00+01:00", "expireAt": "2026-12-05T08:00:00+01:00"}
        result = self.finish(self.reply([[full, past], [closed], [self.slot(2, 5, isSelected=True, isFull=True),
                                                                 self.slot(2, 7)]], expired))
        self.assertEqual(result["tomorrow_status"], "none_observed")
        self.assertEqual(result["checked_dates"][-1], "2026-12-07")
        self.assertEqual([s["provider_slot_id"] for s in result["options"]], [7])
        self.assertEqual(result["current_selected"]["reservation_status"], "expired")
        self.assertEqual(result["current_selected"]["source"], "cart_and_dated_list")
        self.assertEqual(result["current_selected"]["listed_availability"], "full")

    def test_undated_expiry_cannot_make_the_same_held_window_a_new_alternative(self):
        held = {"id": 5, "name": "Hjemlevering mellom kl 16 og 18, 6. des",
                "cutoffTime": "2026-12-06T15:00:00+01:00", "expireAt": None}
        with self.assertRaisesRegex(ValueError, "changed between reads"):
            self.finish(self.reply([[], [self.slot(1, 5)]], held))

    def test_disabled_held_slot_is_reported_separately_despite_future_expiry(self):
        hold = {"id": 5, "name": "Hjemlevering mellom kl 16 og 18, i morgen",
                "cutoffTime": "2026-12-06T15:00:00+01:00", "expireAt": "2026-12-05T13:00:00+01:00"}
        choices = self.finish(self.reply([[], [self.slot(1, 5, isSelected=True, isUnavailable=True),
                                               self.slot(1, 7)]], hold))
        self.assertEqual(choices["current_selected"]["reservation_status"], "reported_unavailable")
        self.assertEqual(choices["current_selected"]["listed_availability"], "unavailable")
        self.assertEqual([row["provider_slot_id"] for row in choices["options"]], [7])
        self.assertFalse(choices["selection_changed"])

    def test_contiguous_fresh_bound_reads_are_required_and_never_grant_a_write(self):
        empty = self.reply([[], [], [], [], [], [], []])
        swapped = deepcopy(empty)
        swapped["delivery_reads"][2:4] = swapped["delivery_reads"][2:4][::-1]
        stale = deepcopy(empty)
        stale["delivery_reads"][1]["observed_at"] = "2026-12-05T08:00:00+00:00"
        mixed = deepcopy(empty)
        mixed["delivery_reads"][0]["plugin_id"] = "plugin_other"
        forged = deepcopy(empty)
        forged["delivery_reads"][0]["tool"] = "select_delivery_slot"
        wrong_date = deepcopy(empty)
        wrong_date["delivery_reads"][0]["delivery"]["deliveryDate"] = "2026-12-07"
        unexpected_hold = self.reply([[self.slot(0, 8, isSelected=True)], []])
        for bad in (self.reply([[], []]), self.reply([[self.slot(0, 9)], [], []]),
                    swapped, stale, mixed, forged, wrong_date, unexpected_hold):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.finish(bad)
        result = self.finish(empty)
        self.assertEqual(len(result["checked_dates"]), 7)
        self.assertIsNone(result["current_selected"])
        self.assertEqual(result["options"], [])
        self.assertFalse(result["selection_changed"])

    def test_store_local_midnight_needs_a_new_read_and_next_frame_starts_on_the_new_date(self):
        self.identifier = str(uuid.uuid4())
        with patch.object(Clock, "instant", datetime(2026, 12, 5, 22, 59, tzinfo=timezone.utc)):
            self.binding = self.begin()[0]["hosted_request"]
            self.frames = self.binding["additional_reads"]
            self.assertEqual(self.frames[0]["arguments"]["delivery_date"], "2026-12-05")
            old = self.reply([[], [], [], [], [], [], []])
        with patch.object(Clock, "instant", datetime(2026, 12, 5, 23, 1, tzinfo=timezone.utc)):
            with self.assertRaisesRegex(ValueError, "local date changed"):
                self.finish(old)
            self.identifier = str(uuid.uuid4())
            self.assertEqual(self.begin()[0]["hosted_request"]["additional_reads"][0]["arguments"]["delivery_date"], "2026-12-06")

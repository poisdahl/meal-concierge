from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import HouseholdError
from delivery_choices import one_off_dates, shortlist


def window(day, hour, price, *, selected=False, kind="exact"):
    return {"slot_ref": f"oda:{day}:{hour}", "provider_slot_id": hour, "price_kind": kind,
            "start_at": f"{day}T{hour:02d}:00:00+01:00", "end_at": f"{day}T{hour+1:02d}:00:00+01:00",
            "selected": selected, "price_ore": price}


class DeliveryChoicesTests(unittest.TestCase):
    def test_show_existing_window_and_nearby_options_without_selecting(self):
        moment = datetime(2026, 12, 5, 16, tzinfo=timezone.utc)
        today, tomorrow, monday = one_off_dates(moment, "oda")[:3]
        reserved = window(monday, 13, 3900, selected=True)
        same_day = window(today, 19, 8900)
        next_day = window(tomorrow, 9, None, kind="unavailable")
        cheapest = window(tomorrow, 17, 2900)
        slots = [reserved, cheapest, next_day, same_day, window(today, 12, 0)]
        choices = shortlist(slots, [today, tomorrow, monday], moment, "oda")
        self.assertEqual(choices["current_selected"], reserved)
        self.assertEqual([row["slot_ref"] for row in choices["options"]],
                         [row["slot_ref"] for row in (same_day, next_day, cheapest)])
        self.assertEqual(choices["tomorrow_status"], "available")
        self.assertFalse(choices["selection_changed"])
        held_only = shortlist([reserved], [today, tomorrow, monday], moment, "oda")
        self.assertEqual(held_only["current_selected"], reserved)
        self.assertEqual(held_only["options"], [])

    def test_checked_dates_and_store_timezone_survive_midnight_and_unpriced_slots(self):
        instant = datetime(2026, 12, 5, 23, 15, tzinfo=timezone.utc)
        today, tomorrow = one_off_dates(instant, "mathem")[:2]
        self.assertEqual((today, tomorrow), ("2026-12-06", "2026-12-07"))
        early = window(today, 8, 100, kind="from")
        later = window(today, 12, None, kind="unavailable")
        result = shortlist([later, early], [today, tomorrow], instant, "mathem")
        self.assertEqual(result["tomorrow_status"], "none_observed")
        self.assertEqual(result["currency"], "SEK")
        self.assertEqual([opt["reasons"] for opt in result["options"]], [["earliest_observed"], ["alternative"]])
        self.assertEqual(shortlist([], [today], instant, "mathem")["tomorrow_status"], "not_checked")
        with self.assertRaisesRegex(HouseholdError, "outside"):
            shortlist([early], [tomorrow], instant, "mathem")

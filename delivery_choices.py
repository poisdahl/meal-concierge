"""Observed delivery alternatives for an individual shop."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from core import HouseholdError, validate_delivery_slot


def store_zone(provider):
    return ZoneInfo("Europe/Stockholm" if provider == "mathem" else "Europe/Oslo")


def one_off_dates(instant, provider):
    today = instant.astimezone(store_zone(provider)).date()
    return [(today + timedelta(days=offset)).isoformat() for offset in range(7)]


def shortlist(slots, dates, instant, provider, *, selected=None):
    """A listing is a recommendation only. Preserve the retailer's selection separately."""
    zone = store_zone(provider)
    tomorrow = one_off_dates(instant, provider)[1]
    rows = []
    current = validate_delivery_slot(selected) if selected is not None else None
    for value in slots:
        slot = validate_delivery_slot(value)
        start = datetime.fromisoformat(slot["start_at"].replace("Z", "+00:00")).astimezone(zone)
        if start.date().isoformat() not in dates:
            raise HouseholdError("delivery options returned a window outside the dates checked")
        if slot["selected"]:
            if current is not None and current["slot_ref"] != slot["slot_ref"]:
                raise HouseholdError("the current delivery reservation is ambiguous")
            current = slot
            continue
        if start.timestamp() > instant.timestamp():
            rows.append((start, slot))
    rows.sort(key=lambda row: (row[0].timestamp(), row[1]["slot_ref"]))
    tomorrow_rows = [(start, slot) for start, slot in rows if start.date().isoformat() == tomorrow]
    alternatives = []

    def offer(row, reason):
        if row:
            start, slot = row
            for choice in alternatives:
                if choice["slot_ref"] == slot["slot_ref"]:
                    choice["reasons"].append(reason)
                    return
            end = datetime.fromisoformat(slot["end_at"].replace("Z", "+00:00")).astimezone(zone)
            alternatives.append({**slot, "local_start": start.isoformat(), "local_end": end.isoformat(), "reasons": [reason]})

    offer(rows[0] if rows else None, "earliest_observed")
    offer(tomorrow_rows[0] if tomorrow_rows else None, "earliest_tomorrow")
    # A lower bound or an unknown fee cannot establish an exact-price comparison.
    priced = [(start, slot) for start, slot in rows if slot["price_kind"] == "exact"]
    if priced:
        offer(min(priced, key=lambda row: (row[1]["price_ore"], row[0].timestamp())), "lowest_observed_exact_fee")
    for row in rows:
        if len(alternatives) >= 3:
            break
        if all(choice["slot_ref"] != row[1]["slot_ref"] for choice in alternatives):
            offer(row, "alternative")
    return {"checked_dates": list(dates), "timezone": zone.key, "currency": "SEK" if provider == "mathem" else "NOK",
            "current_selected": current, "tomorrow": tomorrow,
            "tomorrow_status": ("not_checked" if tomorrow not in dates else "available" if tomorrow_rows else "none_observed"),
            "options": alternatives, "selection_changed": False}

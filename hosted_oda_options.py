"""Dated, read-only one-off delivery observations from the Dot's attached Oda app."""
import uuid

from core import HouseholdError
from delivery_choices import one_off_dates, shortlist, store_zone
import hosted_oda
from hosted_oda_delivery import selected_slot
from retail_mcp import normalize_retail_delivery_slot, oda_cart_delivery_window


def date_reads(frame):
    dates = one_off_dates(hosted_oda.response_time(frame["issued_at"]), "oda")
    return [{"read_id": str(uuid.uuid5(uuid.UUID(frame["read_id"]), day)), "plugin_id": frame["plugin_id"],
             "tool": "get_delivery_slots", "arguments": {"delivery_date": day},
             "when": "required" if i < 2 else "only_if_no_previous_future_alternative"}
            for i, day in enumerate(dates)]


def current_selection(cart, cart_time, checked):
    if cart.keys() != {"url", "deliverySlot"} or cart["url"] not in hosted_oda.CART_LINKS:
        raise ValueError("use the selected delivery from the original Oda cart")
    if cart["deliverySlot"] is None:
        return None
    selected = selected_slot(cart["deliverySlot"])
    expiry = selected["expires_at"]
    result = {"provider_slot_id": selected["slot_id"], "display": selected["display"], "selected": True,
              "cutoff_at": selected["cutoff_at"].isoformat(), "booking_cutoff_passed": selected["cutoff_at"] <= checked,
              "expires_at": expiry.isoformat() if expiry else None,
              "reservation_status": "expiry_unknown" if expiry is None else "expired" if expiry <= checked else "observed_until_expiry",
              "price_ore": None, "price_kind": "unavailable", "observed_at": cart_time.isoformat(), "source": "cart"}
    try:
        window = oda_cart_delivery_window(selected, today=cart_time.astimezone(store_zone("oda")).date())
    except HouseholdError:
        # A new display format can still report an existing selection; never invent its date.
        return result
    result.update(date=window["date"], start_local_time=window["start"], end_local_time=window["end"],
                  slot_ref=f"oda:{window['date']}:{selected['slot_id']}")
    local = checked.astimezone(store_zone("oda"))
    if (window["date"], window["start"]) <= (local.date().isoformat(), local.strftime("%H:%M")):
        result["reservation_status"] = "past_window"
    return result


def observed_options(frame, cart, reads, cart_time, checked):
    expected = date_reads(frame)
    if not isinstance(reads, list) or not 2 <= len(reads) <= len(expected):
        raise ValueError("supply the ordered Oda delivery reads beginning with today and tomorrow")
    if expected[0]["arguments"]["delivery_date"] != one_off_dates(checked, "oda")[0]:
        raise ValueError("the Oda local date changed; request fresh delivery options")
    current = current_selection(cart, cart_time, checked)
    slots, dates, cutoffs = [], [], {}
    previous_time = cart_time
    selected_reference = None
    for index, (actual, required) in enumerate(zip(reads, expected)):
        if index >= 2 and slots:
            raise ValueError("the Oda delivery search already returned an alternative")
        fields = {"read_id", "plugin_id", "tool", "arguments", "observed_at", "delivery"}
        if (not isinstance(actual, dict) or actual.keys() != fields
                or any(actual[k] != required[k] for k in ("read_id", "plugin_id", "tool", "arguments"))):
            raise ValueError("use the original dated Oda delivery frame in order")
        observed = hosted_oda.response_time(actual["observed_at"])
        if not previous_time <= observed <= checked:
            raise ValueError("Oda delivery observations changed time or order")
        previous_time = observed
        data = hosted_oda.provider_fields(actual["delivery"])
        day = required["arguments"]["delivery_date"]
        hosted_oda.delivery_view(data, required["arguments"])  # Checks date, unique slot IDs and the original Oda schema.
        dates.append(day)
        for row in data["slots"]:
            slot = normalize_retail_delivery_slot(row)
            ref = slot["slot_ref"]
            cutoff = hosted_oda.response_time(row["cutoffTime"]) if row.get("cutoffTime") is not None else None
            if slot["selected"]:
                if (current is None or current["provider_slot_id"] != slot["provider_slot_id"]
                        or current.get("slot_ref", ref) != ref or selected_reference is not None):
                    raise ValueError("the cart and dated Oda reads disagree on the current selection")
                zone = store_zone("oda")
                start = hosted_oda.response_time(slot["start_at"]).astimezone(zone)
                end = hosted_oda.response_time(slot["end_at"]).astimezone(zone)
                if ("start_local_time" in current and (current["start_local_time"] != start.strftime("%H:%M")
                        or current["end_local_time"] != end.strftime("%H:%M"))):
                    raise ValueError("the selected Oda cart window changed between reads")
                selected_reference = ref
                current.update(slot_ref=ref, date=day, start_at=slot["start_at"], end_at=slot["end_at"],
                               price_kind=slot["price_kind"], price_ore=slot["price_ore"], source="cart_and_dated_list")
                if cutoff is not None and hosted_oda.response_time(current["cutoff_at"]) != cutoff:
                    raise ValueError("the selected Oda booking cutoff changed between reads")
                if row.get("expireAt") is not None:
                    expiry = hosted_oda.response_time(row["expireAt"])
                    if current["expires_at"]:
                        expiry = min(expiry, hosted_oda.response_time(current["expires_at"]))
                    current["expires_at"] = expiry.isoformat()
                    current["reservation_status"] = "expired" if expiry <= checked else "observed_until_expiry"
                if start <= checked:
                    current["reservation_status"] = "past_window"
                if row["isUnavailable"]:
                    current["listed_availability"] = "unavailable"
                    if current["reservation_status"] in ("observed_until_expiry", "expiry_unknown"):
                        current["reservation_status"] = "reported_unavailable"
                elif row["isFull"]:
                    current["listed_availability"] = "full"
                continue
            if (current and current.get("slot_ref") == ref
                    and current["reservation_status"] in {"observed_until_expiry", "expiry_unknown"}):
                raise ValueError("the selected Oda cart window changed between reads")
            if row["isFull"] or row["isUnavailable"] or hosted_oda.response_time(slot["start_at"]) <= checked:
                continue
            if cutoff is not None and cutoff <= checked:
                continue
            slots.append(slot)
            cutoffs[ref] = cutoff.isoformat() if cutoff is not None else None
    if not slots and len(reads) < len(expected):
        raise ValueError("continue with the next issued dated Oda frame while no alternative was observed")
    result = shortlist(slots, dates, checked, "oda")
    result["options_scope"] = "Dated alternatives reported by the attached Oda app for its selected address at each read."
    result["account_address_continuity"] = "unverified"
    result["before_selection"] = "Recheck the intended account, address, cart and exact slot in the delivery reservation workflow."
    result["current_selected"] = current
    for option in result["options"]:
        option["booking_cutoff_at"] = cutoffs[option["slot_ref"]]
    return result, previous_time

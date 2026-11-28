"""One-time native MENY merchant and Vipps controls."""

from datetime import datetime, timedelta, timezone
import re

from clients import dots, dots_meny_delivery as delivery
from core import HouseholdError
from meny import CHECKOUT_URL


ORIGIN = "https://api.vipps.no"
PATH = "/dwo-api-application/v1/deeplink/vippsgateway"
PHONE_LABELS = {"Next", "Neste", "Continue to pay with Vipps"}
PAYMENT_STATE = "native_meny_payment"


def guard_for(attempt_id):
    # Use the existing purchase fence so older runners stop before store mutations.
    return {"status": "uncertain", "provider": "meny", PAYMENT_STATE: attempt_id}


def guard_present(state):
    return PAYMENT_STATE in (state.get("pending_checkout") or {})


def leases_expired(record):
    now = datetime.now(timezone.utc)
    merchant = record.get("merchant") or {}
    phone_stage = record.get("phone") or {}
    if "expires_at" not in merchant or ("call_id" in phone_stage and "expires_at" not in phone_stage):
        return False
    return now >= dots.timestamp(merchant["expires_at"]) and (
        "expires_at" not in phone_stage or now >= dots.timestamp(phone_stage["expires_at"]))


def replace(store, key, before, after, *, release=None, order_fences=None):
    with store.locked() as state:
        if (state.get(key) != before or (release and state.get("pending_checkout") != guard_for(release))
                or (order_fences is not None and state.get("order_change") != order_fences[0])):
            raise HouseholdError("the original MENY payment or order changed")
        state[key] = after
        if release:
            state["pending_checkout"] = None
        if order_fences is not None:
            state["order_change"] = order_fences[1]


def verify_subtotal(items, breakdown):
    if not breakdown or breakdown["status"] != "itemized":
        raise HouseholdError("the complete itemized MENY reservation is required")
    package_total = sum(line["quantity"] * line["unit_price_ore"] for line in items.values())
    subtotal = breakdown["product_subtotal_ore"]
    if (package_total != subtotal
            and not (breakdown["discounts_already_in_subtotal"] is True
                     and package_total + breakdown["discounts_ore"] == subtotal)):
        raise HouseholdError("the MENY package prices do not match the reviewed goods subtotal")


def phone(host, key, record, attempt_id, expected_ore, expires):
    """Bind a unique private phone form and allow at most one request."""
    if "phone" in record or "confirmation_observed_at" in record or "order_id" in record:
        raise HouseholdError("reconcile the original MENY Vipps request without sending it again")
    merchant = record.get("merchant") or {}
    if (merchant.get("ending") == "not_dispatched" or "emitted_at" not in merchant
            or record["tab"] != host.config["browser_binding"]["tab_id"] or expected_ore <= 0):
        raise HouseholdError("the original MENY merchant click or exact Vipps charge is unavailable")
    deadline = min(expires, dots.timestamp(merchant["emitted_at"]) + timedelta(minutes=3))
    if datetime.now(timezone.utc) >= deadline:
        raise HouseholdError("the exact MENY Vipps continuation expired; reconcile the original attempt")
    facts, observed = host.exchange("observe_meny_vipps_form", {"attempt_id": attempt_id,
                                    "merchant_call_id": merchant["call_id"], "amount_ore": expected_ore,
                                    "source_url": CHECKOUT_URL}, observation_time=True)
    fields = {"origin", "path", "location_sha256", "official_url_verified", "direct_transition", "merchant", "currency",
              "amounts_ore", "recipient_verified", "remember_selected", "request_sent", "control", "merchant_call_id"}
    dots.object_fields(facts, fields, fields)
    location = facts["location_sha256"]
    if (facts["origin"] != ORIGIN or facts["path"] != PATH or not isinstance(location, str)
            or re.fullmatch(r"[a-f0-9]{64}", location) is None
            or record.get("gateway_location_sha256", location) != location
            or facts["official_url_verified"] is not True or facts["direct_transition"] is not True
            or facts["merchant_call_id"] != merchant["call_id"]
            or facts["merchant"] != "MENY" or facts["currency"] != "NOK"
            or type(facts["amounts_ore"]) is not list or len(facts["amounts_ore"]) != 1
            or type(facts["amounts_ore"][0]) is not int or facts["amounts_ore"][0] != expected_ore
            or facts["recipient_verified"] is not True or facts["remember_selected"] is not False
            or type(facts["request_sent"]) is not bool or not dots.timestamp(merchant["emitted_at"]) <= observed < deadline):
        raise HouseholdError("verify the exact MENY Vipps gateway, amount and private recipient")
    if facts["request_sent"]:
        if facts["control"] is not None:
            raise HouseholdError("the MENY Vipps form and sent evidence disagree")
        updated = {**record, "gateway_location_sha256": location,
                   "phone": {"location_sha256": location, "amount_ore": expected_ore,
                                       "request_observed_at": observed.isoformat()}}
        replace(host.store, key, record, updated)
        return updated
    control = facts["control"]
    dots.object_fields(control, {"label", "enabled", "count"}, {"label", "enabled", "count"})
    if control["label"] not in PHONE_LABELS or control["enabled"] is not True or type(control["count"]) is not int or control["count"] != 1:
        raise HouseholdError("the unique MENY Vipps continuation is unavailable")
    return host.dispatch_payment(key, record, attempt_id, record["status"], "phone", "send_meny_vipps_request", {
        "attempt_id": attempt_id, "location_sha256": location, "origin": ORIGIN, "path": PATH,
        "amount_ore": expected_ore, "control": control["label"],
    }, min(deadline, observed + timedelta(seconds=45)))


def view(record):
    merchant, phone_stage = record.get("merchant") or {}, record.get("phone") or {}
    return {**delivery.EVIDENCE, "dispatch": False,
            "merchant_click_acknowledged": merchant.get("ending") == "dispatched",
            "vipps_click_acknowledged": phone_stage.get("ending") == "dispatched",
            "vipps_request_observed": "request_observed_at" in phone_stage}


def observe(host, key, record, attempt_id, amounts, *, existing_order=None):
    """Read the live gateway or merchant return before navigating the checkout tab."""
    recorded_ore = (record.get("phone") or {}).get("amount_ore")
    if recorded_ore is not None:
        amounts = (recorded_ore,)
    value, observed = host.exchange("observe_meny_payment_outcome", {
        "attempt_id": attempt_id, "merchant_call_id": record["merchant"]["call_id"],
        "allowed_amounts_ore": amounts, "order_id": existing_order,
    }, observation_time=True)
    common = {"status", "origin", "path"}
    if value.get("status") in {"vipps_form", "vipps_waiting"}:
        fields = common | {"location_sha256", "amount_ore", "recipient_verified", "merchant_call_id"}
        dots.object_fields(value, fields, fields)
        phone_record = record.get("phone") or {}
        location = value["location_sha256"]
        if (host.config["browser_binding"]["tab_id"] != record["tab"] or value["origin"] != ORIGIN or value["path"] != PATH
                or type(value["amount_ore"]) is not int or value["amount_ore"] not in amounts
                or value["merchant_call_id"] != record["merchant"]["call_id"]
                or not isinstance(location, str) or re.fullmatch(r"[a-f0-9]{64}", location) is None
                or record.get("gateway_location_sha256", location) != location
                or phone_record.get("location_sha256", location) != location):
            raise HouseholdError("the original MENY Vipps payment page could not be identified")
        if value["status"] == "vipps_waiting":
            if not phone_record or phone_record.get("ending") == "not_dispatched" or value["recipient_verified"] is not True:
                raise HouseholdError("the observed Vipps request is not bound to the original phone dispatch")
            if "request_observed_at" not in phone_record:
                updated = {**record, "phone": {**phone_record, "request_observed_at": observed.isoformat()}}
                replace(host.store, key, record, updated)
                record = updated
        elif "gateway_location_sha256" not in record:
            updated = {**record, "gateway_location_sha256": location}
            replace(host.store, key, record, updated)
            record = updated
        return value, record, observed

    fields = common | {"account_sha256", "authenticated", "order_id", "confirmation_visible", "no_payment_pending"}
    if value.get("status") == "merchant_confirmed":
        fields |= {"merchant_call_id", "original_return_observed"}
        if existing_order is not None:
            fields.add("visible_update_ack")
    dots.object_fields(value, fields, fields)
    order_id = value["order_id"]
    if (value["origin"] != "https://meny.no" or value["authenticated"] is not True
            or value["account_sha256"] != host.config["browser_binding"]["account_sha256"]
            or value["no_payment_pending"] is not True):
        raise HouseholdError("the original MENY payment has no verified merchant return")
    if value["status"] == "merchant_confirmed":
        paths = {"/kassen/bekreftelse"}
        if existing_order is not None:
            paths.update(f"/{prefix}profil/nettbutikk/bestilling/{existing_order}" for prefix in ("", "trumf-"))
        if (not isinstance(order_id, str) or re.fullmatch(r"[0-9]{1,20}", order_id) is None
                or (existing_order is not None and (order_id != existing_order or value["visible_update_ack"] is not True))
                or value["confirmation_visible"] is not True
                or value["path"] not in paths or value["merchant_call_id"] != record["merchant"]["call_id"]
                or value["original_return_observed"] is not True
                or host.config["browser_binding"]["tab_id"] != record["tab"]):
            raise HouseholdError("the merchant confirmation does not bind the exact original MENY attempt")
    elif (value["status"] != "shop_readback" or order_id is not None
            or value["path"] not in {"/varer", "/kassen", "/trumf-profil/nettbutikk", "/trumf-profil"}
            or value["confirmation_visible"] is not False):
        raise HouseholdError("the original MENY payment remains unresolved")
    return value, record, observed

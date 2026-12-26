"""One-time native MENY merchant and Vipps controls."""

from datetime import datetime, timedelta, timezone
import re

from clients import dots, dots_meny_delivery as delivery
from core import HouseholdError
from meny import CHECKOUT_URL


ORIGIN = "https://api.vipps.no"
PATH = "/dwo-api-application/v1/deeplink/vippsgateway"
CHECKOUT_CONTROL = "Til betaling"
UPDATE_CONTROL = "Send oppdatering"
PHONE_LABELS = ("Next", "Neste", "Continue to pay with Vipps")
PAYMENT_STATE = "native_meny_payment"
UNKNOWN_RECEIPTS = "native_meny_unknown_receipts"
CHECKOUT_RECOVERY_PENDING = "checkout_recovery_pending"


def guard_for(attempt_id):
    # Use the existing purchase fence so older runners stop before store mutations.
    return {"status": "uncertain", "provider": "meny", PAYMENT_STATE: attempt_id}


def dietary_check(state, quote):
    """Check both package identities and ordinary cart names in this MENY household."""
    from dietary_assessment import native_checkout_check

    cart_names = {row["product_id"]: row["name"] for row in quote.get("cart_items", [])}
    lines = quote["items"]
    products = [{"product_id": row["product_id"], "quantity": row["quantity"], "name": row["identity"],
                 "description": cart_names.get(row["product_id"], "")}
                for row in (lines.values() if isinstance(lines, dict) else lines)]
    return native_checkout_check(state["profile"], sorted(products, key=lambda row: row["product_id"]), provider="meny")


def require_current_dietary_check(state, record):
    if "checkout_id" in record or "addition" in record:
        quote = record["quote"]
        if dietary_check(state, quote) != quote.get("dietary_check"):
            raise HouseholdError("the MENY dietary rules changed. Prepare a fresh review before submitting.")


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


def phone_deadline(record, expires):
    return min(expires, dots.timestamp(record["merchant"]["emitted_at"]) + timedelta(minutes=3))


def retirement_window_expired(record):
    if not leases_expired(record):
        return False
    if "phone" in record:
        return True
    return datetime.now(timezone.utc) >= phone_deadline(record, dots.timestamp(record["expires_at"]))


def archived_unknown(state, key, attempt):
    return state.get(UNKNOWN_RECEIPTS, {}).get(key, {}).get(attempt)


def archive_receipt(record):
    fields = ("status", "account", "tab", "checkout_id", "edit_id", "review_id", "review_digest", "expires_at",
              "hold_expires_at", "merchant_expires_at", "merchant",
              "phone", "gateway_location_sha256", "gateway_transition_observed_at", "gateway_amount_ore", "gateway_timeout",
              "gateway_timeout_conflict_observed_at",
              "unknown_review", "archive_review", "original_dispatch_outcome",
              "payment_outcome", "order_creation", "replay_authorized", "recovery_accepted_at", "acceptance_command_id",
              "owner_confirmed_vipps_unapproved", "retained_transition_trace")
    receipt = {name: record[name] for name in fields if name in record}
    merchant = dict(receipt["merchant"])
    if "before_orders" in merchant:
        orders = merchant.pop("before_orders")
        merchant.update(before_order_count=len(orders), before_orders_sha256=delivery.digest(orders))
    receipt.update(merchant=merchant, quote_sha256=delivery.digest(record["quote"]),
                   reservation_ore=record["quote"]["reservation_ore"], journal_sha256=delivery.digest(record))
    if "original" in record:
        original = record["original"]
        receipt["original"] = {name: original[name] for name in
                               ("order_id", "slot_ref", "cutoff_at", "reservation_ore", "product_subtotal_ore")}
        receipt["original_receipt_sha256"] = delivery.digest(original)
    return receipt


def replace(store, key, before, after, *, release=None, order_fences=None, archive_attempt=None):
    with store.locked() as state:
        if (state.get(key) != before or (release and state.get("pending_checkout") != guard_for(release))
                or (order_fences is not None and state.get("order_change") != order_fences[0])):
            raise HouseholdError("the original MENY payment or order changed")
        if after["status"] == "edit_owner_pending" and before.get("status") != "edit_owner_pending":
            require_current_dietary_check(state, after)
        if archive_attempt is not None:
            if (not release or archive_attempt != release or after.get("checkout_id", after.get("edit_id")) != release
                    or after["status"] not in {"edit_archived_unknown", "checkout_archived_unknown"}):
                raise HouseholdError("the unknown MENY receipt must match the exact checkout or edit being released")
            receipts = state.setdefault(UNKNOWN_RECEIPTS, {}).setdefault(key, {})
            ending = archive_receipt(after)
            if archive_attempt in receipts and receipts[archive_attempt] != ending:
                raise HouseholdError("the original unknown MENY receipt has a different accepted ending")
            receipts[archive_attempt] = ending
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


def reject_unattributed_waiting(store, key, record, observed, location, *, direct_transition=False):
    phone_stage = record.get("phone") or {}
    pending = {**record, "phone": {**phone_stage,
               "unattributed_waiting_observed_at": phone_stage.get("unattributed_waiting_observed_at", observed.isoformat())}}
    if "checkout_id" in record:
        # Older runners must stop at the existing purchase guard.
        pending["status"] = CHECKOUT_RECOVERY_PENDING
        if "unattributed_waiting_observed_at" not in phone_stage:
            pending["phone"]["unattributed_waiting_location_sha256"] = location
            if direct_transition:
                pending.setdefault("gateway_location_sha256", location)
                pending.setdefault("gateway_transition_observed_at", observed.isoformat())
    if pending != record:
        replace(store, key, record, pending)
    raise HouseholdError("an unattributed Vipps request keeps the original MENY payment pending")


def timeout_conflicted(record):
    conflict = record.get("gateway_timeout_conflict_observed_at")
    return conflict is not None and dots.timestamp(conflict) >= dots.timestamp(record["gateway_timeout"]["observed_at"])


def record_timeout_conflict(store, key, record, observed):
    if observed < dots.timestamp(record["gateway_timeout"]["observed_at"]):
        return record
    previous = record.get("gateway_timeout_conflict_observed_at")
    if previous is not None and observed <= dots.timestamp(previous):
        return record
    updated = {**record, "gateway_timeout_conflict_observed_at": observed.isoformat()}
    updated.pop("unknown_review", None)
    replace(store, key, record, updated)
    return updated


def phone(host, key, record, attempt_id, expected_ore, expires, *, resume_verified_checkout=False):
    """Bind a unique private phone form and allow at most one request."""
    if any(field in record for field in ("phone", "confirmation_observed_at", "order_id", "unknown_review", "gateway_timeout")):
        raise HouseholdError("reconcile the original MENY Vipps request without sending it again")
    merchant = record.get("merchant") or {}
    if (merchant.get("ending") == "not_dispatched" or "emitted_at" not in merchant
            or record["tab"] != host.config["browser_binding"]["tab_id"] or expected_ore <= 0):
        raise HouseholdError("the original MENY merchant click or exact Vipps charge is unavailable")
    deadline = phone_deadline(record, expires)
    if (resume_verified_checkout and "hold_expires_at" in record
            and re.fullmatch(r"[a-f0-9]{64}", record.get("gateway_location_sha256", ""))):
        # This is the already observed form of the same checkout. The shop's
        # original hold remains the absolute limit, and a fresh form still gates the click.
        deadline = min(expires, dots.timestamp(record["hold_expires_at"]))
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
            or facts["remember_selected"] is not False or type(facts["recipient_verified"]) is not bool
            or type(facts["request_sent"]) is not bool or not dots.timestamp(merchant["emitted_at"]) <= observed < deadline):
        raise HouseholdError("verify the exact MENY Vipps gateway, amount and private recipient")
    if facts["request_sent"]:
        if facts["control"] is not None:
            raise HouseholdError("the MENY Vipps form and sent evidence disagree")
        if record.get("checkout_id") == attempt_id or not facts["recipient_verified"]:
            # This preflight runs before the runner has issued any phone permit.
            reject_unattributed_waiting(host.store, key, record, observed, location, direct_transition=True)
        updated = {**record, "gateway_location_sha256": location,
                   "phone": {"location_sha256": location, "amount_ore": expected_ore,
                                       "request_observed_at": observed.isoformat()}}
        replace(host.store, key, record, updated)
        return updated
    if not facts["recipient_verified"]:
        raise HouseholdError("verify the exact MENY Vipps gateway, amount and private recipient")
    control = facts["control"]
    dots.object_fields(control, {"label", "enabled", "count"}, {"label", "enabled", "count"})
    if control["label"] not in PHONE_LABELS or control["enabled"] is not True or type(control["count"]) is not int or control["count"] != 1:
        raise HouseholdError("the unique MENY Vipps continuation is unavailable")
    return host.dispatch_payment(key, record, attempt_id, record["status"], "phone", "send_meny_vipps_request", {
        "attempt_id": attempt_id, "location_sha256": location, "origin": ORIGIN, "path": PATH,
        "amount_ore": expected_ore, "control": control["label"],
    }, min(deadline, observed + timedelta(seconds=45)))


def recorded_time(value):
    try:
        dots.timestamp(value)
    except (ValueError, OverflowError):
        return False
    return True


def recorded_location(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def observed_phone_request(stage):
    return (isinstance(stage, dict) and type(stage.get("amount_ore")) is int and stage["amount_ore"] > 0
            and recorded_location(stage.get("location_sha256")) and recorded_time(stage.get("request_observed_at")))


def dispatch_receipt(stage, allowed_controls, *, phone=False):
    if not isinstance(stage, dict):
        return {"status": "outcome_unknown"}
    if not stage:
        return {"status": "no_permit_recorded"}
    if phone:
        # A gateway observation can exist before the runner issues a phone permit.
        fields = set(stage)
        if ("unattributed_waiting_observed_at" in fields and recorded_time(stage["unattributed_waiting_observed_at"])
                and ("unattributed_waiting_location_sha256" not in fields
                     or recorded_location(stage["unattributed_waiting_location_sha256"]))):
            fields.difference_update(("unattributed_waiting_observed_at", "unattributed_waiting_location_sha256"))
        if not fields or (fields == {"location_sha256", "amount_ore", "request_observed_at"}
                          and observed_phone_request(stage)):
            return {"status": "no_permit_recorded"}
    status = "outcome_unknown"
    call_id = stage.get("call_id")
    if not isinstance(call_id, str) or not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", call_id):
        return {"status": status}
    if stage.get("ending") == "dispatched":
        status = "click_acknowledged"
    elif stage.get("ending") == "not_dispatched":
        status = "stopped_before_click"
    receipt = {"status": status}
    if stage.get("reviewed_control") in allowed_controls:
        receipt["reviewed_control"] = stage["reviewed_control"]
    return receipt


def view(record):
    merchant_control = UPDATE_CONTROL if "edit_id" in record else CHECKOUT_CONTROL
    merchant = dispatch_receipt(record.get("merchant", {}), (merchant_control,))
    phone_stage = record.get("phone", {})
    phone = dispatch_receipt(phone_stage, PHONE_LABELS, phone=True)
    return {**delivery.EVIDENCE, "dispatch": False,
            "merchant_dispatch": merchant, "vipps_dispatch": phone,
            "merchant_click_acknowledged": merchant["status"] == "click_acknowledged",
            "vipps_click_acknowledged": phone["status"] == "click_acknowledged",
            "vipps_request_observed": observed_phone_request(phone_stage)}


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
        form = value["status"] == "vipps_form"
        dots.object_fields(value, fields | {"direct_transition"} if form else fields, fields)
        phone_record = record.get("phone") or {}
        location = value["location_sha256"]
        if (host.config["browser_binding"]["tab_id"] != record["tab"] or value["origin"] != ORIGIN or value["path"] != PATH
                or type(value["amount_ore"]) is not int or value["amount_ore"] not in amounts
                or type(value["recipient_verified"]) is not bool
                or value["merchant_call_id"] != record["merchant"]["call_id"]
                or not isinstance(location, str) or re.fullmatch(r"[a-f0-9]{64}", location) is None
                or "direct_transition" in value and type(value["direct_transition"]) is not bool
                or record.get("gateway_location_sha256", location) != location
                or phone_record.get("unattributed_waiting_location_sha256", location) != location
                or phone_record.get("location_sha256", location) != location):
            raise HouseholdError("the original MENY Vipps payment page could not be identified")
        timeout = record.get("gateway_timeout")
        binding = host.config["browser_binding"]
        if (timeout and timeout["location_sha256"] == location and timeout["merchant_call_id"] == value["merchant_call_id"]
                and timeout["phone_call_id"] == phone_record.get("call_id")
                and timeout["browser_id"] == binding["browser_id"] and timeout["tab_id"] == binding["tab_id"]):
            record = record_timeout_conflict(host.store, key, record, observed)
            if form:
                return value, record, observed
        if value["status"] == "vipps_waiting":
            recipient_verified = value["recipient_verified"]
            bound_phone = (phone_record.get("location_sha256") == location
                           and phone_record.get("amount_ore") == value["amount_ore"])
            if existing_order is not None:
                transition = record.get("gateway_transition_observed_at")
                known_amount = record.get("gateway_amount_ore")
                if known_amount is None and len(set(amounts)) == 1:
                    known_amount = amounts[0]
                bound_form = (record.get("gateway_location_sha256") == location and transition is not None
                              and dots.timestamp(record["merchant"]["emitted_at"]) <= dots.timestamp(transition) <= observed
                              and known_amount == value["amount_ore"])
                if not recipient_verified or not (bound_form or bound_phone):
                    reject_unattributed_waiting(host.store, key, record, observed, location)
            else:
                permitted = bound_phone and phone_record.get("call_id") and phone_record.get("ending") in (None, "dispatched")
                if not permitted and (record.get("gateway_location_sha256") == location or bound_phone):
                    reject_unattributed_waiting(host.store, key, record, observed, location)
                if not permitted or not recipient_verified:
                    raise HouseholdError("the observed Vipps request is not bound to the original phone dispatch")
            if "request_observed_at" not in phone_record:
                updated = {**record, "phone": {**phone_record, "location_sha256": location,
                           "amount_ore": value["amount_ore"], "request_observed_at": observed.isoformat()}}
                if existing_order is None:
                    updated["status"] = CHECKOUT_RECOVERY_PENDING
                replace(host.store, key, record, updated)
                record = updated
        else:
            updates = {}
            if "gateway_location_sha256" not in record:
                updates["gateway_location_sha256"] = location
            if value.get("direct_transition") is True and "gateway_transition_observed_at" not in record:
                updates["gateway_transition_observed_at"] = observed.isoformat()
            if existing_order is not None and value.get("direct_transition") is True and "gateway_amount_ore" not in record:
                updates["gateway_amount_ore"] = value["amount_ore"]
            if updates:
                updated = {**record, **updates}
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

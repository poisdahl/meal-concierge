"""Review, submit and reconcile a MENY purchase in the Dot's cloud browser."""

from datetime import datetime, timedelta, timezone
import re

from clients import dots, dots_meny_delivery as delivery, dots_meny_edit as edit
from clients import dots_meny_handoff as handoff, dots_meny_payment as payment
from core import HouseholdError
from meny import CHECKOUT_URL


STATE_KEY = "native_meny_checkout"
ACTIONS = {"prepare_native", "submit_native", "request_vipps", "reconcile_native"}
FINISHED = {"checkout_confirmed", "checkout_not_submitted", "checkout_order_cancelled", "checkout_order_delivered_unverified"}
READS_BY_ACTION = {
    "request_vipps": {"observe_meny_vipps_form", "send_meny_vipps_request", "observe_meny_payment_outcome"},
    "reconcile_native": {"observe_meny_payment_outcome", "read_meny_checkout_receipt"},
}


def validate(request):
    fields = {"operation", "action"}
    action = request["action"]
    if action != "prepare_native":
        fields.add("checkout_id")
    if action == "submit_native":
        fields |= {"review_digest", "approved_reservation_ore"}
    dots.object_fields(request, fields, fields)
    if "checkout_id" in request and not edit.canonical_uuid(request["checkout_id"]):
        raise ValueError("use the exact original MENY checkout reference")
    if action == "submit_native" and (not edit.fingerprint(request["review_digest"]) or not edit.amount(request["approved_reservation_ore"])):
        raise ValueError("use the exact owner-approved MENY checkout review and reservation")


def history(host):
    result = host.exchange("read_meny_checkout_history", {"limit": 5})
    fields = {"source_origin", "source_path", "authenticated", "account_sha256", "ready", "order_ids", "empty_verified"}
    dots.object_fields(result, fields, fields)
    edit.check_account(host, result)
    ids = result["order_ids"]
    if (result["source_origin"] != "https://meny.no" or result["source_path"] != "/trumf-profil/nettbutikk"
            or result["ready"] is not True or not isinstance(ids, list) or len(ids) > 5
            or any(not isinstance(order, str) or re.fullmatch(r"[0-9]{1,20}", order) is None for order in ids)
            or len(set(ids)) != len(ids) or result["empty_verified"] is not (not ids)):
        raise HouseholdError("verify the original account's exact current MENY order history")
    return ids


def view(record):
    return {**payment.view(record), "status": record["status"], "checkout_id": record["checkout_id"],
            **{field: record[field] for field in ("quote", "review_digest", "expires_at", "order_id",
                                                   "confirmation_observed_at") if field in record}}


def handle(host, store, request, command_id):
    action = request["action"]
    state = store.read()
    record = state.get(STATE_KEY)
    context = edit.account_binding(host)
    guard = payment.guard_for(record["checkout_id"]) if record and record["status"] == "checkout_pending" else None
    if (any(state.get(key) for key in delivery.ORDINARY - {"pending_checkout"})
            or state.get("pending_checkout") != guard or edit.active(state)
            or (state.get(delivery.STATE_KEY) or {}).get("status") in delivery.PENDING):
        raise HouseholdError("reconcile the original MENY operation before working on checkout")
    if action == "prepare_native":
        if guard:
            raise HouseholdError("reconcile the original MENY checkout without submitting again")
        reviewed = handoff.checkout(host, native=True)
        if "quote" not in reviewed:
            return reviewed
        tab = host.config["browser_binding"]["tab_id"]
        quote = reviewed["quote"]
        expires = min(datetime.now(timezone.utc) + timedelta(minutes=5), dots.timestamp(reviewed["hold_expires_at"]))
        prepared = {"status": "checkout_review", "checkout_id": command_id, "account": context, "tab": tab,
                    "quote": quote, "expires_at": expires.isoformat(), "review_digest": delivery.digest({
                        "checkout_id": command_id, "quote": quote, "account": context, "tab": tab,
                    })}
        payment.replace(store, STATE_KEY, record, prepared)
        return view(prepared)
    if not record or record["checkout_id"] != request["checkout_id"] or record["account"] != context:
        raise HouseholdError("use the exact original MENY checkout and account")
    if action == "submit_native":
        return submit(host, store, record, request)
    if record["status"] != "checkout_pending":
        if action == "reconcile_native" and record["status"] in FINISHED:
            return {**view(record), "observation_scope": "historical"}
        raise HouseholdError("the original MENY checkout has no pending payment")
    if action == "request_vipps":
        updated = payment.phone(host, STATE_KEY, record, record["checkout_id"], record["quote"]["reservation_ore"],
                                dots.timestamp(record["expires_at"]))
        return view(updated)
    return reconcile(host, store, record)


def submit(host, store, record, request):
    now = datetime.now(timezone.utc)
    expires = dots.timestamp(record["expires_at"])
    quote = record["quote"]
    if (record["status"] != "checkout_review" or record["review_digest"] != request["review_digest"]
            or quote["reservation_ore"] != request["approved_reservation_ore"] or now >= expires
            or record["tab"] != host.config["browser_binding"]["tab_id"]):
        raise HouseholdError("the exact MENY checkout approval expired, changed or was used")
    original_orders = history(host)
    reviewed = handoff.checkout(host, native=True)
    if reviewed.get("quote") != quote:
        raise HouseholdError("the MENY checkout changed; prepare a new exact review")
    deadline = min(expires, dots.timestamp(reviewed["hold_expires_at"]))
    result = host.dispatch_payment(STATE_KEY, record, record["checkout_id"], "checkout_pending", "merchant",
                                   "submit_meny_checkout", {"url": CHECKOUT_URL, "control": "Til betaling",
                                    "checkout_id": record["checkout_id"], "review_digest": record["review_digest"],
                                    "quote": quote, "before_orders": original_orders}, deadline, payment_expires=deadline)
    if result["merchant"]["ending"] == "not_dispatched":
        return close_stopped_checkout(store, result)
    return view(result)


def close_stopped_checkout(store, record):
    stopped = {**record, "status": "checkout_not_submitted"}
    payment.replace(store, STATE_KEY, record, stopped, release=record["checkout_id"])
    return view(stopped)


def reconcile(host, store, record):
    checkout_id = record["checkout_id"]
    quote = record["quote"]
    if record["merchant"].get("ending") == "not_dispatched":
        return close_stopped_checkout(store, record)
    if "order_id" not in record:
        value, record, observed = payment.observe(host, STATE_KEY, record, checkout_id, (quote["reservation_ore"],))
        if value["status"] != "merchant_confirmed":
            return {**view(record), "payment_state": value["status"]}
        order_id = value["order_id"]
        if order_id in record["merchant"]["before_orders"]:
            raise HouseholdError("the returned MENY order was already present before this checkout")
        attached = {**record, "order_id": order_id, "confirmation_observed_at": observed.isoformat()}
        payment.replace(store, STATE_KEY, record, attached)
        record = attached
    order_id = record["order_id"]
    result = host.exchange("read_meny_checkout_receipt", {"order_id": order_id})
    fields = {"url", "order_id", "authenticated", "account_sha256", "status"}
    status = result.get("status")
    if status == "delivered":
        fields.add("no_payment_pending")
    elif status != "cancelled":
        fields |= {"address_sha256", "slot_ref", "delivery_display", "reservation_ore", "items_complete", "item_count", "items"}
    dots.object_fields(result, fields, fields)
    edit.check_account(host, result)
    if result["order_id"] != order_id or result["url"] not in {
            f"https://meny.no/{prefix}profil/nettbutikk/bestilling/{order_id}" for prefix in ("", "trumf-")}:
        raise HouseholdError("the MENY receipt does not identify the exact original purchase")
    if status == "cancelled":
        return close_order(store, record, "checkout_order_cancelled")
    if status == "delivered":
        if result["no_payment_pending"] is not True:
            raise HouseholdError("verify the original MENY delivery and that its payment is no longer pending")
        return close_order(store, record, "checkout_order_delivered_unverified")
    if (status not in {"confirmed", "editable"} or result["address_sha256"] != quote["address_sha256"]
            or edit.window(result["slot_ref"], result["delivery_display"]) != quote["delivery"]["slot_ref"]
            or type(result["reservation_ore"]) is not int or result["reservation_ore"] != quote["reservation_ore"]
            or result["items_complete"] is not True):
        raise HouseholdError("the exact MENY receipt has not confirmed the original purchase")
    items = edit.items_view(result["items"], result["item_count"])
    expected = {key: line["quantity"] for key, line in quote["items"].items()}
    if {key: line["quantity"] for key, line in items.items()} != expected:
        raise HouseholdError("the exact MENY receipt does not show the reviewed packages")
    return close_order(store, record, "checkout_confirmed")


def close_order(store, record, status):
    updated = {**record, "status": status, "order_observed_at": datetime.now(timezone.utc).isoformat()}
    payment.replace(store, STATE_KEY, record, updated, release=record["checkout_id"])
    return view(updated)

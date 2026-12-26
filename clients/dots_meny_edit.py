"""Review, submit and reconcile a staged MENY order edit."""
from datetime import date, datetime, time, timedelta, timezone
import re
import uuid
from zoneinfo import ZoneInfo

from clients import dots, dots_meny_delivery as delivery, dots_meny_payment as payment
from clients.dots_meny_payment import UPDATE_CONTROL
from core import HouseholdError, money_cents
from meny import (CHECKOUT_URL, STORE_URL, MENY_MONTH_NAMES, MENY_WEEKDAY_NAMES, meny_delivery_window_identity,
                  normalize_checkout_payment_snapshot, normalize_delivery_slot_ref, normalize_product_ref)


STATE_KEY = "native_meny_edit"
ACTIONS = {"change_begin", "change_bind_reduction", "change_review", "change_approve", "change_submit", "change_request_vipps",
           "change_reconcile", "change_discard", "change_archive_unknown"}
ACTIVE = {"edit_draft", "edit_review", "edit_owner_pending", "edit_native_pending"}
READS_BY_ACTION = {
    "change_bind_reduction": {"read_meny_reduction_target"},
    "change_review": {"review_edit_checkout"},
    "change_approve": {"read_edit_receipt", "review_edit_checkout"},
    "change_submit": {"read_edit_receipt", "review_edit_checkout", "submit_meny_edit"},
    "change_request_vipps": {"observe_meny_vipps_form", "send_meny_vipps_request", "observe_meny_payment_outcome"},
    "change_reconcile": {"observe_edit_handoff", "observe_meny_payment_outcome", "read_edit_receipt"},
    "change_discard": {"observe_edit_handoff", "observe_meny_payment_outcome", "read_edit_receipt",
                       "verify_observation_context", "get_cart"},
    "change_archive_unknown": {"observe_meny_payment_outcome", "read_edit_receipt", "verify_observation_context", "get_cart"},
}
CHANGES = {"addition", "reduction", "delivery_change"}


def active(state):
    return (state.get(STATE_KEY) or {}).get("status") in ACTIVE


def order_fence(record):
    if record and record["status"] in ACTIVE and {"reduction", "delivery_change"} & record.keys():
        return {"status": "native_meny_edit", "edit_id": record["edit_id"]}
    return None


def has_update_ack(record):
    return record.get("confirmation_visible_update") is True


def exact_fields(value, fields):
    dots.object_fields(value, fields, fields)


def fingerprint(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def canonical_uuid(value):
    return isinstance(value, str) and str(uuid.UUID(value)) == value


def identity(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 220 or not value.isprintable()
            or value != " ".join(value.split())):
        raise HouseholdError("use the complete visible MENY product and package identity")
    return value.casefold()


def quantity(value):
    return type(value) is int and 1 <= value <= 1000


def amount(value):
    return type(value) is int and 1 <= value <= 100_000_000


def product_path(value):
    if normalize_product_ref(value) != value:
        raise HouseholdError("use the exact MENY product path")
    dots.public_path(value)
    return value


def validate(request):
    action = request["action"]
    fields = {"operation", "action"}
    if action == "change_begin":
        selected = CHANGES & request.keys()
        if len(selected) != 1:
            raise ValueError("choose exactly one MENY addition, reduction or delivery change")
        kind, = selected
        exact_fields(request, fields | {"order_id", kind})
        if not isinstance(request["order_id"], str) or re.fullmatch(r"[0-9]{1,20}", request["order_id"]) is None:
            raise ValueError("use the exact original MENY order number")
        change = request[kind]
        if kind == "delivery_change":
            exact_fields(change, {"slot_ref"})
            if normalize_delivery_slot_ref(change["slot_ref"])[0] != change["slot_ref"]:
                raise ValueError("use an exact dated target MENY delivery window")
        else:
            exact_fields(change, {"product_id", "identity", "quantity"})
            product_path(change["product_id"])
            identity(change["identity"])
            if not quantity(change["quantity"]) and not (kind == "reduction" and type(change["quantity"]) is int
                                                          and change["quantity"] == 0):
                raise ValueError("the MENY item change needs an exact package quantity")
        return
    fields |= {"edit_id"}
    approval = action in {"change_approve", "change_submit"}
    if approval:
        fields |= {"review_id", "review_digest", "approved_reservation_ore"}
    if action == "change_discard":
        fields |= {"owner_confirmed_no_submit"}
    if action == "change_request_vipps":
        fields |= {"approved_phone_amount_ore", "amount_scope"}
    optional = {"accept_observed_digest"} if action == "change_reconcile" else set()
    if approval:
        optional.add("dietary_review_digest")
    if action == "change_archive_unknown":
        fields.add("original_executor_stopped")
        approval_fields = {"archive_digest", "owner_accepted_unknown", "owner_confirmed_no_pending_payment"}
        if approval_fields & request.keys():
            fields |= approval_fields
    dots.object_fields(request, fields | optional, fields)
    if not canonical_uuid(request["edit_id"]):
        raise ValueError("use the original MENY edit reference")
    if approval and (not canonical_uuid(request["review_id"])
            or not fingerprint(request["review_digest"]) or not amount(request["approved_reservation_ore"])):
        raise ValueError("use the exact owner-approved MENY edit review and reservation")
    if action == "change_discard" and request["owner_confirmed_no_submit"] is not True:
        raise ValueError("the owner must confirm no original edit submission or payment")
    if action == "change_request_vipps" and (not amount(request["approved_phone_amount_ore"])
            or request["amount_scope"] not in ("increase", "revised_reservation")):
        raise ValueError("approve the exact MENY Vipps amount and whether it is a reservation update or an increase")
    if "accept_observed_digest" in request and not fingerprint(request["accept_observed_digest"]):
        raise ValueError("use the exact owner-accepted MENY receipt discrepancy")
    if action == "change_archive_unknown" and (request["original_executor_stopped"] is not True
            or ("archive_digest" in request and (request["owner_accepted_unknown"] is not True
                                                  or request["owner_confirmed_no_pending_payment"] is not True
                                                  or not fingerprint(request["archive_digest"])))):
        raise ValueError("archive only the exact owner-accepted unknown MENY edit after its executor stopped")


def account_binding(host):
    binding = host.config.get("browser_binding")
    if not binding:
        raise HouseholdError("the native MENY cloud browser and account binding are required")
    return {key: value for key, value in binding.items() if key != "tab_id"}


def check_account(host, result):
    if (result["authenticated"] is not True
            or result["account_sha256"] != host.config["browser_binding"]["account_sha256"]):
        raise HouseholdError("the original authenticated MENY account changed")


def window(value, display):
    ref, _ = normalize_delivery_slot_ref(value)
    if ref != value:
        raise HouseholdError("use the exact dated MENY delivery window")
    day_text, span = ref[len("meny:"):].split("T", 1)
    day = date.fromisoformat(day_text)
    expected = f"{MENY_WEEKDAY_NAMES[day.weekday()]} {day.day}. {MENY_MONTH_NAMES[day.month - 1]} kl. {span.replace('/', '-')}"
    if meny_delivery_window_identity(display) != meny_delivery_window_identity(expected):
        raise HouseholdError("the MENY delivery window changed")
    return ref


def window_time(ref, *, end=False):
    day, span = ref[len("meny:"):].split("T", 1)
    start_time, end_time = span.split("/")
    local = datetime.combine(date.fromisoformat(day), time.fromisoformat(end_time if end else start_time),
                             ZoneInfo("Europe/Oslo"))
    if end:
        # Wait through both possible UTC interpretations of a clock change.
        return max(local.astimezone(timezone.utc), local.replace(fold=1).astimezone(timezone.utc))
    return local


def delivered_day(display):
    text = " ".join(display.casefold().split()) if isinstance(display, str) else ""
    numeric = re.fullmatch(r"(\d{1,2})\.(\d{2})\.(\d{4})", text)
    named = re.fullmatch(r"(\d{1,2})\. ([a-z]+)\.? (\d{4})", text)
    if numeric:
        day, month, year = map(int, numeric.groups())
        return date(year, month, day).isoformat()
    if named:
        day, label, year = named.groups()
        for month, name in enumerate(MENY_MONTH_NAMES, 1):
            if label in (name, name[:3]):
                return date(int(year), month, int(day)).isoformat()
    raise HouseholdError("the exact delivered MENY date could not be verified")


def items_view(lines, count, *, quote=False):
    if (not isinstance(lines, list) or not 1 <= len(lines) <= 100
            or type(count) is not int or not 1 <= count <= 10000):
        raise HouseholdError("the complete MENY order lines are required")
    items, products = {}, set()
    for line in lines:
        fields = {"identity", "quantity"} | ({"product_id", "unit_price_ore"} if quote else set())
        exact_fields(line, fields)
        key = identity(line["identity"])
        if key in items or not quantity(line["quantity"]):
            raise HouseholdError("the MENY package identities or quantities are ambiguous")
        if quote:
            product = product_path(line["product_id"])
            if product in products or not amount(line["unit_price_ore"]):
                raise HouseholdError("the staged MENY product or price is ambiguous")
            products.add(product)
        items[key] = {**line, "identity": key}
    if sum(line["quantity"] for line in items.values()) != count:
        raise HouseholdError("the MENY order item count changed")
    return items


def receipt(host, order_id, *, phase):
    value = host.exchange("read_edit_receipt", {"order_id": order_id, "phase": phase})
    fields = {"url", "order_number", "authenticated", "account_sha256", "status"}
    terminal_read = phase in {"outcome", "closed_outcome"}
    closure_required = phase in {"discarded", "closed_outcome"}
    if value.get("status") == "cancelled" and terminal_read:
        exact_fields(value, fields)
    else:
        fields |= {"edit_code_sha256", "address_sha256", "slot_ref", "delivery_display", "reservation_ore",
                   "product_subtotal_ore", "items_complete", "item_count", "items"}
        if phase in {"original", "approval"}:
            fields.add("cutoff_at")
        if phase == "approval":
            fields |= {"receipt_browser_id", "receipt_tab_id"}
        if closure_required:
            fields |= {"original_handoff_ended", "no_payment_pending"}
        exact_fields(value, fields)
    check_account(host, value)
    if phase == "approval":
        binding = host.config["browser_binding"]
        tab = value["receipt_tab_id"]
        if (value["receipt_browser_id"] != binding["browser_id"] or not isinstance(tab, str)
                or not 1 <= len(tab) <= 150 or not tab.isprintable() or tab == binding["tab_id"]):
            raise HouseholdError("recheck the original MENY receipt in a separate tab of the same cloud browser")
    if value["order_number"] != order_id or value["url"] not in {
            f"https://meny.no/{prefix}profil/nettbutikk/bestilling/{order_id}" for prefix in ("", "trumf-")}:
        raise HouseholdError("the rendered MENY receipt is not the exact original order")
    if value["status"] == "cancelled" and terminal_read:
        return {"status": "cancelled"}
    delivered = terminal_read and value["status"] == "delivered"
    verified_code = fingerprint(value["edit_code_sha256"]) or terminal_read and value["edit_code_sha256"] is None
    if (not (delivered or value["status"] in {"editable", "confirmed"})
            or not verified_code or not fingerprint(value["address_sha256"])
            or value["items_complete"] is not True
            or not (amount(value["reservation_ore"]) or delivered and value["reservation_ore"] is None)
            or (value["product_subtotal_ore"] is not None and not amount(value["product_subtotal_ore"]))):
        raise HouseholdError("the original MENY order or reservation could not be verified")
    if closure_required and (
            value["original_handoff_ended"] is not True or value["no_payment_pending"] is not True):
        raise HouseholdError("the original MENY owner handoff or payment is still unresolved")
    slot_ref = None if delivered and value["slot_ref"] is None else window(value["slot_ref"], value["delivery_display"])
    result = {"order_id": order_id, "edit_code_sha256": value["edit_code_sha256"],
              "address_sha256": value["address_sha256"], "slot_ref": slot_ref,
              "reservation_ore": value["reservation_ore"], "product_subtotal_ore": value["product_subtotal_ore"],
              "items": items_view(value["items"], value["item_count"])}
    if delivered:
        result["status"] = "delivered"
        result["delivery_day"] = (delivered_day(value["delivery_display"]) if slot_ref is None
                                  else slot_ref[len("meny:"):].split("T", 1)[0])
    if phase in {"original", "approval"}:
        cutoff = dots.timestamp(value["cutoff_at"]).astimezone(timezone.utc)
        if value["status"] != "editable" or not datetime.now(timezone.utc) < cutoff < window_time(slot_ref):
            raise HouseholdError("the original MENY order is no longer editable or its cutoff is unverified")
        result["cutoff_at"] = cutoff.isoformat()
    return result


def same_original_receipt(original, observed, *, check_cutoff):
    optional = {"product_subtotal_ore"}
    if not check_cutoff:
        optional.add("cutoff_at")
    return (all(observed[key] == value for key, value in original.items() if key not in optional)
            and (original["product_subtotal_ore"] is None or observed["product_subtotal_ore"] is None
                 or observed["product_subtotal_ore"] == original["product_subtotal_ore"]))


def requested_change(record):
    return next((key, record[key]) for key in CHANGES if key in record)


def target_window(record):
    return (record.get("delivery_change") or record["original"])["slot_ref"]


def expected_items(record):
    kind, change = requested_change(record)
    items = {key: line["quantity"] for key, line in record["original"]["items"].items()}
    if kind == "addition":
        key = identity(change["identity"])
        items[key] = items.get(key, 0) + change["quantity"]
    if kind == "reduction":
        key = identity(change["identity"])
        if key not in items or change["quantity"] >= items[key]:
            raise HouseholdError("reduce an exact original MENY package to a lower quantity")
        if change["quantity"] == 0:
            del items[key]
        else:
            items[key] = change["quantity"]
        if not items:
            raise HouseholdError("use the separate MENY order cancellation workflow to remove the whole order")
    return items


def bind_reduction(host, store, record):
    target = record.get("reduction")
    original = record["original"]
    if not target or record["status"] != "edit_draft":
        raise HouseholdError("bind the original MENY draft line before reducing it")
    result = host.exchange("read_meny_reduction_target", {"order_id": original["order_id"],
                           "edit_code_sha256": original["edit_code_sha256"], "product_id": target["product_id"]})
    exact_fields(result, {"url", "authenticated", "account_sha256", "order_id", "edit_code_sha256", "ordinary_cart",
                          "product_id", "identity", "quantity"})
    check_account(host, result)
    key = identity(target["identity"])
    if (result["url"] not in {STORE_URL, CHECKOUT_URL} or result["ordinary_cart"] is not False
            or result["order_id"] != original["order_id"] or result["edit_code_sha256"] != original["edit_code_sha256"]
            or result["product_id"] != target["product_id"] or identity(result["identity"]) != key
            or not quantity(result["quantity"]) or result["quantity"] != original["items"][key]["quantity"]):
        raise HouseholdError("the MENY draft does not show the exact unchanged original package")
    updated = {**record, "reduction_target_verified": True}
    replace(store, record, updated)
    return output(updated)


def quote(host, record):
    original = record["original"]
    kind, change = requested_change(record)
    slot = target_window(record)
    if kind == "reduction" and record.get("reduction_target_verified") is not True:
        raise HouseholdError("bind the original MENY draft package before reducing its quantity")
    value, observed = host.exchange("review_edit_checkout", {"order_id": original["order_id"],
                                    "edit_code_sha256": original["edit_code_sha256"], kind: change},
                                    observation_time=True)
    fields = {"url", "authenticated", "account_sha256", "edit_code_sha256", "address_sha256", "slot_ref",
              "ordinary_cart", "abort_available", "submit_label", "items_complete", "item_count", "items", "payment"}
    moving = kind == "delivery_change"
    if moving:
        fields.add("hold_expires_at")
    exact_fields(value, fields)
    check_account(host, value)
    if (value["url"] != CHECKOUT_URL or value["ordinary_cart"] is not False or value["abort_available"] is not True
            or value["submit_label"] != UPDATE_CONTROL or value["items_complete"] is not True
            or value["slot_ref"] != slot
            or any(value[key] != original[key] for key in ("edit_code_sha256", "address_sha256"))):
        raise HouseholdError("the original MENY edit, address or update control changed")
    items = items_view(value["items"], value["item_count"], quote=True)
    expected = expected_items(record)
    if {key: line["quantity"] for key, line in items.items()} != expected:
        raise HouseholdError("the staged MENY basket does not match the original order and exact requested change")
    if not moving:
        target = identity(change["identity"])
        staged = next((key for key, line in items.items() if line["product_id"] == change["product_id"]), None)
        if staged != (target if target in expected else None):
            raise HouseholdError("the staged MENY product path does not match the requested package")
    snapshot = normalize_checkout_payment_snapshot(value["payment"])
    window(slot, snapshot["delivery"])
    breakdown = snapshot.get("price_breakdown")
    payment.verify_subtotal(items, breakdown)
    deadline = dots.timestamp(original["cutoff_at"])
    if moving:
        hold = dots.timestamp(value["hold_expires_at"])
        if not datetime.now(timezone.utc) < hold <= window_time(slot):
            raise HouseholdError("verify the held target MENY window and its unexpired release time")
        deadline = min(deadline, hold)
    return {"items": [items[key] for key in sorted(items)], "price_breakdown": breakdown,
            "price_rows": sorted(snapshot["price_rows"][1]), "reservation_ore": money_cents(snapshot["total"]),
            **({"target_slot_ref": slot} if moving else {})}, observed, deadline


def output(record, **extra):
    original = record["original"]
    merchant = record.get("merchant") or {}
    stopped = {}
    if record["status"] == "edit_native_pending" and merchant.get("ending") == "not_dispatched":
        stopped = {"merchant_stopped_before_click": True, "merchant_permit_expires_at": merchant["expires_at"]}
        if "approval_expires_at" in merchant:
            stopped["approval_expires_at"] = merchant["approval_expires_at"]
    return {"status": record["status"], "edit_id": record["edit_id"], "order_id": original["order_id"],
            "slot_ref": original["slot_ref"], "cutoff_at": original["cutoff_at"],
            "original_reservation_ore": original["reservation_ore"],
            "original_product_subtotal_ore": original["product_subtotal_ore"],
            **payment.view(record), **stopped, "original_confirmation_seen": has_update_ack(record),
            **{key: record[key] for key in ("quote", "review_id", "review_digest", "expires_at",
                                                                "receipt_product_subtotal_ore", "discrepancy",
                                                                "reduction_target_verified", "archive_review")
                                    if key in record}, **extra}


def payment_amounts(record):
    revised = record["quote"]["reservation_ore"]
    return {"increase": revised - record["original"]["reservation_ore"], "revised_reservation": revised}


def replace(store, original, update):
    release = original["edit_id"] if (original and original["status"] == "edit_native_pending"
                                      and (update["status"] not in ACTIVE or update["status"] == "edit_owner_pending")) else None
    before, after = order_fence(original), order_fence(update)
    archive = release if update["status"] == "edit_archived_unknown" else None
    payment.replace(store, STATE_KEY, original, update, release=release, order_fences=(before, after), archive_attempt=archive)


def save_quote(store, record, reviewed, command_id, deadline):
    updated = {**record, "status": "edit_review", "quote": reviewed, "review_id": command_id}
    updated["merchant_expires_at"] = deadline.isoformat()
    updated["expires_at"] = min(datetime.now(timezone.utc) + timedelta(minutes=5), deadline).isoformat()
    updated["review_digest"] = delivery.digest({"edit_id": record["edit_id"], "quote": reviewed,
                                               "review_id": command_id, "tab": record["tab"]})
    replace(store, record, updated)
    return updated


def handle(host, store, request, command_id):
    action = request["action"]
    state = store.read()
    if action in {"change_reconcile", "change_archive_unknown"}:
        archived = payment.archived_unknown(state, STATE_KEY, request["edit_id"])
        if archived is not None:
            if (account_binding(host) != archived["account"] or request.get("accept_observed_digest") is not None
                    or request.get("archive_digest", archived["archive_review"]["digest"]) != archived["archive_review"]["digest"]):
                raise HouseholdError("use the original archived MENY edit and account")
            return output(archived, observation_scope="historical", observed=False)
    record = state.get(STATE_KEY)
    native_pending = record and record["status"] == "edit_native_pending"
    checkout_guard = payment.guard_for(record["edit_id"]) if native_pending else None
    if (state.get("pending_checkout") != checkout_guard or state.get("order_change") != order_fence(record)
            or any(state.get(key) for key in delivery.ORDINARY - {"pending_checkout", "order_change"})
            or (state.get(delivery.STATE_KEY) or {}).get("status") in delivery.PENDING):
        raise HouseholdError("reconcile the original MENY operation before working on an order edit")
    if action == "change_begin":
        if active(state):
            raise HouseholdError("resolve the original MENY order edit before starting a new one")
        host.verify_original_account()
        if host.call("get_cart", {})["items"]:
            raise HouseholdError("keep the ordinary MENY cart; an isolated empty cart is required")
        original = receipt(host, request["order_id"], phase="original")
        kind, change = requested_change(request)
        if kind == "delivery_change":
            target = change["slot_ref"]
            if target == original["slot_ref"] or window_time(target) <= datetime.now(timezone.utc):
                raise HouseholdError("choose a different future MENY delivery window")
        started = {"status": "edit_draft", "edit_id": command_id, "original": original,
                   kind: change, "account": account_binding(host),
                   "tab": host.config["browser_binding"]["tab_id"]}
        expected_items(started)
        replace(store, record, started)
        return output(started, **{kind: change})
    if not record or request["edit_id"] != record["edit_id"] or account_binding(host) != record["account"]:
        raise HouseholdError("use the exact original MENY edit and account")
    if action in {"change_reconcile", "change_discard"}:
        return reconcile(host, store, record, action, request.get("accept_observed_digest"))
    if action == "change_archive_unknown":
        return archive_unknown(host, store, record, request.get("archive_digest"))
    if action == "change_request_vipps":
        if not native_pending:
            raise HouseholdError("the original MENY edit has no Dot-operated payment pending")
        approved = request["approved_phone_amount_ore"]
        if approved != payment_amounts(record)[request["amount_scope"]]:
            raise HouseholdError("the MENY Vipps amount differs from the approved edit amount")
        updated = payment.phone(host, STATE_KEY, record, record["edit_id"], approved,
                                dots.timestamp(record["expires_at"]))
        return output(updated)
    merchant = record.get("merchant") or {}
    stopped = action == "change_approve" and native_pending and merchant.get("ending") == "not_dispatched"
    if stopped:
        if "phone" in record or "confirmation_observed_at" in record:
            raise HouseholdError("the original MENY edit has conflicting submission evidence; keep it pending")
        if "approval_expires_at" not in merchant:
            raise HouseholdError("discard this legacy stopped MENY draft before requesting a new handoff")
        if datetime.now(timezone.utc) < dots.timestamp(merchant["expires_at"]):
            raise HouseholdError("wait for the original MENY submit permit to expire before owner handoff")
    elif record["status"] not in {"edit_draft", "edit_review"}:
        raise HouseholdError("reconcile the original MENY owner handoff without submitting again")
    if (host.config["browser_binding"]["tab_id"] != record["tab"]
            or datetime.now(timezone.utc) >= dots.timestamp(record["original"]["cutoff_at"])):
        raise HouseholdError("the original MENY edit tab or cutoff changed")
    if action == "change_bind_reduction":
        return bind_reduction(host, store, record)
    approval = action in {"change_approve", "change_submit"}
    approved_until = merchant["approval_expires_at"] if stopped else record.get("expires_at")
    if approval and ((not stopped and record["status"] != "edit_review")
            or any(request[key] != record[key] for key in ("review_id", "review_digest"))
            or request["approved_reservation_ore"] != record["quote"]["reservation_ore"]
            or datetime.now(timezone.utc) >= dots.timestamp(approved_until)):
        raise HouseholdError("the exact MENY quote approval expired or changed")
    if approval:
        from dietary_assessment import require_native_dietary_review

        require_native_dietary_review(record["quote"].get("dietary_check"), request)
        original = record["original"]
        observed = receipt(host, original["order_id"], phase="approval")
        if not same_original_receipt(original, observed, check_cutoff=True):
            raise HouseholdError("the committed original MENY order changed; do not submit its stale edit")
    reviewed, observed, deadline = quote(host, record)
    if "addition" in record:
        check = payment.dietary_check(store.read(), reviewed)
        if check:
            reviewed["dietary_check"] = check
    if datetime.now(timezone.utc) >= deadline:
        raise HouseholdError("the MENY edit cutoff or target delivery hold expired during review")
    if stopped and reviewed != record["quote"]:
        raise HouseholdError("the stopped MENY edit quote changed; discard its original draft before a new review")
    if action == "change_review" or reviewed != record["quote"]:
        updated = save_quote(store, record, reviewed, command_id, deadline)
        return output(updated, approval_required=True, quote_changed=approval)
    now = datetime.now(timezone.utc)
    expires = min(dots.timestamp(approved_until), deadline)
    if now >= expires:
        raise HouseholdError("the exact MENY quote approval expired during review")
    admit_by = min(observed + timedelta(minutes=1), expires)
    if now >= admit_by:
        raise HouseholdError("the fresh MENY checkout observation expired before handoff")
    if action == "change_submit":
        payment_expires = min(deadline, dots.timestamp(record.get("merchant_expires_at", record["expires_at"])))
        pending = host.dispatch_payment(STATE_KEY, record, record["edit_id"], "edit_native_pending", "merchant",
                                        "submit_meny_edit", {"url": CHECKOUT_URL, "control": UPDATE_CONTROL,
                                        "edit_id": record["edit_id"], "review_digest": record["review_digest"],
                                        "original": record["original"], "quote": reviewed}, admit_by, payment_expires=payment_expires)
        return output(pending)
    pending = {**record, "status": "edit_owner_pending", "expires_at": approved_until,
               "owner_handoff_admit_by": admit_by.isoformat()}
    replace(store, record, pending)
    return output(pending, owner_handoff_ready=True, next_control=UPDATE_CONTROL,
                  owner_handoff_admit_by=admit_by.isoformat())


def observe_handoff(host, record):
    order_id = record["original"]["order_id"]
    reserve = (record.get("quote") or {}).get("reservation_ore")
    value, observed = host.exchange("observe_edit_handoff", {"order_id": order_id, "reservation_ore": reserve},
                                    observation_time=True)
    fields = {"status", "origin", "path", "order_id", "reservation_ore"}
    if value.get("status") == "edit_confirmed":
        fields.add("visible_update_ack")
    exact_fields(value, fields)
    status = value["status"]
    original_tab = host.config["browser_binding"]["tab_id"] == record["tab"]
    if status == "payment_pending":
        if (not original_tab or record["status"] != "edit_owner_pending" or value["order_id"] is not None
                or value["origin"] != "https://api.vipps.no" or value["path"] != "/dwo-api-application/v1/deeplink/vippsgateway"
                or value["reservation_ore"] != reserve):
            raise HouseholdError("the visible Vipps page is unverified; preserve the original MENY checkout")
    elif status == "edit_confirmed":
        if (not original_tab or record["status"] != "edit_owner_pending" or value["order_id"] != order_id
                or value["visible_update_ack"] is not True
                or value["origin"] != "https://meny.no" or value["path"] not in {
                    "/kassen/bekreftelse", f"/trumf-profil/nettbutikk/bestilling/{order_id}",
                    f"/profil/nettbutikk/bestilling/{order_id}"} or value["reservation_ore"] is not None):
            raise HouseholdError("the current MENY confirmation does not identify the original edit")
    elif (status != "ready_for_readback" or value["origin"] != "https://meny.no"
            or not isinstance(value["path"], str) or not value["path"].startswith("/")
            or value["order_id"] is not None or value["reservation_ore"] is not None):
        raise HouseholdError("the current checkout state is unverified; preserve the original MENY checkout")
    return status, observed


def archive_unknown(host, store, record, accepted):
    if record["status"] == "edit_archived_unknown" and accepted == record["archive_review"]["digest"]:
        return output(record, observation_scope="historical", observed=False)
    if (record["status"] != "edit_native_pending" or has_update_ack(record)
            or record["merchant"].get("ending") == "not_dispatched" or not payment.retirement_window_expired(record)):
        raise HouseholdError("reconcile the original MENY edit; its active or known dispatch cannot be archived as unknown")
    original = record["original"]
    target = target_window(record)
    if "delivery_change" in record and target != record["quote"].get("target_slot_ref"):
        raise HouseholdError("the approved MENY edit delivery window could not be verified")
    end = max(window_time(original["slot_ref"], end=True), window_time(target, end=True))
    # A private phone action can follow the merchant click without reaching the local journal.
    if datetime.now(timezone.utc) < end:
        raise HouseholdError("the original Vipps request may remain open; wait until both MENY delivery windows end or reconcile the exact order")
    payment_facts = {"delivery_windows_ended_at": end.isoformat()}
    if "phone" in record:
        payment_facts["phone_stage_sha256"] = delivery.digest(record["phone"])
    preview = record.get("archive_review") or {}
    if accepted is not None and (preview.get("digest") != accepted
            or datetime.now(timezone.utc) >= dots.timestamp(preview["expires_at"])):
        raise HouseholdError("approve the exact current unknown MENY edit archive review")
    amounts = tuple(amount for amount in payment_amounts(record).values() if amount > 0)
    value, record, observed_at = payment.observe(host, STATE_KEY, record, record["edit_id"], amounts,
                                                  existing_order=original["order_id"])
    if value["status"] == "merchant_confirmed":
        confirmed = {**record, "confirmation_observed_at": observed_at.isoformat(), "confirmation_visible_update": True}
        replace(store, record, confirmed)
        raise HouseholdError("the original MENY update has a merchant confirmation; reconcile its exact receipt")
    if value["status"] != "shop_readback":
        raise HouseholdError("reconcile the original MENY update or open Vipps request before archive")
    host.verify_original_account()
    if host.call("get_cart", {})["items"]:
        raise HouseholdError("verify the original empty MENY cart before archiving the edit")
    current = receipt(host, original["order_id"], phase="discarded")
    if not same_original_receipt(original, current, check_cutoff=False):
        raise HouseholdError("the original MENY order changed; reconcile its exact receipt instead of archiving")
    facts = delivery.digest({"edit_id": record["edit_id"], "review_digest": record["review_digest"],
                             "merchant": record["merchant"]["call_id"], "phone": (record.get("phone") or {}).get("call_id"),
                             "receipt": current, "account": record["account"], "browser_tab": host.config["browser_binding"]["tab_id"],
                             **payment_facts})
    if accepted is None:
        stamp = observed_at.isoformat()
        preview = {"digest": delivery.digest({"facts": facts, "observed_at": stamp}), "facts": facts,
                   "observed_at": stamp, "expires_at": (observed_at + timedelta(minutes=5)).isoformat(),
                   "outcome": "unknown", "original_order_unchanged": True, **payment_facts}
        updated = {**record, "archive_review": preview}
    else:
        if (preview["facts"] != facts or observed_at <= dots.timestamp(preview["observed_at"])
                or datetime.now(timezone.utc) >= dots.timestamp(preview["expires_at"])):
            raise HouseholdError("the unknown MENY edit archive review changed or expired; compare fresh evidence")
        updated = {**record, "status": "edit_archived_unknown", "acceptance_command_id": host.command_id, "archive_review": {
                   **preview, "accepted_observed_at": observed_at.isoformat(), "owner_confirmed_no_pending_payment": True}}
    replace(store, record, updated)
    return output(updated, observed=False, archive_acceptance_required=accepted is None)


def reconcile_discrepancy(store, record, observed, accepted, *, items_match, amounts_match):
    original = record["original"]
    changed_goods = observed["items"] != original["items"]
    changed_reservation = observed["reservation_ore"] is not None and observed["reservation_ore"] != original["reservation_ore"]
    before_subtotal, after_subtotal = original["product_subtotal_ore"], observed["product_subtotal_ore"]
    changed_subtotal = before_subtotal is not None and after_subtotal is not None and before_subtotal != after_subtotal
    moved = observed["slot_ref"] is not None and observed["slot_ref"] != original["slot_ref"]
    delivered = observed.get("status") == "delivered"
    if not delivered and (not has_update_ack(record)
                          or not (changed_goods or changed_reservation or changed_subtotal or moved)):
        result = output(record, observed=False, items_match=items_match, amounts_match=amounts_match,
                        discrepancy_current=False)
        result.pop("discrepancy", None)
        return result
    outcome = {"items": [observed["items"][key] for key in sorted(observed["items"])],
               "reservation_ore": observed["reservation_ore"],
               "product_subtotal_ore": observed["product_subtotal_ore"],
               "delivered": delivered, "window_verified": observed["slot_ref"] is not None}
    if "delivery_change" in record or delivered:
        outcome["slot_ref"] = observed["slot_ref"]
    if delivered:
        outcome["delivery_day"] = observed["delivery_day"]
    digest = delivery.digest({"edit_id": record["edit_id"], "review_digest": record.get("review_digest"),
                              "outcome": outcome})
    previous = record.get("discrepancy")
    discrepancy = {"digest": digest, **outcome}
    updated = {**record, "discrepancy": discrepancy}
    if accepted is not None and previous == discrepancy and accepted == digest:
        updated["status"] = "edit_original_order_delivered" if delivered else "edit_acknowledged_with_drift"
        replace(store, record, updated)
        return output(updated, observed=False, discrepancy_current=True, discrepancy_accepted=True,
                      items_match=items_match, amounts_match=amounts_match)
    if previous != discrepancy:
        replace(store, record, updated)
    return output(updated, observed=False, discrepancy_current=True, discrepancy_acceptance_required=True,
                  items_match=items_match, amounts_match=amounts_match)


def reconcile(host, store, record, action, accepted):
    if record["status"] not in ACTIVE:
        return output(record, observation_scope="historical")
    original = record["original"]
    native = record["status"] == "edit_native_pending"
    if (action == "change_discard" and record["status"] == "edit_owner_pending"
            and datetime.now(timezone.utc) < dots.timestamp(record["owner_handoff_admit_by"])):
        raise HouseholdError("wait for the original MENY handoff admission to expire before discard")
    if native and action == "change_discard":
        merchant = record["merchant"]
        if (merchant.get("ending") != "not_dispatched" or "phone" in record
                or datetime.now(timezone.utc) < dots.timestamp(merchant["expires_at"])):
            raise HouseholdError("reconcile the original MENY submission rather than discarding it")
    if native and action == "change_reconcile":
        if record["merchant"].get("ending") == "not_dispatched":
            return output(record, observed=False)
        if has_update_ack(record):
            handoff, observed_at = "ready_for_readback", None
        else:
            amounts = tuple(amount for amount in payment_amounts(record).values() if amount > 0)
            value, record, observed_at = payment.observe(host, STATE_KEY, record, record["edit_id"], amounts,
                                                          existing_order=original["order_id"])
            if value["status"] in {"vipps_form", "vipps_waiting"}:
                return output(record, observed=False, owner_payment_pending=True,
                              gateway_amount_ore=value["amount_ore"], payment_state=value["status"])
            handoff = "edit_confirmed" if value["status"] == "merchant_confirmed" else "ready_for_readback"
    else:
        handoff, observed_at = observe_handoff(host, record)
    if handoff == "payment_pending":
        return output(record, observed=False, owner_payment_pending=True)
    if action == "change_discard":
        if handoff == "edit_confirmed" or "confirmation_observed_at" in record:
            raise HouseholdError("the original MENY order has a confirmation; reconcile it instead")
        host.verify_original_account()
        if host.call("get_cart", {})["items"]:
            raise HouseholdError("the original ordinary MENY cart has not been restored")
        restored = receipt(host, original["order_id"], phase="discarded")
        if not same_original_receipt(original, restored, check_cutoff=False):
            raise HouseholdError("the untouched original MENY receipt could not be verified")
        ending = "edit_discarded"
    else:
        if handoff == "edit_confirmed" and not has_update_ack(record):
            confirmed = {**record, "confirmation_observed_at": observed_at.isoformat(),
                         "confirmation_visible_update": True}
            replace(store, record, confirmed)
            record = confirmed
        replacement_after_handoff = (record["status"] in {"edit_owner_pending", "edit_native_pending"}
                                     and host.config["browser_binding"]["tab_id"] != record["tab"])
        phase = "closed_outcome" if accepted is not None or replacement_after_handoff else "outcome"
        observed = receipt(host, original["order_id"], phase=phase)
        if observed.get("status") == "cancelled":
            ending = "edit_original_order_cancelled"
        else:
            delivered = observed.get("status") == "delivered"
            wanted_slot = target_window(record)
            exact_window = observed["slot_ref"] == wanted_slot
            has_ack = has_update_ack(record)
            if (observed["address_sha256"] != original["address_sha256"]
                    or (observed["edit_code_sha256"] != original["edit_code_sha256"] and not (has_ack or delivered))):
                raise HouseholdError("the exact original MENY order, address or window changed during readback")
            if delivered and (not exact_window or not has_ack):
                return reconcile_discrepancy(store, record, observed, accepted, items_match=None, amounts_match=None)
            if not exact_window:
                if "delivery_change" in record and observed["slot_ref"] == original["slot_ref"]:
                    return output(record, observed=False, delivery_match=False)
                raise HouseholdError("the observed MENY delivery does not match the approved window")
            if record["status"] not in {"edit_owner_pending", "edit_native_pending"}:
                raise HouseholdError("no original MENY owner handoff to reconcile")
            reviewed = record["quote"]
            items_match = ({key: line["quantity"] for key, line in observed["items"].items()}
                           == {line["identity"]: line["quantity"] for line in reviewed["items"]})
            subtotal = observed["product_subtotal_ore"]
            amounts_match = (observed["reservation_ore"] == reviewed["reservation_ore"]
                             and (subtotal is None or subtotal == reviewed["price_breakdown"]["product_subtotal_ore"]))
            if not items_match or not amounts_match:
                return reconcile_discrepancy(store, record, observed, accepted,
                                             items_match=items_match, amounts_match=amounts_match)
            ending = "edit_observed"
    updated = {**record, "status": ending}
    updated.pop("discrepancy", None)
    if ending == "edit_observed":
        updated["receipt_product_subtotal_ore"] = subtotal
    replace(store, record, updated)
    return output(updated, observed=ending == "edit_observed")

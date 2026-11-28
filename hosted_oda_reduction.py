"""One reviewed reduction of an existing Oda order quantity in a Dot."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hmac
import re
import uuid
from zoneinfo import ZoneInfo

import hosted_oda
from core import HouseholdError, money_cents
from hosted_oda_checkout import order_slot_matches, verified_provider_result
from hosted_oda_delivery import physical_address_fingerprint
from oda_browser import OdaBrowser
from order_reductions import _spec


START = "begin_order_reduction"
BEFORE_WRITE = {"reduction_read", "reduction_review", "reduction_preflight"}
PENDING = {"reduction_dispatched", "reduction_readback"}
FINISHED = {"reduction_verified", "reduction_inactive", "reduction_aborted", "reduction_archived_unknown"}
ACTIONS = {START, "observe_order_reduction", "approve_order_reduction", "recheck_order_reduction",
           "review_order_reduction_archive", "archive_order_reduction_unknown"}


def remaining_quantity(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def begin(value, account):
    from hosted_oda_cart import provider_id, require_fields

    require_fields(value, ("action", "authorized_addresses", "order_id", "product_id", "remaining_quantity"))
    if not isinstance(value["order_id"], str):
        raise ValueError("select the exact Oda order number")
    OdaBrowser._order_url(value["order_id"])
    if value["action"] != START or not provider_id(value["product_id"]) or not remaining_quantity(value["remaining_quantity"]):
        raise ValueError("select one Oda product and its exact desired remaining quantity")
    target = {field: value[field] for field in ("order_id", "product_id", "remaining_quantity")}
    return {"account": account, "status": "reduction_read", "reduction": target}


def matches(record, value, account):
    target = begin(value, account)["reduction"]
    return (all(record.get("reduction", {}).get(field) == expected for field, expected in target.items())
            and hmac.compare_digest(record["account"], account))


def validate(record):
    from hosted_oda_cart import provider_id

    target = record.get("reduction")
    if (not isinstance(target, dict) or record["status"] not in BEFORE_WRITE | PENDING | FINISHED
            or any(field in record for field in ("delivery", "menu", "product_id"))
            or not provider_id(target.get("product_id")) or not remaining_quantity(target.get("remaining_quantity"))
            or not isinstance(target.get("order_id"), str)):
        raise ValueError("the original Oda reduction journal is invalid")
    OdaBrowser._order_url(target["order_id"])


def frame(record):
    from hosted_oda_cart import now

    target = record["reduction"]
    order_id = target["order_id"]
    stamp = now()
    readback = record["status"] == "reduction_readback"
    return {"frame_id": uuid.uuid4().hex, "plugin_id": record["plugin_id"], "issued_at": stamp.isoformat(),
            "expires_at": (stamp + timedelta(minutes=2)).isoformat(),
            "tools": [{"tool": "get_delivery_addresses", "arguments": {}},
                      *({"tool": tool, "arguments": {"order_number": order_id}} for tool in ("get_order", "order_tracking"))],
            "native_browser": {"action": "read_order_reduction_receipt" if readback else "read_order_reduction_form",
                               "receipt_url": OdaBrowser._order_url(order_id), "product_id": target["product_id"],
                               "remaining_quantity": target["remaining_quantity"],
                               "form_url": form_url(order_id)}}


def form_url(order_id):
    return f"https://oda.com/no/account/orders/remove-items/{order_id}/"


def view(record):
    target = record["reduction"]
    return {field: target[field] for field in ("order_id", "product_id", "remaining_quantity", "review",
                                               "review_digest", "result", "last_readback", "dispatch_expires_at",
                                               "archive_review") if field in target}


def receipt(record, value, key):
    target = record["reduction"]
    order_id = target["order_id"]
    readback = record["status"] == "reduction_readback"
    extra = ("original_tab_retired",) if readback else ("remove_items_url", "modifiable_until")
    goods, binding, total, tracking = signed_order(value, key, order_id, extra, readback=readback,
                                                   allow_effective_difference=readback)
    if not readback and value["receipt"]["remove_items_url"] != form_url(order_id):
        raise ValueError("the original order has no eligible Oda item removal")
    return goods, binding, total, tracking


def modification_deadline(value, *, default):
    """Return the lease ceiling and an explicitly reported cutoff if present."""
    from hosted_oda_cart import now

    reported = (value["receipt"]["modifiable_until"], value["order"].get("modificationDeadline"),
                value["tracking"].get("modificationDeadline"))
    deadlines = {hosted_oda.response_time(stamp) for stamp in reported if stamp is not None}
    if len(deadlines) > 1:
        raise ValueError("the Oda order modification deadline is ambiguous")
    reported_deadline = next(iter(deadlines), None)
    # The caller also checks current order-specific eligibility. The original
    # delivery start is a lease ceiling when the merchant reports no cutoff.
    deadline = reported_deadline or default
    if deadline <= now():
        raise ValueError("the Oda order modification deadline expired")
    return deadline.astimezone(timezone.utc), reported_deadline is not None


def original_window(binding, observed, *, require_future=True):
    spans = re.findall(r"\b(\d{1,2})(?::(\d{2}))?\s*[-–—]\s*(\d{1,2})(?::(\d{2}))?(?![:\d])", binding["delivery_display"])
    if len(spans) != 1:
        raise ValueError("read the exact current Oda delivery date and hours")
    start_hour, start_minute, end_hour, end_minute = (int(item or 0) for item in spans[0])
    day = date.fromisoformat(binding["delivery_date"])
    oslo = ZoneInfo("Europe/Oslo")
    start = datetime.combine(day, time(start_hour, start_minute), oslo)
    end = datetime.combine(day, time(end_hour, end_minute), oslo)
    slot = {"slot_ref": f"original:{day}", "provider_slot_id": None,
            "start_at": start.isoformat(), "end_at": end.isoformat(),
            "price_ore": None, "price_kind": "unavailable", "selected": True}
    if (not start < end or require_future and observed >= start
            or any(not order_slot_matches(slot, binding[field], observed) for field in ("delivery_display", "provider_slot"))):
        raise ValueError("the official Oda order and original signed-in delivery hours do not agree")
    return start, end


def signed_order(value, key, order_id, extra_fields, *, readback, allow_effective_difference=False):
    from hosted_oda_cart import address_selection, provider_id, require_fields

    browser = value["receipt"]
    fields = ("url", "browser_id", "tab_id", "order_number", "address_edit_path", "address_label",
              "delivery_date", "delivery_display", "total_ore", "rows")
    require_fields(browser, (*fields, *extra_fields))
    order = verified_provider_result(value["order"])
    arguments = {"order_number": order_id}
    hosted_oda.orders_view("get_order", order, arguments)
    tracking = hosted_oda.orders_view("order_tracking", verified_provider_result(value["tracking"]), arguments)["status"]
    selected = address_selection(value["addresses"])["selected"]
    slot = order.get("deliverySlotDisplay")
    if slot is not None and (not isinstance(slot, str) or not slot.isprintable() or len(slot) > 300):
        raise ValueError("the official Oda delivery window is unavailable")
    if (browser["url"] != OdaBrowser._order_url(order_id) or browser["order_number"] != order_id
            or browser["address_edit_path"] != f"/no/account/delivery/edit/{selected}/"
            or type(order.get("deliveryAddressId", selected)) is not int or order.get("deliveryAddressId", selected) != selected
            or browser["delivery_date"] != order["deliveryDate"]
            or not isinstance(browser["delivery_display"], str) or not browser["delivery_display"].strip()
            or len(browser["delivery_display"]) > 300 or not browser["delivery_display"].isprintable()
            or any(not isinstance(browser[f], str) or not 1 <= len(browser[f]) <= 150 or not browser[f].isprintable()
                   for f in ("browser_id", "tab_id"))
            or type(browser["total_ore"]) is not int or browser["total_ore"] != money_cents(order["grossAmount"])):
        raise ValueError("verify the exact Oda order, account, delivery and total on the receipt")
    if not readback and tracking != "paid_and_modifiable":
        raise ValueError("the original Oda order is no longer paid and modifiable")
    products = order["products"]
    if (len(products) > 32 or not isinstance(browser["rows"], list) or len(browser["rows"]) != len(products)
            or not products and not (readback and tracking in {"delivered", "cancelled"})):
        raise ValueError("observe every original Oda order line")
    goods = {}
    for item in products:
        line = hosted_oda.cart_line(item)
        identity, name = line["product"]["id"], line["product"]["name"]
        if identity in goods or not provider_id(line["quantity"]):
            raise ValueError("Oda order lines require unique product IDs and positive whole quantities")
        effective = effective_quantity(item)
        if effective is not None and effective != line["quantity"] and not allow_effective_difference:
            raise ValueError("the original Oda ordered and effective quantities differ")
        goods[identity] = {"name": name, "quantity": line["quantity"], "amount_ore": money_cents(line["totalGrossAmount"])}
    observed = {}
    for row in browser["rows"]:
        require_fields(row, ("product_id", "name", "quantity"))
        if (not provider_id(row["product_id"]) or not provider_id(row["quantity"])
                or row["product_id"] in observed):
            raise ValueError("the visible Oda order lines are ambiguous")
        observed[row["product_id"]] = (row["name"], row["quantity"])
    if observed != {pid: (line["name"], line["quantity"]) for pid, line in goods.items()}:
        raise ValueError("the complete visible Oda receipt disagrees with the official order")
    binding = {"browser_id": browser["browser_id"], "tab_id": browser["tab_id"],
               "address": physical_address_fingerprint(browser["address_label"], key), "address_id": selected,
               "delivery_date": browser["delivery_date"], "delivery_display": browser["delivery_display"],
               "provider_slot": slot}
    return goods, binding, browser["total_ore"], tracking


def review_form(record, form, goods, binding, total):
    from hosted_oda_cart import require_fields

    target = record["reduction"]
    identity, remaining = target["product_id"], target["remaining_quantity"]
    line = goods.get(identity)
    if line is None or line["quantity"] <= remaining:
        raise ValueError("select a lower remaining quantity of an exact Oda product")
    if not remaining and len(goods) == 1:
        raise ValueError("use the separate Oda cancellation workflow to remove the whole order")
    credit = int((Decimal(line["amount_ore"]) * (line["quantity"] - remaining) / line["quantity"])
                 .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    spec = _spec("oda")
    require_fields(form, ("url", "browser_id", "tab_id", "initial_observed_at", "rows", "credit_ore", "dialog_text", "dialog_count",
                          "control", "warnings"))
    if (form["url"] != form_url(target["order_id"]) or any(form[f] != binding[f] for f in ("browser_id", "tab_id"))
            or not 0 < credit <= total or type(form["credit_ore"]) is not int or form["credit_ore"] != credit
            or not isinstance(form["dialog_text"], str) or len(form["dialog_text"]) > 1000
            or type(form["dialog_count"]) is not int or form["dialog_count"] != 1 or form["warnings"] != []):
        raise ValueError("the Oda removal form, credit or final confirmation dialog differs")
    control = form["control"]
    require_fields(control, ("label", "count", "enabled", "unobscured"))
    if (control["label"] != spec["button"] or type(control["count"]) is not int or control["count"] != 1
            or control["enabled"] is not True or control["unobscured"] is not True):
        raise ValueError("verify the unique enabled Oda removal confirmation in the dialog")
    dialog_text = " ".join(form["dialog_text"].split())
    question, credit_notice = spec["dialog_fragments"]
    message = f"{question} {credit_notice}"
    allowed_dialogs = {message + suffix for suffix in
                       ("", " Fjern varer", " Avbryt Fjern varer", " Fjern varer Avbryt")}
    allowed_dialogs.add(f"{question} Endringene vil vises i ordresammendraget. {credit_notice} Fjern varer Avbryt")
    if dialog_text not in allowed_dialogs:
        raise ValueError("the full Oda removal confirmation contains additional or changed terms")
    wanted = {item["name"]: (remaining if product == identity else item["quantity"]) for product, item in goods.items()}
    rows = form["rows"]
    if len(wanted) != len(goods) or not isinstance(rows, list) or len(rows) != len(wanted):
        raise ValueError("verify every uniquely named quantity control on the Oda removal form")
    selected, initial = {}, {}
    for row in rows:
        require_fields(row, ("name", "initial_quantity", "selected_quantity"))
        if (not isinstance(row["name"], str) or row["name"] in selected
                or type(row["selected_quantity"]) is not int or type(row["initial_quantity"]) is not int):
            raise ValueError("the Oda removal form has ambiguous quantities")
        selected[row["name"]] = row["selected_quantity"]
        initial[row["name"]] = row["initial_quantity"]
    if initial != {item["name"]: item["quantity"] for item in goods.values()}:
        raise ValueError("the effective Oda quantities on the freshly opened removal form differ from the original order")
    if selected != wanted:
        raise ValueError("the Oda removal form must change only the reviewed product")
    revised = dict(goods)
    if remaining:
        revised[identity] = {**line, "quantity": remaining, "amount_ore": line["amount_ore"] - credit}
    else:
        del revised[identity]
    return ({"order_id": target["order_id"], "product_id": identity, "name": line["name"],
             "previous_quantity": line["quantity"], "remaining_quantity": remaining, "currency": "NOK",
             "expected_credit_ore": credit, "original_total_ore": total, "expected_total_ore": total - credit,
             "delivery_date": binding["delivery_date"], "delivery_display": binding["delivery_display"],
             "dialog_text": dialog_text},
            hosted_oda.arguments_digest(revised), wanted)


def effective_quantity(item):
    fields = [item[key] for key in ("uncredited_quantity", "uncreditedQuantity") if key in item]
    if any(not remaining_quantity(count) or count > item["quantity"] for count in fields) or len(set(fields)) > 1:
        raise ValueError("the effective Oda order quantity is ambiguous")
    return fields[0] if fields else None


def unstaged_counts(form, order_id, binding, first, observed, count):
    from hosted_oda_cart import require_fields

    require_fields(form, ("url", "browser_id", "tab_id", "observed_at", "unstaged", "credit_ore", "rows"))
    if (form["url"] != form_url(order_id) or any(form[field] != binding[field] for field in ("browser_id", "tab_id"))
            or not first <= hosted_oda.response_time(form["observed_at"]) <= observed or form["unstaged"] is not True
            or type(form["credit_ore"]) is not int or form["credit_ore"] != 0
            or not isinstance(form["rows"], list) or len(form["rows"]) != count):
        raise ValueError("read the original Oda order's fresh, unstaged effective-quantity form")
    active = {}
    for row in form["rows"]:
        require_fields(row, ("name", "quantity"))
        if not isinstance(row["name"], str) or row["name"] in active or not remaining_quantity(row["quantity"]):
            raise ValueError("the remaining quantities in the Oda removal form are ambiguous")
        active[row["name"]] = row["quantity"]
    return active


def effective_readback(target, value, binding, goods, first, observed):
    form = value.get("effective_form")
    wanted = target["expected_effective_quantities"]
    reported = {item["product"]["name"]: effective_quantity(item) for item in value["order"]["products"]}
    reported_match = all(count is None or count == wanted.get(name) for name, count in reported.items())
    current_hash = hosted_oda.arguments_digest(goods)
    if form is None:
        return (False, reported_match, current_hash == target["expected_goods_sha256"])
    active = unstaged_counts(form, target["order_id"], binding, first, observed, len(wanted))
    effective_match = active == wanted and reported_match
    return (effective_match, reported_match,
            current_hash == target["expected_goods_sha256"]
            or effective_match and current_hash == target["original_goods_sha256"])


def effective_goods_unchanged(order_id, value, binding, goods, first, observed, *, require_positive):
    products = value["order"]["products"]
    quantities = [effective_quantity(item) for item in products]
    if any(count is not None and count != item["quantity"] for item, count in zip(products, quantities)):
        return False
    if "effective_form" not in value:
        return not require_positive or None not in quantities
    counts = unstaged_counts(value["effective_form"], order_id, binding, first, observed, len(goods))
    return len(counts) == len(goods) and counts == {line["name"]: line["quantity"] for line in goods.values()}


ARCHIVE_STATES = {"draft": "no_active_draft", "amendment": "no_active_or_pending_amendment",
                  "payment": "no_pending_payment", "bank": "no_pending_bank_action"}


def archive_read(record, value, kind, make_frame):
    from hosted_oda_cart import now, require_fields

    target = record[kind]
    stamp = now()
    preview = value["action"] == f"review_order_{kind}_archive"
    if (record["status"] not in {f"{kind}_dispatched", f"{kind}_readback"} or "dispatch_expires_at" not in target
            or any(stamp < hosted_oda.response_time(target[field]) for field in ("stage_expires_at", "dispatch_expires_at") if field in target)):
        raise ValueError("wait for all original Oda permits to expire after the final submission permit was issued")
    if kind == "move" and target.get("original_effective_verified") is not True:
        raise ValueError("the final Oda move preflight lacked direct evidence of every original effective quantity; keep reconciling")
    if preview:
        require_fields(value, ("action", "review_digest"))
        if value["review_digest"] != target["review_digest"]:
            raise ValueError("review the exact original Oda attempt before archiving it as unknown")
        target.pop("archive_review", None)
    else:
        require_fields(value, ("action", "archive_digest", "owner_accepted_unknown", "original_executor_stopped",
                               "owner_confirmed_no_pending_payment"))
        reviewed = target.get("archive_review")
        if (not reviewed or value["archive_digest"] != reviewed["archive_digest"]
                or stamp >= hosted_oda.response_time(reviewed["expires_at"])
                or any(value[field] is not True for field in
                       ("owner_accepted_unknown", "original_executor_stopped", "owner_confirmed_no_pending_payment"))):
            raise ValueError("accept the current Oda archive review as unknown and retire the original executor")
    record["status"] = f"{kind}_readback"
    record["frame"] = make_frame(record)
    record["frame"]["archive_phase"] = "preview" if preview else "confirm"
    record["frame"]["native_browser"].update(verify_explicit_order_status=ARCHIVE_STATES.copy(),
                                             form_url=form_url(target["order_id"]))
    return False


def observe_archive(record, value, kind, phase, goods, binding, tracking, total, first, observed, *, move_effective_verified=None):
    from hosted_oda_cart import now, require_fields

    target = record[kind]
    baseline = target["baseline"] if kind == "move" else {"total_ore": target["review"]["original_total_ore"],
                                                          "goods_sha256": target["original_goods_sha256"]}
    expected_window = target.get("original_window")
    if not expected_window:
        # Older move journals stored their signed receipt and final permit time.
        stamp = hosted_oda.response_time(target["dispatch_expires_at"])
        expected_window = [instant.isoformat() for instant in original_window(target["binding"], stamp, require_future=False)]
    if (tracking not in {"paid_and_modifiable", "paid_and_not_modifiable"} or total != baseline["total_ore"]
            or hosted_oda.arguments_digest(goods) != baseline["goods_sha256"]
            or [instant.isoformat() for instant in original_window(binding, observed, require_future=False)] != expected_window):
        raise ValueError("the original Oda order, goods, total and delivery must all match the archive review")
    if kind == "move" and "effective_quantities" in baseline:
        quantities_verified = move_effective_verified is True
    else:
        quantities_verified = effective_goods_unchanged(target["order_id"], value, binding, goods, first, observed, require_positive=True)
    if not quantities_verified:
        raise ValueError("the original Oda effective quantity of every product must be directly verified")
    evidence = value.get("merchant_status")
    require_fields(evidence, ("url", "browser_id", "tab_id", "order_number", "observed_at", *ARCHIVE_STATES))
    if (evidence["url"] != OdaBrowser._order_url(target["order_id"]) or evidence["order_number"] != target["order_id"]
            or any(evidence[field] != binding[field] for field in ("browser_id", "tab_id"))
            or not first <= hosted_oda.response_time(evidence["observed_at"]) <= observed):
        raise ValueError("read affirmative merchant statuses for the original order's draft, amendment, payment and bank approval")
    # Native UI evidence is host-attested. Require a separate identifiable
    # field and its actual displayed text, without inventing retailer labels.
    statuses, references = {}, set()
    for field, state in ARCHIVE_STATES.items():
        row = evidence[field]
        require_fields(row, ("source", "field_ref", "displayed_text", "explicit_state"))
        if (row["source"] != "visible_signed_in_order_status" or row["explicit_state"] != state
                or any(not isinstance(row[k], str) or not row[k].strip() or not row[k].isprintable()
                       or len(row[k]) > 300 for k in ("field_ref", "displayed_text"))
                or " ".join(row["field_ref"].split()).casefold() in references):
            raise ValueError("archive requires affirmative merchant status evidence with its distinct visible field reference")
        references.add(" ".join(row["field_ref"].split()).casefold())
        statuses[field] = hosted_oda.arguments_digest(row)
    facts = hosted_oda.arguments_digest({"operation_id": record["operation_id"], "account": record["account"],
                                        "review": target["review_digest"], "binding": binding, "baseline": baseline,
                                        "tracking": tracking, "merchant_status": statuses})
    if phase == "preview":
        digest = hosted_oda.arguments_digest({"facts": facts, "frame_id": record["frame"]["frame_id"]})
        target["archive_review"] = {"archive_digest": digest, "order_id": target["order_id"], "original_dispatch_outcome": "unknown",
                                    "facts_sha256": facts, "merchant_status_sha256": statuses, "total_ore": total, "tracking": tracking,
                                    "observed_at": observed.isoformat(), "expires_at": (observed + timedelta(minutes=5)).isoformat()}
    else:
        preview = target["archive_review"]
        if (facts != preview["facts_sha256"] or first <= hosted_oda.response_time(preview["observed_at"])
                or now() >= hosted_oda.response_time(preview["expires_at"])):
            raise ValueError("the original Oda archive preview changed or expired; review fresh evidence")
        record["status"] = f"{kind}_archived_unknown"
        target["result"] = {"observed_at": observed.isoformat(), "original_dispatch_outcome": "unknown",
                            "current_order_matches_original": True, "owner_accepted_unknown": True,
                            "original_executor_stopped": True, "owner_confirmed_no_pending_payment": True,
                            "archive_digest": preview["archive_digest"],
                            "refund" if kind == "reduction" else "payment_adjustment": "unknown"}
    record.pop("frame", None)


def observe(record, value, key):
    from hosted_oda_cart import bound_times, now, require_fields

    status = record["status"]
    if status not in {"reduction_read", "reduction_preflight", "reduction_readback"} or "frame" not in record:
        raise ValueError("use the current Oda reduction read frame")
    fields = ("action", "frame_id", "plugin_id", "addresses", "address_observed_at", "observed_at",
              "tracking", "order", "receipt")
    archive_phase = record["frame"].get("archive_phase")
    if archive_phase and "merchant_status" in value:
        fields += ("merchant_status",)
    if status == "reduction_readback" and "effective_form" in value:
        fields += ("effective_form",)
    require_fields(value, fields if status == "reduction_readback" else (*fields, "form"))
    first, observed = bound_times(record, record["frame"], value, key, "observed_at")
    goods, binding, total, tracking = receipt(record, value, key)
    target = record["reduction"]
    if status == "reduction_readback":
        before = target["binding"]
        retired = value["receipt"]["original_tab_retired"]
        if (any(binding[field] != before[field] for field in ("browser_id", "address", "address_id")) or type(retired) is not bool
                or retired != (binding["tab_id"] != before["tab_id"])
                or target.get("original_tab_retired") and not retired):
            raise ValueError("recheck the original Oda order address and browser and identify a retired original tab")
        if retired:
            target["original_tab_retired"] = True
        line = goods.get(target["product_id"])
        try:
            start, end = original_window(binding, observed, require_future=False)
            same_window = [start.isoformat(), end.isoformat()] == target["original_window"]
        except (ValueError, HouseholdError):
            same_window = False
        effective, reported_match, goods_match = effective_readback(target, value, binding, goods, first, observed)
        verified = {"target_quantity": effective or bool("effective_form" not in value and line and reported_match
                                                          and line["quantity"] == target["remaining_quantity"]),
                    "all_order_lines_and_amounts": goods_match,
                    "order_total": total == target["review"]["expected_total_ore"], "delivery": same_window}
        matched = all(verified.values())
        target["last_readback"] = {"observed_at": observed.isoformat(), "tracking": tracking,
                                   "verified": verified, "observed_target_quantity": (target["remaining_quantity"] if effective
                                                                                       else line["quantity"] if line else None),
                                   "quantity_scope": "effective_form" if effective else "ordered_receipt"}
        if matched and tracking in {"paid_and_modifiable", "paid_and_not_modifiable", "picking", "shipped", "delivered"}:
            record["status"] = "reduction_verified"
        elif tracking in {"cancelled", "delivered"}:
            record["status"] = "reduction_inactive"
        elif archive_phase:
            observe_archive(record, value, "reduction", archive_phase, goods, binding, tracking, total, first, observed)
            return False
        else:
            record.pop("frame")
            return False
        target["result"] = {"observed_at": observed.isoformat(), "tracking": tracking, "refund": "unknown",
                            "quantity_change_verified": record["status"] == "reduction_verified"}
        record.pop("frame")
        return False
    start, end = original_window(binding, observed)
    deadline, provider_reported = modification_deadline(value, default=start)
    if deadline > start:
        raise ValueError("the Oda order modification deadline exceeds the start of its original delivery window")
    review, after, wanted = review_form(record, value["form"], goods, binding, total)
    initial_observed = hosted_oda.response_time(value["form"]["initial_observed_at"])
    if not first <= initial_observed <= observed:
        raise ValueError("read every effective Oda quantity in this frame before staging the reduction")
    review["modifiable_until"] = deadline.isoformat() if provider_reported else None
    digest = hosted_oda.arguments_digest({"operation_id": record["operation_id"], "account": record["account"],
                                         "binding": binding, "goods": goods, "review": review})
    checked = now()
    if status == "reduction_read":
        target.update(review=review, review_digest=digest, binding=binding, expected_goods_sha256=after,
                      original_goods_sha256=hosted_oda.arguments_digest(goods), expected_effective_quantities=wanted,
                      original_window=[start.isoformat(), end.isoformat()],
                      review_expires_at=min(observed + timedelta(minutes=5), deadline).isoformat())
        record["status"] = "reduction_review"
        record.pop("frame")
        return False
    expires = min(deadline, first + timedelta(minutes=2), observed + timedelta(seconds=45),
                  hosted_oda.response_time(target["review_expires_at"]))
    if target["review_digest"] != digest or expires <= checked:
        raise ValueError("the approved Oda reduction changed or expired")
    record["status"] = "reduction_dispatched"
    target["dispatch_expires_at"] = expires.isoformat()
    record["frame"] = {"frame_id": uuid.uuid4().hex, "issued_at": checked.isoformat(), "expires_at": expires.isoformat(),
                       "plugin_id": record["plugin_id"], "native_browser": {
                           "action": "submit_order_reduction", "url": form_url(target["order_id"]),
                           "browser_id": binding["browser_id"], "tab_id": binding["tab_id"],
                           "attempt_id": record["operation_id"], "review_digest": digest,
                           "control": _spec("oda")["button"], "review": review,
                           "expected_form_rows": value["form"]["rows"],
                           "required_dialog_text": review["dialog_text"]}}
    return True


def advance(record, value, key):
    from hosted_oda_cart import now, require_fields

    action, status, target = value["action"], record["status"], record["reduction"]
    if action == "observe_order_reduction":
        return observe(record, value, key)
    if action in {"review_order_reduction_archive", "archive_order_reduction_unknown"}:
        return archive_read(record, value, "reduction", frame)
    if action == "approve_order_reduction" and status == "reduction_review":
        require_fields(value, ("action", "review_digest", "approved_credit_ore"))
        if (value["review_digest"] != target["review_digest"] or type(value["approved_credit_ore"]) is not int
                or value["approved_credit_ore"] != target["review"]["expected_credit_ore"]
                or now() >= hosted_oda.response_time(target["review_expires_at"])):
            raise ValueError("the owner's approval must match this unexpired Oda reduction and exact credit")
        record["status"] = "reduction_preflight"
    else:
        require_fields(value, ("action",))
        if action == "abort" and status in BEFORE_WRITE:
            record["status"] = "reduction_aborted"
            record.pop("frame", None)
            return False
        if action == "recheck_order_reduction" and status in PENDING:
            if now() < hosted_oda.response_time(target["dispatch_expires_at"]):
                raise ValueError("wait until the original Oda reduction permit expires before fresh reads")
            record["status"] = "reduction_readback"
        elif action != "retry_read" or status not in {"reduction_read", "reduction_preflight", "reduction_readback"}:
            raise ValueError("reconcile the original Oda reduction without another submission")
    record["frame"] = frame(record)
    return False

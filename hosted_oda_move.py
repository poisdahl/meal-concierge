"""One guarded delivery-window change on an existing Oda order."""

from datetime import timedelta
import hmac
import re
import uuid
from urllib.parse import parse_qsl, urlsplit

import hosted_oda
from hosted_oda_checkout import ACTIVE_ORDERS, INACTIVE_ORDERS, addition_url, order_slot_matches
from hosted_oda_delivery import physical_address_fingerprint
from hosted_oda_reduction import (archive_read, effective_goods_unchanged, form_url, modification_deadline,
                                  observe_archive, original_window, reported_quantities, signed_order, terminal_label_allowed,
                                  unstaged_counts, verify_readback_binding)
from oda_browser import CHECKOUT_URL, ODA_DELIVERY_CHANGE_LABELS, OdaBrowser, _retail_store_url
from oda_checkout_observation import native_amount_minor
from retail_mcp import retail_delivery_slot_date


START = "begin_order_move"
HOME_URL = _retail_store_url("oda")
MENU_LABEL = "Vis mulige handlinger"
CALENDAR_HEADING = "Bytt leveringstid"
BEFORE_WRITE = {"move_read", "move_slot_review", "move_slot_preflight"}
PENDING = {"move_staged", "move_checkout_review", "move_preflight", "move_dispatched", "move_readback", "move_discard_read"}
FINISHED = {"move_verified", "move_inactive", "move_aborted", "move_archived_unknown"}
ACTIONS = {START, "observe_order_move", "approve_order_move_slot", "approve_order_move", "recheck_order_move", "abandon_order_move",
           "review_order_move_archive", "archive_order_move_unknown"}


def begin(value, account):
    from hosted_oda_cart import address_selection, provider_id, require_fields

    require_fields(value, ("action", "authorized_addresses", "order_id", "slot_ref", "maximum_extra_ore"))
    order_id, ref, maximum = (value[field] for field in ("order_id", "slot_ref", "maximum_extra_ore"))
    if not isinstance(order_id, str):
        raise ValueError("select the exact Oda order number")
    OdaBrowser._order_url(order_id)
    day = retail_delivery_slot_date(ref)
    if not provider_id(int(ref.rsplit(":", 1)[1])) or type(maximum) is not int or not 0 <= maximum <= 100_000_000:
        raise ValueError("choose an exact Oda delivery slot and owner-authorized extra limit")
    target = {"order_id": order_id, "date": day, "slot_ref": ref, "maximum_extra_ore": maximum,
              "address_id": address_selection(value["authorized_addresses"])["selected"]}
    return {"account": account, "status": "move_read", "move": target}


def matches(record, value, account):
    target = begin(value, account)["move"]
    return (all(record.get("move", {}).get(field) == expected for field, expected in target.items())
            and hmac.compare_digest(record["account"], account))


def validate(record):
    target = record.get("move")
    if (not isinstance(target, dict) or record["status"] not in BEFORE_WRITE | PENDING | FINISHED
            or any(field in record for field in ("reduction", "delivery", "menu", "product_id"))
            or not isinstance(target.get("order_id"), str) or not isinstance(target.get("slot_ref"), str)):
        raise ValueError("the original Oda delivery move journal is invalid")
    OdaBrowser._order_url(target["order_id"])


def envelope(record, deadline, action):
    from hosted_oda_cart import now

    stamp = now()
    if deadline <= stamp:
        raise ValueError("the original Oda delivery move observation or approval expired")
    return {"frame_id": uuid.uuid4().hex, "plugin_id": record["plugin_id"], "issued_at": stamp.isoformat(),
            "expires_at": deadline.isoformat(), "native_browser": {"action": action}}


def slot_arguments(target):
    return {"delivery_address_id": target["address_id"], "delivery_date": target["date"]}


def read_action(status, target):
    if status == "move_slot_preflight" and "calendar_url" in target:
        return "read_order_move_calendar"
    if status in {"move_read", "move_slot_preflight"}:
        return "read_order_move_offer"
    if status in {"move_staged", "move_preflight"}:
        return "read_order_move_checkout"
    return "read_order_move_receipt"


def frame(record):
    from hosted_oda_cart import now

    status, target = record["status"], record["move"]
    order_id = target["order_id"]
    opening = status in {"move_read", "move_slot_preflight"}
    checkout = status in {"move_staged", "move_preflight"}
    action = read_action(status, target)
    calendar = action == "read_order_move_calendar"
    expires = now() + timedelta(minutes=2)
    if calendar:
        expires = min(expires, hosted_oda.response_time(target["offer_expires_at"]))
    result = envelope(record, expires, action)
    result["native_browser"].update(receipt_url=OdaBrowser._order_url(order_id), slot_ref=target["slot_ref"])
    if status == "move_read" or "effective_quantities" in target.get("baseline", {}):
        result["native_browser"]["form_url"] = form_url(order_id)
    if opening or checkout:
        result["native_browser"].update(home_url=HOME_URL, card_menu_label=MENU_LABEL, entry_label=ODA_DELIVERY_CHANGE_LABELS[0],
                                        entry_labels=list(ODA_DELIVERY_CHANGE_LABELS),
                                        separate_read_tab=checkout or calendar)
    if checkout or calendar:
        result["native_browser"].update(checkout_url=addition_url(order_id), slot=target["offer"]["window"],
                                        browser_id=target["binding"]["browser_id"], tab_id=target["binding"]["tab_id"])
    if calendar:
        result["native_browser"].update(url=target["calendar_url"], dialog_heading=CALENDAR_HEADING, select_slot=False)
    result["tools"] = [{"tool": "get_delivery_addresses", "arguments": {}},
                       *({"tool": tool, "arguments": {"order_number": order_id}}
                         for tool in ("get_order", "order_tracking"))]
    if opening:
        result["tools"].append({"tool": "get_delivery_slots", "arguments": slot_arguments(target)})
    if status == "move_discard_read":
        result["native_browser"].update(checkout_url=addition_url(order_id), verify_no_active_draft=True)
    return result


def view(record):
    target = record["move"]
    return {field: target[field] for field in ("order_id", "slot_ref", "offer", "offer_digest", "review",
                                               "review_digest", "result", "dispatch_expires_at", "archive_review") if field in target}


def offer_window(target, value, binding, observed):
    if value["slot_arguments"] != slot_arguments(target):
        raise ValueError("read the requested Oda date for the original delivery address")
    raw = value["slots"]
    windows = hosted_oda.delivery_view(raw, value["slot_arguments"])["slots"]
    slot = next((entry for entry in windows if entry["slot_ref"] == target["slot_ref"]), None)
    if slot is None or slot["price_kind"] != "exact":
        raise ValueError("the exact target Oda date, window or fee is unavailable")
    row = next(item for item in raw["slots"] if item["id"] == slot["provider_slot_id"])
    cutoff = hosted_oda.response_time(row.get("cutoffTime"))
    if (row["isFull"] or row["isUnavailable"] or not observed < cutoff <= hosted_oda.response_time(slot["start_at"])
            or (binding["delivery_date"] == target["date"]
                and order_slot_matches(slot, binding["provider_slot"], observed))):
        raise ValueError("choose a different, currently available Oda delivery window")
    return {**slot, "cutoff_at": cutoff.isoformat()}, windows


def home_entry(target, value, binding, first, observed, *, separate_read_tab):
    """Check the signed-in home card and the merchant's actual same-order menu link."""
    from hosted_oda_cart import require_fields

    card = value["home_card"]
    require_fields(card, ("url", "browser_id", "tab_id", "address_edit_path", "observed_at", "receipt_link",
                          "menu_button", "visible_menu_count", "entry"))
    seen = hosted_oda.response_time(card["observed_at"])
    receipt_seen = hosted_oda.response_time(value["receipt_observed_at"])
    if (not first <= receipt_seen <= seen <= observed or card["url"] != HOME_URL
            or any(card[field] != binding[field] for field in ("browser_id", "tab_id"))
            or card["address_edit_path"] != f"/no/account/delivery/edit/{target['address_id']}/"
            or separate_read_tab and (card["browser_id"] != target["binding"]["browser_id"]
                                      or card["tab_id"] == target["binding"]["tab_id"])):
        raise ValueError("read the exact Oda receipt and home card in the same signed-in browser and preserve the original work tab")
    link, button, entry = (card[field] for field in ("receipt_link", "menu_button", "entry"))
    require_fields(link, ("href", "visible_count", "in_article"))
    require_fields(button, ("label", "visible_count", "in_same_article", "enabled", "has_popup", "expanded_before", "expanded_after"))
    require_fields(entry, ("label", "visible_count", "in_visible_menu", "role", "enabled", "href"))
    if (any(type(n) is not int or n != 1 for n in (link["visible_count"], button["visible_count"],
                                                   card["visible_menu_count"], entry["visible_count"]))
            or link["href"] != OdaBrowser._order_url(target["order_id"]) or link["in_article"] is not True
            or button["label"] != MENU_LABEL or button["in_same_article"] is not True or button["enabled"] is not True
            or button["has_popup"] != "menu" or button["expanded_before"] is not False or button["expanded_after"] is not True
            or entry["in_visible_menu"] is not True
            or entry["label"] not in ODA_DELIVERY_CHANGE_LABELS or entry["role"] != "menuitem" or entry["enabled"] is not True):
        raise ValueError("verify the unique enabled delivery menu entry on the original Oda home order card")
    href = entry["href"]
    if (not isinstance(href, str) or not 1 <= len(href) <= 2048 or not href.startswith(CHECKOUT_URL + "?")
            or not href.isascii() or not href.isprintable() or any(char in href for char in (" ", "#", "\\"))
            or re.search(r"%(?![0-9A-Fa-f]{2})", href)):
        raise ValueError("read the Oda order-scoped checkout link directly from the delivery menu")
    query = dict(parse_qsl(urlsplit(href).query, strict_parsing=True, keep_blank_values=True, max_num_fields=4, errors="strict"))
    if (query.keys() != {"modal", "modal-id", "modal-screen", "orderNumber"} or query["orderNumber"] != target["order_id"]
            or any(not val.strip() or not val.isprintable() for val in query.values())):
        raise ValueError("the observed Oda delivery menu link does not identify the exact original order")
    label = entry["label"]
    # Keep existing approvals readable when the original menu label is still present.
    entry_proof = query if label == ODA_DELIVERY_CHANGE_LABELS[0] else {"query": query, "label": label}
    return href, hosted_oda.arguments_digest(entry_proof), seen, label


def active_quantities(value, ledger, binding, first, last, expected):
    """Bind each active count to a signed historical product without changing the original lines or amounts."""
    goods = ledger.goods
    ordered = {str(pid): line["quantity"] for pid, line in goods.items()}
    reported = {str(pid): count for pid, count in reported_quantities(value["order"]["products"], ledger).items()}
    # The official order may omit uncredited counts or keep historical lines
    # after a credit. Only the untouched form can corroborate those cases.
    if "effective_form" not in value:
        if ledger.credits or not any(ordered.values()) or reported != ordered or expected is not None and expected != ordered:
            return None
        return reported
    counts = unstaged_counts(value["effective_form"], value["receipt"]["order_number"], binding, first, last, len(goods))
    names = {line["name"] for line in goods.values()}
    if len(names) != len(goods) or counts.keys() != names:
        return None
    active = {str(pid): counts[line["name"]] for pid, line in goods.items()}
    credited = {str(pid) for pid, _, _, _ in ledger.credits}
    if (not any(active.values()) or any(count > ordered[pid] or reported[pid] not in (None, count)
                                        or pid in credited and count != ordered[pid]
                                        for pid, count in active.items())):
        return None
    return active


def checkout_review(target, checkout, count, total, key, home_seen, observed):
    from hosted_oda_cart import require_fields

    binding = target["binding"]
    require_fields(checkout, ("url", "browser_id", "tab_id", "observed_at", "address_label", "delivery_date", "delivery_display",
                              "only_delivery", "added_lines", "removed_lines", "blocking_prompt", "amounts", "payment", "control"))
    if (checkout["url"] != addition_url(target["order_id"]) or checkout["only_delivery"] is not True
            or not home_seen <= hosted_oda.response_time(checkout["observed_at"]) <= observed
            or any(type(checkout[field]) is not int or checkout[field] != 0 for field in ("added_lines", "removed_lines"))
            or checkout["blocking_prompt"] is not False
            or any(checkout[field] != binding[field] for field in ("browser_id", "tab_id"))
            or physical_address_fingerprint(checkout["address_label"], key) != binding["address"]
            or checkout["delivery_date"] != target["date"]
            or not order_slot_matches(target["offer"]["window"], checkout["delivery_display"], observed)):
        raise ValueError("verify only the approved Oda delivery window on the original order checkout")
    amounts = checkout["amounts"]
    require_fields(amounts, ("original_minor", "original_count", "combined_minor", "combined_count", "payable_minor"))
    payable, combined = amounts["payable_minor"], amounts["combined_minor"]
    if (any(type(amount) is not int for amount in amounts.values())
            or total != amounts["original_minor"] or min(total, combined) < 0
            or amounts["original_count"] != count or amounts["combined_count"] != count
            or combined != total + payable or payable > target["maximum_extra_ore"]):
        raise ValueError("the Oda delivery move changed goods, payable amounts, or the owner's limit")
    payment, control = (checkout[field] for field in ("payment", "control"))
    require_fields(payment, ("method", "selected", "masked_card"))
    require_fields(control, ("label", "enabled", "count", "unobscured"))
    label = re.fullmatch(r"(?:Bekreft og betal|Confirm and pay) (.+)", control["label"]) if isinstance(control["label"], str) else None
    quoted = label[1] if label else ""
    control_amount = ((-1 if quoted.startswith(("-", "−")) else 1)
                      * native_amount_minor("Total inkl. MVA", quoted.lstrip("-−"))) if label else None
    if (payment["method"] != "saved_card" or payment["selected"] is not True
            or not isinstance(payment["masked_card"], str) or re.fullmatch(r"•••• [0-9]{4}", payment["masked_card"]) is None
            or type(control["count"]) is not int or control["count"] != 1 or control["enabled"] is not True or control["unobscured"] is not True
            or control_amount != payable):
        raise ValueError("verify the unique enabled Oda control and exact saved-card adjustment")
    return {"window": target["offer"]["window"], "delivery_display": checkout["delivery_display"],
            "currency": "NOK", "amounts": amounts, "masked_card": payment["masked_card"], "control": control["label"]}


def calendar_cell(target, calendar, windows, frame, first, home_seen, observed):
    from hosted_oda_cart import require_fields

    counts = ("dialog_count", "table_count", "date_column_count", "time_row_count", "cell_button_count")
    require_fields(calendar, ("url", "browser_id", "tab_id", "address_edit_path", "ready_at", "observed_at", "selection_dispatched", "dialog_heading",
                              "delivery_date", "delivery_display", "price_text", "price_ore", "enabled", "unobscured", *counts))
    seen = hosted_oda.response_time(calendar["observed_at"])
    hours = calendar["delivery_display"]
    ready = hosted_oda.response_time(calendar["ready_at"])
    raw_price = calendar["price_text"]
    text = " ".join(raw_price.split()) if isinstance(raw_price, str) and len(raw_price) <= 80 else ""
    price = re.fullmatch(r"kr ?([0-9]{1,7}|[0-9]{1,3}(?:[. ][0-9]{3}){1,2})(?:,([0-9]{2}))?(?: Laveste pris)?", text)
    price_ore = int(price[1].replace(".", "").replace(" ", "")) * 100 + int(price[2] or 0) if price else None
    if (not hosted_oda.response_time(frame["issued_at"]) <= ready <= first or not home_seen <= seen <= observed
            or calendar["selection_dispatched"] is not False or calendar["url"] != target["calendar_url"]
            or any(calendar[field] != target["binding"][field] for field in ("browser_id", "tab_id"))
            or calendar["address_edit_path"] != f"/no/account/delivery/edit/{target['address_id']}/"
            or calendar["dialog_heading"] != CALENDAR_HEADING or calendar["delivery_date"] != target["date"]
            or any(type(calendar[field]) is not int or calendar[field] != 1 for field in counts)
            or calendar["enabled"] is not True or calendar["unobscured"] is not True
            or not isinstance(hours, str) or len(hours) > 40
            or not re.fullmatch(r"\d{1,2}(?::\d{2})?\s*[-–—]\s*\d{1,2}(?::\d{2})?", hours)
            or type(calendar["price_ore"]) is not int or price_ore != calendar["price_ore"] or price_ore != target["offer"]["calendar_fee_ore"]):
        raise ValueError("verify the unique visible target cell and exact fee in the original Oda order calendar")
    # delivery_view scopes these available provider slots to the exact Oslo
    # date. The cell displays a local clock range and fee without a provider ID.
    matches = [slot["slot_ref"] for slot in windows if order_slot_matches(slot, hours, seen)
               and (slot["price_kind"] != "exact" or slot["price_ore"] == price_ore)]
    if matches != [target["slot_ref"]]:
        raise ValueError("the visible target cell must identify exactly one available Oda slot for this date, time and fee")
    return {"delivery_date": calendar["delivery_date"], "delivery_display": hours, "price_ore": price_ore, "price_text": text}


def stage_slot(record, digest, offer, first, proof_seen, entry_url, entry_label, cell):
    from hosted_oda_cart import now

    target = record["move"]
    if cell is not None:
        entry_url = target["calendar_url"]
    # The receipt precedes the form, home card, and final target-cell read.
    # Opening the read-only calendar conveys no selection authority.
    expires = min(hosted_oda.response_time(target["offer_expires_at"]), proof_seen + timedelta(seconds=45),
                  first + timedelta(minutes=2), now() + timedelta(seconds=45))
    permit = envelope(record, expires, "stage_order_move_slot")
    binding = target["binding"]
    permit["native_browser"].update(url=entry_url, home_url=HOME_URL, checkout_url=addition_url(target["order_id"]),
                                   card_menu_label=MENU_LABEL, entry_label=entry_label, dialog_heading=CALENDAR_HEADING,
                                   browser_id=binding["browser_id"], tab_id=binding["tab_id"], attempt_id=record["operation_id"], offer=offer,
                                   offer_digest=digest, receipt_url=OdaBrowser._order_url(target["order_id"]))
    if cell is not None:
        permit["native_browser"].update(calendar_cell=cell, require_open_calendar=True)
    target["stage_expires_at"] = permit["expires_at"]
    record.update(status="move_staged", frame=permit)
    return True


def observe(record, value, key):
    from hosted_oda_cart import bound_times, now, require_fields

    status, target = record["status"], record["move"]
    if (status not in {"move_read", "move_slot_preflight", "move_staged", "move_preflight", "move_readback", "move_discard_read"}
            or (record.get("frame") or {}).get("native_browser", {}).get("action") != read_action(status, target)):
        raise ValueError("use the current Oda delivery move read frame")
    opening = status in {"move_read", "move_slot_preflight"}
    discarding = status == "move_discard_read"
    reading = status == "move_readback" or discarding
    calendar_preflight = status == "move_slot_preflight" and "calendar_url" in target
    expected = target.get("baseline", {}).get("effective_quantities")
    # Previously issued move approvals contain only a historical goods digest.
    # Keep their original preflight and reconciliation rules.
    track_effective = status == "move_read" or expected is not None
    fields = ("action", "frame_id", "plugin_id", "addresses", "address_observed_at", "observed_at", "tracking", "order", "receipt")
    if not reading:
        fields += ("home_card", "receipt_observed_at")
    if calendar_preflight:
        fields += ("calendar",)
    archive_phase = record["frame"].get("archive_phase")
    if archive_phase:
        if "merchant_status" in value:
            fields += ("merchant_status",)
    if (track_effective or archive_phase or status == "move_preflight") and "effective_form" in value:
        fields += ("effective_form",)
    require_fields(value, fields + (("slots", "slot_arguments") if opening else () if reading else ("checkout",)))
    first, observed = bound_times(record, record["frame"], value, key, "observed_at")
    extra = ("original_tab_retired",) if reading else ("modifiable_until",)
    if discarding:
        extra += ("no_active_draft",)
    ledger, binding, total, tracking = signed_order(value, key, target["order_id"], extra, readback=reading,
                                                   allow_effective_difference=reading or track_effective,
                                                   terminal_label=terminal_label_allowed(record, value, "move"))
    if reading:
        verify_readback_binding(target, binding, value["receipt"]["original_tab_retired"])
        if ledger is None:
            target["result"] = {"observed_at": observed.isoformat(), "tracking": tracking, "payment_adjustment": "unknown",
                                "delivery_change_verified": False, "evidence_scope": "terminal_status_only"}
            record["status"] = "move_inactive"
            record.pop("frame")
            return False
    goods = ledger.goods
    history = ledger.history_digest(ledger.credits)
    if reading:
        if track_effective:
            unchanged = active_quantities(value, ledger, binding, first, observed, expected) == expected
        else:
            unchanged = effective_goods_unchanged(target["order_id"], value, binding, ledger, first, observed, require_positive=False)
        readback(record, value["receipt"], goods, binding, total, tracking, observed, discarding=discarding,
                 quantities_unchanged=unchanged and history == target["baseline"].get("credit_history_sha256"))
        if archive_phase and record["status"] == "move_readback":
            observe_archive(record, value, "move", archive_phase, ledger, binding, tracking, total, first, observed,
                            move_effective_verified=unchanged if track_effective else None)
        record.pop("frame", None)
        return False
    separate_read_tab = calendar_preflight or not opening
    entry_url, entry_digest, home_seen, entry_label = home_entry(target, value, binding, first, observed, separate_read_tab=separate_read_tab)
    original_start, original_end = original_window(binding, observed)
    cutoff, _ = modification_deadline(value, default=original_start)
    if not now() < cutoff <= original_start:
        raise ValueError("the exact Oda order no longer has a verified eligible delivery change")
    # The auxiliary receipt tab can change. Preserve the original work tab for
    # the approval and compare every other signed receipt field across reads.
    work_tab = target["binding"]["tab_id"] if separate_read_tab else binding["tab_id"]
    baseline = {"binding": {**binding, "tab_id": work_tab}, "total_ore": total,
                "goods_sha256": hosted_oda.arguments_digest(goods), "cutoff_at": cutoff.isoformat()}
    if history:
        baseline["credit_history_sha256"] = history
    proof_seen = hosted_oda.response_time(value["receipt_observed_at"])
    if track_effective:
        active = active_quantities(value, ledger, binding, proof_seen, home_seen, expected)
        if active is None:
            raise ValueError("verify every current effective quantity with the exact Oda order's fresh unstaged form")
        baseline["effective_quantities"] = active
    if opening:
        slot, windows = offer_window(target, value, binding, observed)
        offer = {"old_date": binding["delivery_date"], "old_display": binding["delivery_display"], "window": slot,
                 "calendar_fee_ore": slot["price_ore"], "maximum_extra_ore": target["maximum_extra_ore"]}
        digest = hosted_oda.arguments_digest({"operation_id": record["operation_id"], "baseline": baseline,
                                              "offer": offer, "entry_sha256": entry_digest})
        if status == "move_slot_preflight":
            if digest != target["offer_digest"] or baseline != target["baseline"]:
                raise ValueError("the approved Oda slot offer or original order changed")
            cell = calendar_cell(target, value["calendar"], windows, record["frame"], first, home_seen, observed) if calendar_preflight else None
            return stage_slot(record, digest, offer, first, proof_seen, entry_url, entry_label, cell)
        target.update(binding=binding, baseline=baseline, offer=offer, offer_digest=digest,
                      calendar_url=entry_url,
                      original_window=[original_start.isoformat(), original_end.isoformat()],
                      offer_expires_at=min(cutoff, hosted_oda.response_time(slot["cutoff_at"]), now() + timedelta(minutes=5)).isoformat())
        record["status"] = "move_slot_review"
        record.pop("frame")
        return False
    if baseline != target["baseline"]:
        raise ValueError("the original signed-in Oda order changed during the delivery move")
    count = sum(expected.values()) if track_effective else sum(line["quantity"] for line in goods.values())
    review = checkout_review(target, value["checkout"], count, total, key, home_seen, observed)
    digest = hosted_oda.arguments_digest({"offer": target["offer_digest"], "review": review, "entry_sha256": entry_digest})
    limit = min(cutoff, hosted_oda.response_time(review["window"]["cutoff_at"]))
    if now() >= limit:
        raise ValueError("the exact Oda delivery move cutoff expired")
    if status == "move_staged":
        target.update(review=review, review_digest=digest, review_expires_at=min(limit, now() + timedelta(minutes=5)).isoformat())
        record["status"] = "move_checkout_review"
        record.pop("frame")
        return False
    if digest != target["review_digest"]:
        raise ValueError("the approved Oda delivery move quote changed")
    checkout_seen = hosted_oda.response_time(value["checkout"]["observed_at"])
    effective_verified = track_effective or effective_goods_unchanged(target["order_id"], value, binding, ledger, first,
                                                                      checkout_seen, require_positive=True)
    if "effective_form" in value and not effective_verified:
        raise ValueError("the effective Oda order goods differ from the final delivery move review")
    expires = min(first + timedelta(minutes=2), min(proof_seen, checkout_seen) + timedelta(seconds=45), limit,
                  hosted_oda.response_time(target["review_expires_at"]))
    permit = envelope(record, expires, "submit_order_move")
    permit["native_browser"].update(url=addition_url(target["order_id"]), browser_id=binding["browser_id"],
                                   tab_id=work_tab, attempt_id=record["operation_id"],
                                   review_digest=digest, review=review)
    record.update(status="move_dispatched", frame=permit)
    target["dispatch_expires_at"] = permit["expires_at"]
    target["original_effective_verified"] = effective_verified
    return True


def readback(record, receipt, goods, current, total, tracking, observed, *, discarding, quantities_unchanged):
    target = record["move"]
    before = target["binding"]
    verified = False
    if tracking in ACTIVE_ORDERS and "dispatch_expires_at" in target:
        review = target["review"]
        slot = review["window"]
        verified = (quantities_unchanged and current["delivery_date"] == target["date"]
                    and order_slot_matches(slot, current["delivery_display"], observed)
                    and order_slot_matches(slot, current["provider_slot"], observed)
                    and total == review["amounts"]["combined_minor"]
                    and hosted_oda.arguments_digest(goods) == target["baseline"]["goods_sha256"])
    if verified or tracking in INACTIVE_ORDERS | {"delivered"}:
        record["status"] = "move_verified" if verified else "move_inactive"
        target["result"] = {"observed_at": observed.isoformat(), "tracking": tracking, "delivery_change_verified": verified,
                            "payment_adjustment": "unknown"}
    elif discarding:
        baseline = target["baseline"]
        if (not quantities_unchanged or receipt["no_active_draft"] is not True or any(current[field] != before[field] for field in
                                                          ("delivery_date", "delivery_display", "provider_slot"))
                or total != baseline["total_ore"] or hosted_oda.arguments_digest(goods) != baseline["goods_sha256"]):
            raise ValueError("verify the exact original Oda order and closed delivery draft before abandoning it")
        record["status"] = "move_aborted"


def advance(record, value, key):
    from hosted_oda_cart import now, require_fields

    action, status, target = value["action"], record["status"], record["move"]
    if action == "observe_order_move":
        return observe(record, value, key)
    if action in {"review_order_move_archive", "archive_order_move_unknown"}:
        return archive_read(record, value, "move", frame)
    if action == "approve_order_move_slot" and status == "move_slot_review":
        require_fields(value, ("action", "offer_digest", "approved_calendar_fee_ore"))
        expires = hosted_oda.response_time(target["offer_expires_at"])
        if (now() >= expires or value["offer_digest"] != target["offer_digest"] or type(value["approved_calendar_fee_ore"]) is not int
                or value["approved_calendar_fee_ore"] != target["offer"]["calendar_fee_ore"]):
            raise ValueError("approve the exact Oda delivery offer and calendar fee")
        record["status"] = "move_slot_preflight"
    elif action == "approve_order_move" and status == "move_checkout_review":
        require_fields(value, ("action", "review_digest", "approved_payable_ore", "approved_total_ore"))
        amounts = target["review"]["amounts"]
        if (value["review_digest"] != target["review_digest"] or now() >= hosted_oda.response_time(target["review_expires_at"])
                or type(value["approved_payable_ore"]) is not int or value["approved_payable_ore"] != amounts["payable_minor"]
                or type(value["approved_total_ore"]) is not int or value["approved_total_ore"] != amounts["combined_minor"]):
            raise ValueError("approve the exact Oda delivery move, total and payable adjustment")
        record["status"] = "move_preflight"
    elif action == "abandon_order_move" and status in PENDING:
        require_fields(value, ("action", "owner_confirmed_no_submit"))
        if (value["owner_confirmed_no_submit"] is not True or "dispatch_expires_at" in target
                or now() < hosted_oda.response_time(target["stage_expires_at"])):
            raise ValueError("reconcile the original Oda delivery move without assuming it was unsubmitted")
        record["status"] = "move_discard_read"
    else:
        require_fields(value, ("action",))
        if action == "abort" and status in BEFORE_WRITE:
            record["status"] = "move_aborted"
            record.pop("frame", None)
            return False
        if action == "recheck_order_move" and status in PENDING:
            lease = target.get("dispatch_expires_at", target["stage_expires_at"])
            if now() < hosted_oda.response_time(lease):
                raise ValueError("wait for the original Oda browser action permit to expire before recovery")
            if status in {"move_dispatched", "move_readback"} or now() >= hosted_oda.response_time(target["baseline"]["cutoff_at"]):
                record["status"] = "move_readback"
            else:
                record["status"] = "move_staged"
        elif action != "retry_read" or status not in {"move_read", "move_slot_preflight", "move_preflight", "move_readback", "move_discard_read"}:
            raise ValueError("read the original Oda delivery move without repeating a browser action")
    record["frame"] = frame(record)
    return False

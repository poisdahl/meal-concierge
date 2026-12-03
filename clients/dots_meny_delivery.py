"""One reviewed MENY delivery selection in the native cloud browser."""
from datetime import date, datetime, timedelta, timezone
import re
import time
import uuid

from clients import dots
from core import HouseholdError
from meny import (CHECKOUT_URL, MENY_WEEKDAY_NAMES, meny_delivery_list_price_display, meny_delivery_window_identity, meny_label_slot_ref,
                  meny_selected_delivery, normalize_delivery_slot_ref)


STATE_KEY = "native_delivery_selection"
PENDING = {"dispatching", "dispatched"}
OBSERVATION_ENDINGS = {"delivery_selection_observed", "delivery_price_drift_observed", "delivery_inactive",
                       "delivery_archived_unknown", "delivery_hold_observed", "delivery_hold_expired_observed"}
EVIDENCE = {"evidence_kind": "host_attested_rendered_ui", "backend_freshness": "unverified"}
ORDINARY = {"pending_checkout", "pending_cart_change", "pending_cancellation", "order_change"}


def digest(value):
    return dots.digest(dots.encoded(value))


def validate(request):
    action = request["action"]
    fields = {"operation", "action"} | ({"slot_ref"} if action == "prepare" else {"review_id", "review_digest"})
    if action == "select":
        fields |= {"reservation_approved"}
    if action == "accept_current":
        fields |= {"owner_accepted_unknown", "original_executor_stopped"}
    dots.object_fields(request, fields | ({"renew_selected"} if action == "prepare" else set()), fields)
    if action == "prepare":
        if "renew_selected" in request and request["renew_selected"] is not True:
            raise ValueError("request renewal only for the originally selected MENY window")
        if normalize_delivery_slot_ref(request["slot_ref"])[0] != request["slot_ref"]:
            raise ValueError("use the exact listed MENY window")
    elif (not isinstance(request["review_id"], str) or str(uuid.UUID(request["review_id"])) != request["review_id"]
            or not isinstance(request["review_digest"], str) or re.fullmatch(r"[a-f0-9]{64}", request["review_digest"]) is None):
        raise ValueError("use the exact original MENY delivery review and digest")
    if action == "select" and request["reservation_approved"] is not True:
        raise ValueError("the owner must approve this exact MENY reservation")
    if action == "accept_current" and (request["owner_accepted_unknown"] is not True or request["original_executor_stopped"] is not True):
        raise ValueError("archive only the exact owner-approved original attempt after its executor has stopped")


def context(host):
    value = host.exchange("delivery_context", {})
    fields = {"source_url", "authenticated", "ordinary_cart", "home_delivery", "address_sha256", "delivery"}
    dots.object_fields(value, fields, fields)
    if (value["source_url"] != "https://meny.no/varer"
            or any(value[field] is not True for field in ("authenticated", "ordinary_cart", "home_delivery"))
            or not isinstance(value["address_sha256"], str) or re.fullmatch(r"[a-f0-9]{64}", value["address_sha256"]) is None):
        raise HouseholdError("verify the original MENY cart and its current home delivery address")
    if value["delivery"] is not None:
        meny_delivery_window_identity(value["delivery"])
    return value


def review_inputs(host, slot_ref, *, allow_inactive=False):
    window, _ = normalize_delivery_slot_ref(slot_ref)
    started = time.monotonic()
    # Read the entire picker so a different date's selection cannot be hidden.
    slots = host.call("get_delivery_slots", {"recovery_read": True} if allow_inactive else {})
    selected = meny_selected_delivery(slots["slots"])
    live = context(host)
    cart = host.call("get_cart", {})
    cart_delivery = (cart.get("delivery") or {}).get("display")
    expected_delivery = meny_delivery_window_identity(selected["display"]) if selected else None
    observed = [meny_delivery_window_identity(source) if source is not None else None
                for source in (live["delivery"], cart_delivery)]
    if observed[0] != expected_delivery or observed[1] not in (None, expected_delivery):
        raise HouseholdError("the MENY picker and current cart disagree about delivery")
    if cart["items"] and expected_delivery is not None and observed[1] is None:
        raise HouseholdError("the MENY cart did not confirm its selected delivery")
    goods = sorted(cart["items"], key=lambda item: item["product_id"])
    if len({item["product_id"] for item in goods}) != len(goods):
        raise HouseholdError("MENY delivery needs unambiguous product quantities")
    binding = {"address_sha256": live["address_sha256"], "goods_sha256": digest(goods),
               "product_subtotal": cart["product_subtotal"], "selected": selected["slot_ref"] if selected else None}
    target = next((row for row in slots["slots"] if row["slot_ref"] == window), None)
    if target is None or datetime.fromisoformat(target["start_at"]) <= datetime.now(timezone.utc):
        if allow_inactive:
            return None, binding, started
        raise HouseholdError("the exact MENY delivery window is unavailable")
    display = slots["display"][window]
    if meny_label_slot_ref(display)[0] != window:
        raise HouseholdError("the displayed MENY delivery date changed")
    price = meny_delivery_list_price_display(target, display)
    view = {"window": {key: val for key, val in target.items() if key != "selected"},
            "calendar_price_display": price,
            "calendar_price_scope": "estimate", "delivery_address_sha256": live["address_sha256"],
            "cart_count": cart["count"], "cart_total": cart["total"], "currency": "NOK"}
    return view, {**binding, "calendar_label": display}, started


def renewal_review(host, state, review, binding, previous=None):
    slot = review["window"]["slot_ref"]
    if binding["selected"] != slot or not review["cart_count"] or review["calendar_price_display"] == "pris ikke tilgjengelig":
        raise HouseholdError("renew only the exact selected, priced MENY delivery for the original cart")
    browser = host.config["browser_binding"]
    _, suffix = normalize_delivery_slot_ref(slot)
    day = date.fromisoformat(slot.split(":", 1)[1].split("T", 1)[0])
    label = f"Behold levering {MENY_WEEKDAY_NAMES[day.weekday()]} {suffix}"
    args = {"slot_ref": slot, "calendar_label": binding["calendar_label"], "address_sha256": binding["address_sha256"],
            "keep_label": label}
    value, seen = host.exchange("read_meny_delivery_renewal", args, observation_time=True)
    expected = {"source_url": "https://meny.no/varer", "authenticated": True, "ordinary_cart": True, "dialog_count": 1,
                "account_sha256": browser["account_sha256"], "address_sha256": binding["address_sha256"],
                "selected_slot_ref": slot, "selected_calendar_label": binding["calendar_label"], "selected_count": 1,
                "keep_controls": [{"label": label, "enabled": True, "unobscured": True}], "confirm_count": 0}
    if not isinstance(value, dict) or dots.encoded(value) != dots.encoded({**expected, "hold_expires_at": value.get("hold_expires_at")}):
        raise HouseholdError("verify the sole enabled Behold levering control for the original selected window")
    baselines = []
    if value["hold_expires_at"] is not None:
        baselines.append(dots.timestamp(value["hold_expires_at"]))
    checkout = state.get("native_meny_checkout") or {}
    checkout_hold = None
    if checkout.get("status") in {"checkout_not_submitted", "checkout_review"}:
        quote = checkout["quote"]
        if (checkout["tab"] != browser["tab_id"] or checkout["account"] != {k: v for k, v in browser.items() if k != "tab_id"}
                or quote["address_sha256"] != binding["address_sha256"] or quote["delivery"]["slot_ref"] != slot
                or digest(quote["cart_items"]) != binding["goods_sha256"]):
            raise HouseholdError("the selected MENY delivery differs from the original checkout account, cart, address or window")
        checkout_hold = dots.timestamp(checkout["hold_expires_at"])
        baselines.append(checkout_hold)
    prior = state.get(STATE_KEY) or {}
    prior_renewal = prior.get("review", {}).get("renewal")
    if (prior_renewal and prior["review"]["window"]["slot_ref"] == slot and prior.get("browser_binding_sha256") == digest(browser)):
        if (prior["status"] == "delivery_hold_expired_observed"
                and (checkout_hold is None or checkout_hold <= dots.timestamp(prior["dispatch_emitted_at"]))):
            raise HouseholdError("the attempted MENY renewal has no independently reviewed later active hold; do not click again")
        expiry = dots.timestamp(prior.get("hold_expires_at", prior_renewal["previous_hold_expires_at"]))
        if prior.get("binding") == binding:
            baselines.append(expiry)
        elif prior["status"] == "delivery_hold_observed" and expiry > seen:
            raise HouseholdError("a previously observed MENY hold is still active on this window")
    if not baselines or max(baselines) > seen:
        raise HouseholdError("verify the actual expiry of the original selected MENY hold before renewing it")
    baseline = max(baselines).isoformat()
    renewed = {"control": label, "previous_hold_expires_at": baseline}
    if previous is not None and renewed != previous:
        raise HouseholdError("the original MENY hold or renewal control changed after review")
    return {**review, "renewal": renewed}


def renewal_readback(host, record, accept_inactive):
    review, binding = record["review"], record["binding"]
    slot = review["window"]["slot_ref"]
    browser = host.config["browser_binding"]
    args = {"slot_ref": slot, "address_sha256": binding["address_sha256"]}
    if accept_inactive:
        args["observe_current_selection"] = True
    result, seen = host.exchange("read_meny_delivery_hold", args, observation_time=True)
    fields = {"source_url", "authenticated", "ordinary_cart", "account_sha256", "address_sha256", "slot_ref", "hold"}
    dots.object_fields(result, fields, fields)
    if (result["source_url"] not in {"https://meny.no/varer", CHECKOUT_URL} or result["authenticated"] is not True
            or result["ordinary_cart"] is not True or result["account_sha256"] != browser["account_sha256"]
            or not isinstance(result["address_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", result["address_sha256"])
            or seen < dots.timestamp(record.get("acknowledged_at", record["dispatch_emitted_at"]))):
        raise HouseholdError("read the current hold on the original signed-in MENY account, address and selected window")
    selection = (result["address_sha256"], result["slot_ref"])
    hold = result["hold"]
    if selection != (binding["address_sha256"], slot):
        if (not accept_inactive or result["slot_ref"] == slot or hold != {"status": "not_shown"}
                or result["slot_ref"] is not None and normalize_delivery_slot_ref(result["slot_ref"])[0] != result["slot_ref"]):
            raise HouseholdError("the original MENY hold differs from the observed address or selected window")
    if hold == {"status": "not_shown"}:
        return None, selection
    if isinstance(hold, dict) and set(hold) == {"status", "expires_at"}:
        expiry = dots.timestamp(hold["expires_at"])
        if hold["status"] == "expired" and dots.timestamp(review["renewal"]["previous_hold_expires_at"]) <= expiry <= seen:
            return ("delivery_hold_expired_observed", expiry, seen), selection
    elif (isinstance(hold, dict) and set(hold) == {"status", "remaining_seconds"}
          and type(hold["remaining_seconds"]) is int and 0 < hold["remaining_seconds"] <= (dots.timestamp(review["window"]["start_at"]) - seen).total_seconds()):
        expiry = seen + timedelta(seconds=hold["remaining_seconds"])
    else:
        raise HouseholdError("MENY has not shown an active countdown, expiration time or explicit expired hold; reconcile without another click")
    if (hold["status"] != "active" or expiry <= max(datetime.now(timezone.utc), dots.timestamp(review["renewal"]["previous_hold_expires_at"]))
            or expiry > dots.timestamp(review["window"]["start_at"])):
        raise HouseholdError("verify a newly active MENY hold for the exact selected window; reconcile without another click")
    return ("delivery_hold_observed", expiry, seen), selection


def retained_hold(host, store, record, accept_inactive):
    fresh, selection = renewal_readback(host, record, accept_inactive)
    original = {k: record[k] for k in ("review_id", "review_digest", "call_id", "dispatch_command_id", "browser_binding_sha256")}
    original["slot_ref"] = record["review"]["window"]["slot_ref"]
    if fresh:
        status, expiry, seen = fresh
        proof = {**original, "status": status, "expires_at": expiry.isoformat(), "observed_at": seen.isoformat()}
        pending = {**record, "renewal_hold_observation": proof}
        with store.locked() as state:
            if state[STATE_KEY] != record:
                raise HouseholdError("the original pending MENY renewal changed during its hold read")
            state[STATE_KEY] = pending
        journal = getattr(host.reader, "journal", None)
        if journal is not None:
            journal.retain_delivery_hold(pending)
        return pending, fresh, "current_read", selection
    proof = record.get("renewal_hold_observation")
    journal = getattr(host.reader, "journal", None)
    if journal is not None:
        private = journal.record.get("delivery_hold_evidence")
        if proof is not None and proof != private:
            raise HouseholdError("the local and private observations of the original MENY renewal differ")
        proof = private
    if (isinstance(proof, dict) and proof.get("status") == "delivery_hold_observed" and all(proof.get(k) == v for k, v in original.items())
            and dots.timestamp(record["dispatch_emitted_at"]) <= dots.timestamp(proof["observed_at"])
            <= datetime.now(timezone.utc) < dots.timestamp(proof["expires_at"]) <= dots.timestamp(record["review"]["window"]["start_at"])):
        if "renewal_hold_observation" not in record:
            recovered = {**record, "renewal_hold_observation": proof}
            with store.locked() as state:
                if state[STATE_KEY] != record:
                    raise HouseholdError("the pending MENY renewal changed before restoring its private observation")
                state[STATE_KEY] = recovered
            record = recovered
        return record, (proof["status"], dots.timestamp(proof["expires_at"]), dots.timestamp(proof["observed_at"])), "previous_read", selection
    return record, None, None, selection


def view(record):
    return {**{key: record[key] for key in ("status", "review_id", "review_digest", "review", "expires_at")},
            "dispatch": False, **EVIDENCE,
            **({"observed_at": record["observed_at"], "original_dispatch_outcome": record["dispatch_outcome"]}
               if "observed_at" in record else {}),
            **{key: record[key] for key in ("observed_current_slot_ref", "observed_address_changed", "original_goods_still_match",
                                            "hold_expires_at", "hold_observed_at", "hold_observation_scope")
               if key in record}}


def ending_view(record):
    return {**view(record), "observation_scope": "historical",
            "readback_calendar_price_display": record["readback_calendar_price_display"]}


def readback(host, store, record, *, accept_current=False, original_account_verified=False, verify_account=None):
    window = record["review"]["window"]
    if "renewal" in record["review"] and (not getattr(host, "config", None)
            or record["browser_binding_sha256"] != digest(host.config["browser_binding"])):
        raise HouseholdError("read the original MENY renewal on its bound account and tab")
    # The countdown can disappear when the picker is reopened for the independent cart and delivery checks.
    hold = scope = hold_selection = None
    if "renewal" in record["review"]:
        record, hold, scope, hold_selection = retained_hold(host, store, record, accept_current and original_account_verified)
    pending = record
    reviewed, current, _ = review_inputs(host, window["slot_ref"], allow_inactive=True)
    observed = datetime.now(timezone.utc)
    target_selected = current["selected"] == window["slot_ref"]
    same_cart = all(current[field] == record["binding"][field] for field in ("goods_sha256", "product_subtotal"))
    address_changed = current["address_sha256"] != record["binding"]["address_sha256"]
    inactive = not target_selected and (accept_current or observed >= dots.timestamp(window["end_at"]))
    if hold_selection is not None and hold_selection != (current["address_sha256"], current["selected"]):
        raise HouseholdError("the MENY hold view and independent delivery selection disagree")
    if inactive and hold and hold[0] == "delivery_hold_observed":
        raise HouseholdError("the active MENY hold disagrees with the independently read delivery window")
    if ((address_changed and not (inactive and accept_current and original_account_verified))
            or (not inactive and (not target_selected or reviewed is None or not same_cart))):
        raise HouseholdError("the selected MENY window, address or original cart is unverified; reconcile without resend")
    if verify_account is not None:
        verify_account()
    observed_price = reviewed["calendar_price_display"] if reviewed else None
    price_matches = (current.get("calendar_label") == record["binding"]["calendar_label"]
                     and observed_price == record["review"]["calendar_price_display"])
    status = ("delivery_archived_unknown" if inactive and accept_current else "delivery_inactive" if inactive else
              "delivery_selection_observed" if price_matches else "delivery_price_drift_observed")
    if "renewal" in record["review"] and not inactive:
        if not price_matches:
            raise HouseholdError("the original MENY renewal price, selected calendar label or browser changed")
        if hold is None or hold[0] == "delivery_hold_observed" and hold[1] <= datetime.now(timezone.utc):
            raise HouseholdError("a fresh MENY hold expiry is required after renewal; reconcile without another click")
        status, hold_expires, hold_seen = hold
        record = {**record, "hold_expires_at": hold_expires.isoformat(), "hold_observed_at": hold_seen.isoformat(),
                  "hold_observation_scope": scope}
    record = {**record, "status": status, "observed_at": observed.isoformat(),
              "dispatch_outcome": "host_acknowledged" if record["status"] == "dispatched" else "unknown",
              "readback_calendar_price_display": observed_price, "original_goods_still_match": same_cart,
              "observed_current_slot_ref": current["selected"], "observed_address_changed": address_changed}
    with store.locked() as state:
        if "renewal" in record["review"] and state.get(STATE_KEY) != pending:
            raise HouseholdError("the original MENY renewal changed before its independent readback finished")
        state[STATE_KEY] = record
    return {**view(record), "readback_calendar_price_display": record["readback_calendar_price_display"]}


def handle(host, store, request, command_id):
    action = request["action"]
    state = store.read()
    record = state.get(STATE_KEY)
    if any(state.get(key) for key in ORDINARY):
        raise HouseholdError("reconcile the original MENY cart, checkout or order before working on delivery")
    if action == "prepare":
        if record and record["status"] in PENDING:
            raise HouseholdError("reconcile the original MENY delivery attempt before preparing another window")
        review, binding, _ = review_inputs(host, request["slot_ref"])
        if request.get("renew_selected"):
            review = renewal_review(host, state, review, binding)
        elif binding["selected"] is not None:
            if binding["selected"] == review["window"]["slot_ref"]:
                return {"status": "delivery_already_selected", "review": review, "dispatch": False, **EVIDENCE}
            raise HouseholdError("change an already selected MENY window in the shop")
        if review["calendar_price_display"] == "pris ikke tilgjengelig":
            raise HouseholdError("MENY shows no calendar fee for this window; choose a priced window")
        record = {"status": "delivery_review", "review_id": command_id, "review": review, "binding": binding,
                  "browser_binding_sha256": digest(host.config["browser_binding"]),
                  "review_digest": digest({"review_id": command_id, "browser": host.config["browser_binding"],
                                           "review": review, "binding": binding}),
                  "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}
        journal = getattr(getattr(host, "reader", None), "journal", None)
        if request.get("renew_selected") and journal is not None:
            journal.witness_delivery_review(record)
        with store.locked() as current:
            current[STATE_KEY] = record
        return view(record)
    if not record or any(record[field] != request[field] for field in ("review_id", "review_digest")):
        raise HouseholdError("use the exact original MENY delivery review and approval")
    if (action in {"reconcile", "accept_current"} and "renewal" in record["review"]
            and record["status"] == "delivery_selection_not_dispatched"):
        return {**view(record), "observation_scope": "historical"}
    if action in {"reconcile", "accept_current"} and record["status"] in OBSERVATION_ENDINGS:
        return ending_view(record)
    if record["browser_binding_sha256"] != digest(host.config["browser_binding"]):
        raise HouseholdError("the original MENY delivery review belongs to the retired tab; prepare again")
    if action in {"reconcile", "accept_current"}:
        if record["status"] not in PENDING:
            raise HouseholdError("no dispatch to reconcile for this MENY delivery review")
        if datetime.now(timezone.utc) < dots.timestamp(record["dispatch_expires_at"]):
            raise HouseholdError("wait for the original MENY delivery dispatch frame to expire")
        accepting = action == "accept_current"
        if accepting:
            host.verify_original_account()
        return readback(host, store, record, accept_current=accepting, original_account_verified=accepting,
                        verify_account=host.verify_original_account if accepting else None)
    if record["status"] != "delivery_review" or datetime.now(timezone.utc) >= dots.timestamp(record["expires_at"]):
        raise HouseholdError("the approval expired or the original MENY delivery attempt needs reconciliation")
    slot_ref = record["review"]["window"]["slot_ref"]
    review, binding, started = review_inputs(host, slot_ref)
    if "renewal" in record["review"]:
        review = renewal_review(host, state, review, binding, record["review"]["renewal"])
    if review != record["review"] or binding != record["binding"] or datetime.now(timezone.utc) >= dots.timestamp(record["expires_at"]):
        raise HouseholdError("MENY address, cart or calendar offer changed; prepare a new review")
    dispatched = host.select_delivery(record, started)
    if dispatched["status"] == "delivery_selection_not_dispatched":
        return view(dispatched)
    return readback(host, store, dispatched)

"""Review, submit and reconcile a MENY purchase in the Dot's cloud browser."""

from datetime import datetime, timedelta, timezone
import re

from clients import dots, dots_meny_delivery as delivery, dots_meny_edit as edit
from clients import dots_meny_handoff as handoff, dots_meny_payment as payment
from core import HouseholdError
from meny import CHECKOUT_URL, meny_delivery_window_identity


STATE_KEY = "native_meny_checkout"
PROTECTED_PENDING = {payment.CHECKOUT_RECOVERY_PENDING, "checkout_timeout_pending"}
PENDING = {"checkout_pending"} | PROTECTED_PENDING
RECOVERY_ACTIONS = {"review_unknown", "accept_unknown"}
ACTIONS = {"prepare_native", "submit_native", "request_vipps", "reconcile_native", "inspect_pending"} | RECOVERY_ACTIONS
FINISHED = {"checkout_confirmed", "checkout_not_submitted", "checkout_order_cancelled", "checkout_order_delivered_unverified",
            "checkout_archived_unknown"}
UNKNOWN_READS = {"observe_meny_payment_outcome", "read_meny_checkout_history", "verify_observation_context",
                 "delivery_context", "get_cart", "observe_expired_meny_vipps", "read_retained_meny_vipps_transition"}
HISTORY_ARGUMENTS = {"page": 1, "limit": 1000}
VIPPS_CONTINUATION_MARGIN = timedelta(seconds=45)
READS_BY_ACTION = {
    "request_vipps": {"observe_meny_vipps_form", "send_meny_vipps_request", "observe_meny_payment_outcome"},
    "reconcile_native": {"observe_meny_payment_outcome", "read_meny_checkout_receipt"},
    **{action: UNKNOWN_READS for action in RECOVERY_ACTIONS},
}


def validate(request):
    fields = {"operation", "action"}
    action = request["action"]
    if action != "prepare_native":
        fields.add("checkout_id")
    if action == "submit_native":
        fields |= {"review_digest", "approved_reservation_ore"}
    if action in RECOVERY_ACTIONS:
        fields.add("review_digest")
    if action == "inspect_pending":
        fields |= {"review_digest", "observation_tab_id"}
    if action == "accept_unknown":
        fields |= {"recovery_digest", "owner_accepted_unknown", "original_executor_stopped", "no_payment_or_submission_pending"}
        if "observation_tab_id" in request:
            fields.add("owner_confirmed_vipps_unapproved")
    timeout_modes = {"retained_transition_trace", "recorded_timeout"} & request.keys()
    allowed = fields | {"observation_tab_id", "retained_transition_trace", "recorded_timeout"} if action in RECOVERY_ACTIONS else fields
    if action == "submit_native":
        allowed = allowed | {"dietary_review_digest"}
    dots.object_fields(request, allowed, fields)
    if (len(timeout_modes) > 1 or any(request[key] is not True for key in timeout_modes)
            or timeout_modes and "observation_tab_id" not in request):
        raise ValueError("use one original MENY timeout evidence mode and a separate account observation tab")
    if "checkout_id" in request and not edit.canonical_uuid(request["checkout_id"]):
        raise ValueError("use the exact original MENY checkout reference")
    if action == "submit_native" and (not edit.fingerprint(request["review_digest"]) or not edit.amount(request["approved_reservation_ore"])):
        raise ValueError("use the exact owner-approved MENY checkout review and reservation")
    if action in RECOVERY_ACTIONS | {"inspect_pending"} and not edit.fingerprint(request["review_digest"]):
        raise ValueError("use the exact original MENY checkout review")
    if action == "accept_unknown" and (not edit.fingerprint(request["recovery_digest"]) or any(request[key] is not True for key in
            ("owner_accepted_unknown", "original_executor_stopped", "no_payment_or_submission_pending"))):
        raise ValueError("the owner must accept the exact unknown checkout after all payment and submission activity has stopped")
    if action == "accept_unknown" and "observation_tab_id" in request and request["owner_confirmed_vipps_unapproved"] is not True:
        raise ValueError("the owner must confirm the original MENY Vipps request was never approved")


def history(host, read=None):
    arguments = ("read_meny_checkout_history", HISTORY_ARGUMENTS)
    result = host.exchange(*arguments) if read is None else read(*arguments)[0]
    fields = {"source_origin", "source_path", "authenticated", "account_sha256", "ready", "order_ids", "empty_verified",
              "page", "newest_first", "unfiltered", "rows_complete", "rendered_row_count"}
    dots.object_fields(result, fields, fields)
    edit.check_account(host, result)
    ids = result["order_ids"]
    if (result["source_origin"] != "https://meny.no" or result["source_path"] != "/trumf-profil/nettbutikk"
            or result["ready"] is not True or type(result["page"]) is not int or result["page"] != 1
            or result["newest_first"] is not True or result["unfiltered"] is not True or result["rows_complete"] is not True
            or not isinstance(ids, list) or len(ids) > 1000 or type(result["rendered_row_count"]) is not int
            or result["rendered_row_count"] != len(ids)
            or any(not isinstance(order, str) or re.fullmatch(r"[0-9]{1,20}", order) is None for order in ids)
            or len(set(ids)) != len(ids) or result["empty_verified"] is not (not ids)):
        raise HouseholdError("verify the original account's exact current MENY order history")
    return ids


def cart_digest(cart):
    return delivery.digest({**cart, "items": sorted(cart["items"], key=lambda item: item["product_id"]), "delivery": None})


def view(record):
    status = "checkout_pending" if record["status"] in PENDING else record["status"]
    return {**payment.view(record), "status": status, "checkout_id": record["checkout_id"],
            **{field: record[field] for field in ("quote", "review_digest", "expires_at", "hold_expires_at", "order_id",
                   "confirmation_observed_at", "unknown_review", "original_dispatch_outcome", "payment_outcome",
                   "order_creation", "replay_authorized", "recovery_accepted_at", "reservation_ore",
                   "owner_confirmed_vipps_unapproved") if field in record}}


def handle(host, store, request, command_id):
    action = request["action"]
    state = store.read()
    record = state.get(STATE_KEY)
    context = edit.account_binding(host)
    if action in {"reconcile_native", "accept_unknown"}:
        archived = payment.archived_unknown(state, STATE_KEY, request["checkout_id"])
        if archived:
            review = archived["unknown_review"]
            early = review.get("terminal_gateway_verified") is True
            if (archived["account"] != context or (action == "accept_unknown" and (
                    request["review_digest"] != archived["review_digest"]
                    or request["recovery_digest"] != review["recovery_digest"]
                    or ("observation_tab_id" in request) != early
                    or (request.get("recorded_timeout") and "gateway_timeout" not in archived)
                    or ("recorded_timeout" not in request
                        and ("retained_transition_trace" in request) != ("retained_transition_trace" in archived))
                    or ("observation_tab_id" in review and request.get("observation_tab_id") != review["observation_tab_id"])))):
                raise HouseholdError("use the exact originally accepted unknown MENY checkout receipt")
            return {**view(archived), "observation_scope": "historical"}
    guard = payment.guard_for(record["checkout_id"]) if record and record["status"] in PENDING else None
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
        check = payment.dietary_check(state, quote)
        if check:
            quote["dietary_check"] = check
        expires = min(reviewed["observed_at"] + timedelta(minutes=5), dots.timestamp(reviewed["hold_expires_at"]))
        prepared = {"status": "checkout_review", "checkout_id": command_id, "account": context, "tab": tab,
                    "quote": quote, "expires_at": expires.isoformat(), "hold_expires_at": reviewed["hold_expires_at"],
                    "review_digest": delivery.digest({
                        "checkout_id": command_id, "quote": quote, "account": context, "tab": tab,
                    })}
        journal = getattr(getattr(host, "reader", None), "journal", None)
        if journal is not None:
            journal.witness_checkout_review(prepared, host.config["browser_binding"])
        payment.replace(store, STATE_KEY, record, prepared)
        return view(prepared)
    if not record or record["checkout_id"] != request["checkout_id"] or record["account"] != context:
        raise HouseholdError("use the exact original MENY checkout and account")
    if action == "submit_native":
        return submit(host, store, record, request)
    if record["status"] not in PENDING:
        if action == "reconcile_native" and record["status"] in FINISHED:
            return {**view(record), "observation_scope": "historical"}
        raise HouseholdError("the original MENY checkout has no pending payment")
    if action == "inspect_pending":
        return inspect_pending(host, record, request)
    if action == "request_vipps":
        updated = payment.phone(host, STATE_KEY, record, record["checkout_id"], record["quote"]["reservation_ore"],
                                dots.timestamp(record["expires_at"]), resume_verified_checkout=True)
        return view(updated)
    if record["status"] not in PROTECTED_PENDING and needs_exact_gateway_evidence(record):
        protected = {**record, "status": payment.CHECKOUT_RECOVERY_PENDING}
        payment.replace(store, STATE_KEY, record, protected)
        record = protected
    if action in RECOVERY_ACTIONS:
        return recover_unknown(host, store, record, request)
    return reconcile(host, store, record)


def inspect_pending(host, record, request):
    merchant = record["merchant"]
    original_orders = merchant.get("before_orders")
    if (request["review_digest"] != record["review_digest"] or request["observation_tab_id"] == record["tab"]
            or not payment.leases_expired(record)
            or datetime.now(timezone.utc) < checkout_expiry(record)
            or not isinstance(original_orders, list) or not edit.fingerprint(merchant.get("original_cart_sha256"))):
        raise HouseholdError("inspection requires the original MENY review, expired leases, complete baseline and a separate tab")
    orders, address, cart, observed = host.expired_checkout_reads(request["observation_tab_id"])
    added = len(orders) - len(original_orders)
    anchor_intact = added >= 0 and orders[added:] == original_orders
    phone = record.get("phone") or {}
    return {**payment.view(record), "status": "checkout_pending", "checkout_id": record["checkout_id"],
            "observation_scope": "fresh", "observed_at": observed.isoformat(),
            "history_anchor_intact": anchor_intact, "complete_history_unchanged": orders == original_orders,
            "candidate_count": added if anchor_intact else None,
            "original_cart_unchanged": cart_digest(cart) == merchant["original_cart_sha256"],
            "original_address_unchanged": address["address_sha256"] == record["quote"]["address_sha256"],
            "phone_permit_issued": "call_id" in phone,
            "unattributed_vipps_waiting_recorded": "unattributed_waiting_observed_at" in phone,
            "gateway_location_recorded": (edit.fingerprint(record.get("gateway_location_sha256"))
                                          or edit.fingerprint(phone.get("location_sha256"))),
            "direct_transition_recorded": "gateway_transition_observed_at" in record,
            "terminal_timeout_recorded": isinstance(record.get("gateway_timeout"), dict),
            "terminal_timeout_conflicted": payment.timeout_conflicted(record),
            "linked_order_recorded": "order_id" in record}


def submit(host, store, record, request):
    from dietary_assessment import require_native_dietary_review

    now = datetime.now(timezone.utc)
    expires = dots.timestamp(record["expires_at"])
    quote = record["quote"]
    if (record["status"] != "checkout_review" or record["review_digest"] != request["review_digest"]
            or quote["reservation_ore"] != request["approved_reservation_ore"] or now >= expires
            or record["tab"] != host.config["browser_binding"]["tab_id"]):
        raise HouseholdError("the exact MENY checkout approval expired, changed or was used")
    require_native_dietary_review(quote.get("dietary_check"), request)
    original_orders = history(host)
    reviewed = handoff.checkout(host, native=True)
    if "quote" in reviewed:
        check = payment.dietary_check(store.read(), reviewed["quote"])
        if check:
            reviewed["quote"]["dietary_check"] = check
    if reviewed.get("quote") != quote:
        raise HouseholdError("the MENY checkout changed; prepare a new exact review")
    hold = min(dots.timestamp(record.get("hold_expires_at", record["expires_at"])), dots.timestamp(reviewed["hold_expires_at"]))
    latest_submit = hold - VIPPS_CONTINUATION_MARGIN
    now = datetime.now(timezone.utc)
    if now >= latest_submit:
        raise HouseholdError("the MENY delivery hold leaves too little time to start Vipps; renew the approved window and review checkout again")
    admit_by = min(expires, latest_submit, reviewed["observed_at"] + timedelta(seconds=45))
    if now >= admit_by:
        raise HouseholdError("the fresh MENY checkout observation expired before submission")
    cart_sha256 = cart_digest(host.last_cart)
    journal = getattr(getattr(host, "reader", None), "journal", None)
    if journal is not None:
        journal.check_checkout_retry(record["checkout_id"], quote, original_orders, cart_sha256, host.config["browser_binding"])
    result = host.dispatch_payment(STATE_KEY, record, record["checkout_id"], "checkout_pending", "merchant",
                                   "submit_meny_checkout", {"url": CHECKOUT_URL, "control": payment.CHECKOUT_CONTROL,
                                    "checkout_id": record["checkout_id"], "review_digest": record["review_digest"],
                                    "quote": quote, "before_orders": original_orders,
                                    "original_cart_sha256": cart_sha256}, admit_by, payment_expires=hold)
    if result["merchant"]["ending"] == "not_dispatched":
        return close_stopped_checkout(store, result)
    return view(result)


def close_stopped_checkout(store, record):
    stopped = {**record, "status": "checkout_not_submitted"}
    payment.replace(store, STATE_KEY, record, stopped, release=record["checkout_id"])
    return view(stopped)


def recover_unknown(host, store, record, request):
    quote = record["quote"]
    merchant = record["merchant"]
    now = datetime.now(timezone.utc)
    observation_tab = request.get("observation_tab_id")
    if ("order_id" in record or "confirmation_observed_at" in record or merchant.get("ending") == "not_dispatched"
            or "original_cart_sha256" not in merchant or request["review_digest"] != record["review_digest"]
            or not payment.retirement_window_expired(record)
            or observation_tab is None and now < dots.timestamp(quote["delivery"]["end_at"])):
        raise HouseholdError("unknown checkout recovery requires the original complete baseline, expired payment leases and ended delivery")
    if now < checkout_expiry(record):
        raise HouseholdError("wait for the original MENY checkout hold and continuation to expire before timeout recovery")
    accept = request["action"] == "accept_unknown"
    previous = record.get("unknown_review") or {}
    if accept and (request["recovery_digest"] != previous.get("recovery_digest") or now >= dots.timestamp(previous["expires_at"])):
        raise HouseholdError("obtain and accept the exact current unknown checkout recovery review")
    timeout = None
    if observation_tab is not None:
        if observation_tab == record["tab"]:
            raise HouseholdError("use a separate account observation tab for this MENY checkout")
        if request.get("recorded_timeout"):
            timeout = recorded_timeout(host, record)
        else:
            trace = read_retained_transition(host, record) if request.get("retained_transition_trace") else None
            record, timeout = capture_timeout(host, store, record, trace)
        orders, address, cart, observed = host.expired_checkout_reads(observation_tab)
        if observed <= dots.timestamp(timeout["observed_at"]):
            raise HouseholdError("obtain fresh account evidence after the original MENY gateway timeout")
        source = "original_vipps_timeout" if timeout["phone_call_id"] is not None else "original_vipps_timeout_before_phone"
    else:
        value, record, observed = payment.observe(host, STATE_KEY, record, record["checkout_id"], (quote["reservation_ore"],))
        if value["status"] == "merchant_confirmed":
            attached = attach_confirmation(store, record, value["order_id"], observed)
            return {**view(attached), "payment_state": "merchant_confirmed", "next_action": "reconcile_native"}
        if value["status"] != "shop_readback" or needs_exact_gateway_evidence(record):
            raise HouseholdError("the original checkout has an open payment; reconcile it before navigating")
        host.verify_original_account()
        orders, address, cart = history(host), delivery.context(host), host.call("get_cart", {})
        host.verify_original_account()
        source = "shop_readback"
    original_orders = merchant["before_orders"]
    added = len(orders) - len(original_orders)
    if added < 0 or orders[added:] != original_orders:
        raise HouseholdError("the complete original MENY history anchor is missing or reordered; keep the original checkout")
    candidates = orders[:added]
    goods = cart_digest(cart)
    terminal_after_delivery = timeout is not None and observed >= dots.timestamp(quote["delivery"]["end_at"])
    selected = (cart["delivery"] or {}).get("display")
    expected = meny_delivery_window_identity(quote["delivery"]["display"])
    windows = [meny_delivery_window_identity(text) if text is not None else None for text in (address["delivery"], selected)]
    original_cart = goods == merchant["original_cart_sha256"]
    empty_after_new_orders = bool(candidates) and not cart["items"]
    if (address["address_sha256"] != quote["address_sha256"] or not (original_cart or empty_after_new_orders)
            or any(window not in (None, expected) for window in windows)
            or (windows[0] != windows[1] and not (empty_after_new_orders and windows[1] is None))):
        raise HouseholdError("verify the original MENY address, ordinary cart, amounts and expired delivery selection")
    if timeout is not None and not terminal_after_delivery and (candidates or not original_cart):
        raise HouseholdError("early MENY checkout recovery needs unchanged complete order history and cart")
    current = {"candidate_count": len(candidates), "candidate_ids_sha256": delivery.digest(candidates),
               "complete_history_unchanged": not candidates, "original_cart_unchanged": original_cart,
               "cart_scope": "original_cart" if original_cart else "empty_ordinary_cart"}
    current["original_delivery_still_selected" if observation_tab is not None else "expired_delivery_still_selected"] = windows[0] is not None
    if terminal_after_delivery:
        current["delivery_window_ended"] = True
    facts = {"checkout_id": record["checkout_id"], "review_digest": record["review_digest"],
             "shop_status": source,
             "account": record["account"], "tab": host.config["browser_binding"]["tab_id"], "merchant_call_id": merchant["call_id"],
             "history_sha256": delivery.digest(orders), "cart_sha256": goods, "address_sha256": address["address_sha256"],
             **current}
    if timeout is not None:
        facts.update(observation_tab=observation_tab, gateway_timeout_sha256=delivery.digest(timeout))
    else:
        facts["no_payment_pending"] = True
    proof = delivery.digest(facts)
    if accept:
        if (proof != previous["proof_sha256"] or observed <= dots.timestamp(previous["observed_at"])
                or datetime.now(timezone.utc) >= dots.timestamp(previous["expires_at"])):
            raise HouseholdError("the approved unknown MENY checkout observations changed or expired; review them again")
        updated = {**record, "status": "checkout_archived_unknown", "original_dispatch_outcome": "unknown",
                   "payment_outcome": "unknown", "order_creation": "unknown", "replay_authorized": False,
                   "recovery_accepted_at": observed.isoformat(), "acceptance_command_id": host.command_id}
        if timeout is not None:
            updated["owner_confirmed_vipps_unapproved"] = True
            if "retained_transition_trace" in timeout:
                updated["retained_transition_trace"] = timeout["retained_transition_trace"]
        payment.replace(store, STATE_KEY, record, updated, release=record["checkout_id"], archive_attempt=record["checkout_id"])
    else:
        review = {"proof_sha256": proof, "observed_at": observed.isoformat(), "order_count": len(orders),
                  **current, "expires_at": (observed + timedelta(minutes=5)).isoformat()}
        review["terminal_gateway_verified" if timeout is not None else "no_payment_pending"] = True
        if timeout is not None:
            review.update(terminal_gateway_observed_at=timeout["observed_at"], observation_tab_id=observation_tab,
                          phone_permit_issued=timeout["phone_call_id"] is not None)
            if "retained_transition_trace" in timeout:
                review["retained_transition_trace"] = timeout["retained_transition_trace"]
        review["recovery_digest"] = delivery.digest(review)
        updated = {**record, "unknown_review": review}
        payment.replace(store, STATE_KEY, record, updated)
    result = view(updated)
    if timeout is not None:
        result["terminal_observation_scope"] = "historical" if request.get("recorded_timeout") else "fresh"
    return result


def checkout_expiry(record):
    return max(dots.timestamp(record["expires_at"]), dots.timestamp(record.get("hold_expires_at", record["expires_at"])))


def needs_exact_gateway_evidence(record):
    return ("gateway_timeout_conflict_observed_at" in record
            or bool({"request_observed_at", "unattributed_waiting_observed_at"} & (record.get("phone") or {}).keys()))


def no_phone_permit(record):
    phone = record.get("phone") or {}
    return ("phone" not in record or ("unattributed_waiting_observed_at" in phone and
            phone.keys() <= {"unattributed_waiting_observed_at", "unattributed_waiting_location_sha256"}))


def retained_transition_identity(host, record):
    merchant = record["merchant"]
    binding = host.config["browser_binding"]
    location = record.get("gateway_location_sha256")
    hold = dots.timestamp(record["expires_at"])
    if (not no_phone_permit(record) or "gateway_transition_observed_at" in record
            or merchant.get("ending") not in (None, "dispatched") or "hold_expires_at" not in record
            or binding["tab_id"] != record["tab"] or not edit.fingerprint(location)
            or not all(edit.canonical_uuid(merchant.get(key)) for key in ("command_id", "call_id"))
            or datetime.now(timezone.utc) < hold):
        raise HouseholdError("retained trace recovery requires the original expired hold, merchant permit and gateway without a phone permit")
    return {"checkout_id": record["checkout_id"], "merchant_command_id": merchant["command_id"],
            "merchant_call_id": merchant["call_id"], "browser_id": binding["browser_id"], "tab_id": record["tab"],
            "location_sha256": location, "amount_ore": record["quote"]["reservation_ore"]}


def verify_retained_transition(record, identity, proof, observed):
    merchant = record["merchant"]
    hold = dots.timestamp(record["expires_at"])
    expected = {**identity, "source": "retained_contemporaneous_browser_trace", "checkout_url": CHECKOUT_URL,
                "control": payment.CHECKOUT_CONTROL, "merchant": "MENY", "currency": "NOK", "origin": payment.ORIGIN, "path": payment.PATH}
    fields = set(expected) | {"original_artifacts_reopened", "click_observed", "click_count", "direct_transition",
                              "no_intervening_click_or_navigation", "request_sent", "request_pending", "clicked_at", "form_observed_at",
                              "artifact_sha256", "evidence_sha256"}
    dots.object_fields(proof, fields, fields)
    if (any(proof[key] != value for key, value in expected.items()) or type(proof["amount_ore"]) is not int
            or type(proof["click_count"]) is not int or proof["click_count"] != 1
            or any(proof[key] is not True for key in ("original_artifacts_reopened", "click_observed", "direct_transition",
                                                      "no_intervening_click_or_navigation"))
            or proof["request_sent"] is not False or proof["request_pending"] is not False):
        raise HouseholdError("the original retained browser trace must identify the single checkout click and its unsent Vipps form")
    artifacts = proof["artifact_sha256"]
    if (not isinstance(artifacts, list) or not 2 <= len(artifacts) <= 8 or not all(edit.fingerprint(item) for item in artifacts)
            or artifacts != sorted(set(artifacts))
            or proof["evidence_sha256"] != delivery.digest({key: value for key, value in proof.items() if key != "evidence_sha256"})):
        raise HouseholdError("verify the exact original retained browser artifacts and canonical evidence digest")
    clicked, form_seen = (dots.timestamp(proof[key]) for key in ("clicked_at", "form_observed_at"))
    emitted = dots.timestamp(merchant["emitted_at"])
    if (clicked.utcoffset() != timedelta(0) or form_seen.utcoffset() != timedelta(0)
            or not emitted <= clicked < dots.timestamp(merchant["expires_at"]) or clicked >= hold
            or clicked >= dots.timestamp(record["hold_expires_at"])
            or not clicked < form_seen <= observed or form_seen >= emitted + timedelta(minutes=3)):
        raise HouseholdError("the retained MENY click or first Vipps form falls outside the original attempt")
    if merchant.get("ending") == "dispatched":
        acknowledged = dots.timestamp(merchant["observed_at"])
        if not clicked <= acknowledged < dots.timestamp(merchant["expires_at"]) or acknowledged > observed:
            raise HouseholdError("the retained MENY click does not match its original acknowledgement")


def read_retained_transition(host, record):
    identity = retained_transition_identity(host, record)
    proof, observed = host.exchange("read_retained_meny_vipps_transition", identity, observation_time=True)
    verify_retained_transition(record, identity, proof, observed)
    return proof, observed


def phone_request_observed_at(record):
    phone = record.get("phone") or {}
    if phone.get("ending") in (None, "dispatched"):
        return phone.get("request_observed_at")
    waiting = phone.get("unattributed_waiting_observed_at")
    if (phone.get("ending") == "not_dispatched" and record["merchant"].get("ending") == "dispatched"
            and "request_observed_at" not in phone and waiting is not None
            and phone.get("location_sha256") == phone.get("unattributed_waiting_location_sha256")):
        stopped = dots.timestamp(phone["observed_at"])
        if dots.timestamp(phone["emitted_at"]) <= stopped < dots.timestamp(phone["expires_at"]) and stopped <= dots.timestamp(waiting):
            return waiting
    return None


def timeout_identity(host, record, retained_trace):
    binding = host.config["browser_binding"]
    merchant = record["merchant"]
    phone = record.get("phone")
    if not no_phone_permit(record):
        observed_request = phone_request_observed_at(record)
        if (merchant.get("ending") not in (None, "dispatched") or not phone or observed_request is None
                or not edit.canonical_uuid(phone.get("call_id")) or phone.get("amount_ore") != record["quote"]["reservation_ore"]
                or dots.timestamp(observed_request) < dots.timestamp(phone["emitted_at"])):
            raise HouseholdError("verify the observed MENY Vipps request against the original permit")
        location, phone_call_id = phone.get("location_sha256"), phone["call_id"]
    else:
        location, phone_call_id = record.get("gateway_location_sha256"), None
        transition = record.get("gateway_transition_observed_at")
        if retained_trace is None and (transition is None or dots.timestamp(transition) < dots.timestamp(merchant["emitted_at"])):
            raise HouseholdError("verify the original direct MENY transition before archiving an unsent Vipps request")
        waiting = (phone or {}).get("unattributed_waiting_observed_at")
        first_form = retained_trace["form_observed_at"] if retained_trace is not None else transition
        if waiting is not None and dots.timestamp(waiting) < dots.timestamp(first_form):
            raise HouseholdError("verify the original MENY Vipps form before its unattributed waiting observation")
        waiting_location = (phone or {}).get("unattributed_waiting_location_sha256")
        if waiting_location is not None and waiting_location != location:
            raise HouseholdError("the terminal MENY gateway differs from the observed waiting request")
        if (waiting is not None and waiting_location is None
                and (transition is None or dots.timestamp(transition) > dots.timestamp(waiting))):
            raise HouseholdError("the original MENY waiting observation did not record its gateway identity")
    if (record["tab"] != binding["tab_id"] or not edit.fingerprint(location)):
        raise HouseholdError("early recovery requires the original observed MENY Vipps gateway and tab")
    return {"merchant_call_id": merchant["call_id"], "phone_call_id": phone_call_id,
            "location_sha256": location, "tab_id": record["tab"]}


def verified_timeout_record(host, record):
    timeout = record.get("gateway_timeout")
    if not isinstance(timeout, dict):
        raise HouseholdError("no verified original MENY gateway timeout was recorded")
    trace = timeout.get("retained_transition_trace")
    identity = timeout_identity(host, record, trace)
    observed = dots.timestamp(timeout.get("observed_at"))
    expected = {**identity, "browser_id": host.config["browser_binding"]["browser_id"], "observed_at": timeout["observed_at"]}
    if trace is not None:
        verify_retained_transition(record, retained_transition_identity(host, record), trace, observed)
        expected["retained_transition_trace"] = trace
    earliest = max(checkout_expiry(record), dots.timestamp(record["merchant"]["expires_at"]))
    if identity["phone_call_id"] is not None:
        phone = record["phone"]
        earliest = max(earliest, dots.timestamp(phone["expires_at"]), dots.timestamp(phone_request_observed_at(record)))
    elif trace is None:
        earliest = max(earliest, dots.timestamp(record["gateway_transition_observed_at"]))
    if timeout != expected or not earliest <= observed <= datetime.now(timezone.utc):
        raise HouseholdError("the recorded timeout does not match the original MENY gateway")
    return timeout


def recorded_timeout(host, record):
    if record["status"] not in PROTECTED_PENDING and "gateway_timeout" in record:
        raise HouseholdError("re-observe this original MENY gateway with the current recovery runner")
    timeout = verified_timeout_record(host, record)
    if timeout_precedes_other_evidence(record, dots.timestamp(timeout["observed_at"])):
        raise HouseholdError("later original MENY gateway evidence contradicts the recorded timeout")
    return timeout


def timeout_precedes_other_evidence(record, observed):
    waiting = (record.get("phone") or {}).get("unattributed_waiting_observed_at")
    return any(time is not None and observed <= dots.timestamp(time) for time in
               (record.get("gateway_timeout_conflict_observed_at"), waiting))


def capture_timeout(host, store, record, trace_read):
    retained_trace, trace_observed = trace_read if trace_read is not None else (None, None)
    identity = timeout_identity(host, record, retained_trace)
    previous = verified_timeout_record(host, record) if "gateway_timeout" in record else None
    if previous and retained_trace != previous.get("retained_transition_trace"):
        old_trace = previous.get("retained_transition_trace")
        if old_trace and retained_trace and any(old_trace[key] != retained_trace[key] for key in ("clicked_at", "form_observed_at")):
            payment.record_timeout_conflict(store, STATE_KEY, record, trace_observed)
        raise HouseholdError("the timeout observations identify different original MENY transition evidence")
    facts, observed = host.exchange("observe_expired_meny_vipps", {"checkout_id": record["checkout_id"], **identity},
                                   observation_time=True)
    message = facts.get("message")
    expected = {**identity, "origin": payment.ORIGIN, "path": payment.PATH, "message": message, "request_pending": False}
    if previous and isinstance(message, str) and facts.get("request_pending") is True and facts == {**expected, "request_pending": True}:
        payment.record_timeout_conflict(store, STATE_KEY, record, observed)
    if (message not in ("Oh no, your payment timed out", "Oh no, your payment timed out.")
            or facts != expected or facts["request_pending"] is not False):
        raise HouseholdError("verify the explicit timeout on the original MENY Vipps gateway")
    if timeout_precedes_other_evidence(record, observed):
        raise HouseholdError("obtain an original MENY gateway timeout observed after the conflicting evidence")
    proof = {**identity, "browser_id": host.config["browser_binding"]["browser_id"], "observed_at": observed.isoformat()}
    if retained_trace is not None:
        proof["retained_transition_trace"] = retained_trace
    if previous:
        if proof != {**previous, "observed_at": proof["observed_at"]}:
            raise HouseholdError("the timeout observations identify different MENY gateways")
        if (not timeout_precedes_other_evidence(record, dots.timestamp(previous["observed_at"]))
                and record["status"] in PROTECTED_PENDING):
            return record, previous
    # The existing purchase guard remains active. Older runners cannot read
    # this gateway without recognizing and invalidating conflicting evidence.
    updated = {**record, "status": payment.CHECKOUT_RECOVERY_PENDING, "gateway_timeout": proof}
    updated.pop("unknown_review", None)
    verified_timeout_record(host, updated)
    payment.replace(store, STATE_KEY, record, updated)
    return updated, proof


def attach_confirmation(store, record, order_id, observed):
    if order_id in record["merchant"]["before_orders"]:
        raise HouseholdError("the returned MENY order was already present before this checkout")
    attached = {**record, "order_id": order_id, "confirmation_observed_at": observed.isoformat()}
    attached.pop("unknown_review", None)
    payment.replace(store, STATE_KEY, record, attached)
    return attached


def reconcile(host, store, record):
    checkout_id = record["checkout_id"]
    quote = record["quote"]
    if record["merchant"].get("ending") == "not_dispatched":
        return close_stopped_checkout(store, record)
    if "order_id" not in record:
        value, record, observed = payment.observe(host, STATE_KEY, record, checkout_id, (quote["reservation_ore"],))
        if value["status"] != "merchant_confirmed":
            return {**view(record), "payment_state": value["status"]}
        record = attach_confirmation(store, record, value["order_id"], observed)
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

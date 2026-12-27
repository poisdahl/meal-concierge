"""Owner-directed local closure of a delivered, unattributable Oda checkout."""
from collections.abc import Mapping
from copy import deepcopy
import hashlib
import re

import checkout_retirement
from core import HouseholdError, UNATTRIBUTED_CLOSURE_STATE_VERSION as READER, money_cents
from oda_browser import require_order_binding
from payment_attempts import VIPPS_REJECTIONS
from retail_history import MAX_CANDIDATES, possible_ids
import retail_order_evidence as evidence
from service_common import (UNRESOLVED_CHECKOUT_STATUSES, canonical, order_matches_checkout,
                            order_proven_unrelated, safe_order_id)


def _terminal(pending, observation):
    terminal = observation.get("terminal_status")
    accepted = pending.get("vipps_accepted_confirmation_id")
    if (terminal == "ACCEPTED" and observation.get("status") == "sent"
            and accepted == pending["confirmation_id"]):
        return terminal
    if terminal in VIPPS_REJECTIONS and observation.get("status") == "expired" and not accepted:
        return terminal


def native_proof(browser, pending, observation, deadline):
    """A generic sent or expired result is insufficient to close an unbound checkout."""
    terminal = _terminal(pending, observation)
    inspect = getattr(browser, "checkout_vipps_closure_state", None)
    if not terminal or not callable(inspect):
        return None
    proof = inspect(pending["vipps_request_context"], deadline=deadline)
    identity = proof.get("native_payment_digest")
    if (_terminal(pending, proof) == terminal and isinstance(identity, str)
            and re.fullmatch("[0-9a-f]{64}", identity)):
        return {"terminal_status": terminal, "native_payment_digest": identity}


def record_observation(pending, matches, unresolved, proof):
    """A hint for status only. Neither action relies on this in place of another read."""
    history = pending["closure_history"]
    history.pop("payment", None)
    if (proof and not unresolved and len(matches) >= 2
            and all(tracking.get("status") == "delivered" for _, tracking in matches.values())):
        history["payment"] = proof


def _digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _binding(pending):
    return require_order_binding({
        "account_reference_digest": pending["browser_review"].get("account_reference_digest"),
        "receipt_address": pending["summary"]["delivery"].get("address"),
    })


def _journal(state, token):
    """Only an original, interactive, unbound dispatch recorded from the outset."""
    pending = state.get("pending_checkout") or {}
    history = pending.get("closure_history") or {}
    context = pending.get("vipps_request_context") or {}
    if (state.get("version") != READER or state.get("provider") != "oda"
            or state.get("requires_managed_recovery") is not True
            or not isinstance(history, Mapping) or not isinstance(context, Mapping)
            or not isinstance(pending.get("browser_review"), Mapping)
            or not isinstance(pending.get("summary"), Mapping)
            or not isinstance(pending["summary"].get("delivery"), Mapping)
            or not token or pending.get("confirmation_id") != token
            or pending.get("status") not in UNRESOLVED_CHECKOUT_STATUSES
            or pending.get("candidate_binding_ambiguous") is not True
            or history.get("incomplete") is not False or not isinstance(history.get("seen"), list)
            or any(state.get(k) for k in ("order_change", "pending_cancellation", "pending_cart_change",
                                         "pending_delivery_selection"))
            or any(pending.get(k) is not None for k in (
                "order_change", "occurrence", "scheduler_context", "recovery", "restore_recovery",
                "unpaid_order_id", "payment_failure", "authentication_context", "payment_abort", "payment_switch",
                "closed_source", "archived_vipps_expiry", "reopened_vipps_requests", "owner_payment_report_id",
                "prior_payment_approval_id", "owner_vipps_approval_completed_at",
                "owner_reported_no_vipps_request_after_attempt_at"))
            or pending.get("weekly") or pending.get("automatic_checkout")
            or (pending.get("checkout_payment") or {}).get("method") != "vipps"
            or not pending.get("vipps_request_attempted_at")
            or set(context) != {"order_id", "tab_id", "expected_total", "gateway_url_digest"}
            or not isinstance(context["tab_id"], str) or not context["tab_id"].strip()
            or not isinstance(context["gateway_url_digest"], str)
            or not re.fullmatch("[0-9a-f]{64}", context["gateway_url_digest"])
            or type(context["expected_total"]) is not int or context["expected_total"] <= 0
            or context["expected_total"] != money_cents(pending["summary"].get("total"))
            or token in state.get("protected_results", {}) or checkout_retirement.prior_receipts(state, pending)
            or checkout_retirement.retained_order(pending, None, {}) is not None):
        raise HouseholdError("This checkout cannot be closed without attribution. Preserve it and reconcile.")
    payment = history.get("payment")
    if not isinstance(payment, Mapping) or not re.fullmatch("[0-9a-f]{64}", str(payment.get("native_payment_digest"))):
        raise HouseholdError("Reconcile the original mobile payment before local review")
    terminal = payment.get("terminal_status")
    if terminal == "ACCEPTED":
        valid = (pending.get("vipps_accepted_confirmation_id") == token
                 and pending.get("vipps_request_status") in {"sent", "dispatching", "unknown"}
                 and not pending.get("vipps_expiry_gateway_digest"))
    else:
        valid = (terminal in VIPPS_REJECTIONS and not pending.get("vipps_accepted_confirmation_id")
                 and pending.get("vipps_request_status") == "expired"
                 and pending.get("vipps_expiry_gateway_digest") == context["gateway_url_digest"])
    if not valid:
        raise HouseholdError("The original mobile request is unresolved. Reconcile without submitting again.")
    _binding(pending)
    before = evidence.listed_ids(pending.get("orders_before")) | evidence.prior_ids(state, pending)
    seen = {safe_order_id(key) for key in history["seen"]}
    candidates = evidence.outstanding(pending)
    if (not 2 <= len(candidates) <= len(seen) <= MAX_CANDIDATES or not candidates <= seen or before & seen
            or sorted(seen) != history["seen"] or sorted(candidates) != pending["retail_candidate_ids"]):
        raise HouseholdError("Incomplete or conflicting order history prevents unattributed closure")
    keys = {key: record for key, record in state.get("protected_requests", {}).items()
            if record.get("confirmation_id") == token}
    if any(record.get("kind") != "checkout" or record.get("target_id") is not None
           or record.get("result") is not None or record.get("completed_at") for record in keys.values()):
        raise HouseholdError("An existing checkout receipt conflicts with local closure")
    return _digest({"pending": pending, "requests": keys, "excluded_baseline": sorted(before)}), before


def next_review(state):
    pending = state.get("pending_checkout") or {}
    if not pending.get("closure_history"):
        return None
    token = pending.get("confirmation_id")
    try:
        _journal(state, token)
    except HouseholdError:
        return None
    return {"operation": "checkout", "action": "review_unattributed_closure", "confirmation_id": token,
            "reason": "Review the delivered candidates before asking the owner about local closure. "
                      "Payment and attribution are unknown. Do not order again."}


def observe_page(app, state, page):
    """A separate order lookup can reveal a competitor between reconciliations."""
    pending = state.get("pending_checkout") or {}
    history = pending.get("closure_history")
    if (not history or history["incomplete"] or evidence.pay_order_id(pending)
            or pending.get("recovery") or pending.get("unpaid_order_id")):
        return
    before = evidence.listed_ids(pending["orders_before"]) | evidence.prior_ids(state, pending)
    visible, ambiguous = possible_ids(page)
    extra = visible - before - set(history["seen"])
    if extra or ambiguous:
        app._remember_checkout_candidates(pending, evidence.outstanding(pending) | extra, ambiguous=ambiguous)


def _check_delivery(*sources):
    for source in sources:
        for key in ("status", "orderStatus", "order_status"):
            if key in source and str(source[key]).casefold() != "delivered":
                raise HouseholdError("Each candidate must still show delivery")
        for key in ("paymentStatus", "payment_status"):
            if key in source and str(source[key]).casefold() not in {"paid", "captured", "settled"}:
                raise HouseholdError("A conflicting merchant payment status prevents local closure")


def _read_orders(app, pending, before, deadline):
    client = app.provider_client
    seen = set(pending["closure_history"]["seen"])
    candidates = evidence.outstanding(pending)
    first = client.call("get_orders", {"page": 1, "size": evidence.PAGE_SIZE}, deadline=deadline)
    # Preserve newly observed competitors even on an interrupted review.
    history = app._checkout_candidate_history(pending, first, before | seen, deadline)
    visible = evidence.listed_ids(history) - before
    if visible != seen:
        raise HouseholdError("Merchant history changed. Reconcile the original checkout before review.")
    orders = {}
    summary = pending["summary"]
    binding = _binding(pending)
    for identity in sorted(visible):
        order, tracking = app._read_checkout_pair(pending, identity, deadline)
        listed = evidence.listed_order(history, identity)
        evidence.verify_pair(order, tracking, identity, pending, listed)
        row = {"order": order, "tracking": tracking, "listed": listed, "candidate": identity in candidates}
        if identity in candidates:
            addressed = order if "deliveryAddress" in order or "delivery_address" in order else {
                **order, "deliveryAddress": binding["receipt_address"]}
            _check_delivery(listed, order, tracking)
            if tracking.get("status") != "delivered" or not order_matches_checkout(addressed, summary, provider="oda"):
                raise HouseholdError("Each candidate must still match checkout and show delivery")
            comparison = checkout_retirement.compare(summary, order, binding)
            if comparison["goods_changes"] or comparison["difference_ore"]:
                raise HouseholdError("Changed goods or totals prevent unattributed closure")
            observed = app.browser.read_order_binding(identity, order, deadline=deadline, expected_binding=binding)
            if canonical(require_order_binding(observed)) != canonical(binding):
                raise HouseholdError("The receipt account or address changed")
            row.update(binding=observed, comparison=comparison)
        elif (tracking.get("status") in {None, "", "unknown", "unpaid_order"}
              or not order_proven_unrelated(order, summary, provider="oda")):
            raise HouseholdError("An excluded order can no longer be ruled out. Reconcile before review.")
        orders[identity] = row
    return orders


def _read_payment(app, pending, deadline):
    statuses = []
    app._resolve_original_vipps_order(pending, deadline, observe_status=statuses.append)
    if evidence.pay_order_id(pending):
        raise HouseholdError("A payment order number is now available. Reconcile the original checkout.")
    observation = app._observe_vipps_request(pending, pending, deadline)
    if pending["vipps_request_status"] == "expired" and (
            observation.get("status") == "sent" or "SUBMITTED" in statuses):
        app._restore_active_request(pending, pending)
    proof = native_proof(app.browser, pending, observation, deadline)
    if (not proof or proof != pending["closure_history"]["payment"]
            or any(s != proof["terminal_status"] for s in statuses)):
        raise HouseholdError("Payment evidence changed or is unavailable. Reconcile without submitting again.")
    return proof


def handle(app, deadline, request):
    closing = request["action"] == "close_unattributed"
    fields = {"operation", "action", "confirmation_id"}
    if closing:
        fields.update({"expected_checkout_digest", "closure_review_digest", "owner_authorization"})
    if set(request) != fields or not app.managed_recovery or app.provider != "oda" or app.browser is None:
        raise HouseholdError("Unattributed closure requires only its exact managed Oda arguments")
    checkout_retirement.validate_request(request)
    token = request["confirmation_id"]
    with app._browser_operation(deadline):
        state = app.store.read()
        receipt = state.get("protected_results", {}).get(token)
        if receipt and closing and receipt.get("closure_request_digest") == _digest(request):
            return app._read_protected_result(state, token, "checkout")
        journal, before = _journal(state, token)
        if closing and request["expected_checkout_digest"] != journal:
            raise HouseholdError("The checkout changed. Review it again before closure.")
        pending = state["pending_checkout"]
        orders = _read_orders(app, pending, before, deadline)
        observed = {"orders": orders, **_read_payment(app, pending, deadline)}
        fingerprint = _digest({"journal": journal, "observations": observed})
        candidates = [{"order_number": identity, "tracking_status": "delivered",
                       "delivery_date": row["order"].get("deliveryDate"),
                       "total_ore": row["comparison"]["observed_total_ore"]}
                      for identity, row in orders.items() if row["candidate"]]
        result = {"confirmed": False, "retry_allowed": False, "confirmation_id": token,
                  "payment_outcome": "unknown", "candidate_count": len(candidates),
                  "excluded_count": len(orders) - len(candidates)}
        if not closing:
            if _journal(app.store.read(), token)[0] != journal:
                raise HouseholdError("The checkout changed during review")
            return {**result, "closure_available": True, "candidates": candidates,
                    "expected_checkout_digest": journal, "closure_review_digest": fingerprint,
                    "next": "Show the owner the possible orders. Only their explicit instruction can close "
                            "this local checkout without choosing an order. Do not buy it again."}
        if request["closure_review_digest"] != fingerprint:
            raise HouseholdError("The observed evidence changed. Review it again before closure.")
        result.update(closed_unattributed=True, status="closed_unattributed",
                      next="The owner closed this local attempt without identifying an order. "
                           "Payment is unknown. Do not retry or buy this basket again.")
        with app.store.locked() as current:
            if _journal(current, token)[0] != journal:
                raise HouseholdError("The checkout changed during closure")
            app._store_protected_result(current, token, "checkout", result)
            current["protected_results"][token].update(
                unattributed_attempt=deepcopy(pending), closure_evidence=observed,
                owner_authorization=deepcopy(request["owner_authorization"]),
                expected_checkout_digest=journal, closure_review_digest=fingerprint,
                closure_request_digest=_digest(request))
            current["pending_checkout"] = None
        return result

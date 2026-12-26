"""Owner review of a changed MENY receipt. This module cannot submit an order."""
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
import hashlib

from checkout_retirement import validate_request
from core import HouseholdError, money_cents, require_managed_recovery_reader
from service_common import (canonical, _meny_delivery_signature, _meny_lines,
                            meny_checkout_duplicate_risk, meny_order_matches_checkout,
                            require_provider_identity, safe_order_id)


def _digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _journal(state, token):
    pending = state.get("pending_checkout")
    record = state.get("protected_results", {}).get(token)
    if (any(state.get(key) for key in ("pending_cancellation", "order_change", "pending_cart_change",
                                      "pending_delivery_selection"))
            or pending and pending.get("confirmation_id") != token and pending.get("status") != "awaiting_confirmation"):
        raise HouseholdError("Finish the other pending operation before reviewing this MENY order")
    if record:
        attempt = record.get("meny_attempt")
        if (record.get("kind") != "checkout" or not isinstance(attempt, Mapping)
                or attempt.get("interactive") is not True or attempt.get("replacement_id")
                or attempt.get("matching_order_ids") or attempt.get("owner_resolution")):
            raise HouseholdError("This MENY attempt cannot be resolved from a changed receipt")
        return attempt, record, _digest([record, pending])
    if (not pending or pending.get("confirmation_id") != token
            or pending.get("status") not in {"uncertain", "awaiting_user_payment"}
            or any(pending.get(key) for key in ("scheduler_context", "automatic_checkout", "occurrence",
                                               "order_change", "recovery"))):
        raise HouseholdError("Use the original interactive MENY confirmation")
    return pending, None, _digest(pending)


def _observe(app, attempt, released, order_id, deadline):
    try:
        expiry = datetime.fromisoformat(attempt.get("payment_expires_at"))
    except (ValueError, TypeError):
        expiry = None
    if not expiry or not expiry.tzinfo or app._now() < expiry:
        raise HouseholdError("MENY review requires an elapsed payment deadline")
    prefix = "" if released else "meny_"
    captured = attempt.get("meny_confirmation_order_id")
    candidates = set(attempt.get(prefix + "possible_order_ids", [])) | set(attempt.get(prefix + "checking_order_ids", []))
    if captured:
        candidates.add(captured)
    if candidates != {order_id}:
        raise HouseholdError("Review requires exactly one retained possible MENY order")
    summary = attempt["summary"]
    if released:
        summary = {**summary, "delivery": {"display": attempt["delivery_display"]}}
    total = money_cents(summary.get("total"))
    if not total or app.browser.checkout_payment_handoff(total, deadline=deadline):
        raise HouseholdError("Reconcile the active MENY payment handoff first")
    receipt = app.browser.checkout_confirmation_order_id(deadline=deadline)
    hint_reader = getattr(app.browser, "checkout_order_detail_hint", None)
    hint = hint_reader(deadline=deadline) if not receipt and callable(hint_reader) else None
    if receipt and receipt != captured or hint and hint != order_id:
        # Normal reconciliation records a newly open receipt before navigation.
        raise HouseholdError("Reconcile the newly visible MENY receipt before reviewing this order")
    before = set(attempt["before_ids"]) if released else app._meny_order_ids(attempt["orders_before"])
    orders = app.provider_client.call("get_orders", {"page": 1, "size": 20}, deadline=deadline)
    new_ids = app._meny_order_ids(orders) - before
    if order_id in before or new_ids - {order_id}:
        raise HouseholdError("Additional MENY order evidence requires reconciliation")
    order = app.provider_client.call("get_order", {"order_number": order_id}, deadline=deadline)
    tracking = app.provider_client.call("order_tracking", {"order_number": order_id}, deadline=deadline)
    require_provider_identity(order, order_id)
    require_provider_identity(tracking, order_id, tracking=True)
    if ("merchant_created_at" in order
            and app._meny_order_created_during_checkout(order, attempt) is not True):
        raise HouseholdError("The MENY creation time cannot be reconciled with this checkout")
    lines = _meny_lines(order.get("products"))
    if (order.get("status") not in {"confirmed", "delivered"} or tracking.get("status") != order["status"]
            or order.get("merchant_deleted") or not money_cents(order.get("grossAmount"))
            or order.get("currency", "NOK") != "NOK"
            or not lines or type(order.get("productQuantityCount")) is not int
            or sum(lines.values()) != order["productQuantityCount"]
            or not _meny_delivery_signature(order.get("deliverySlotDisplay"))
            or meny_checkout_duplicate_risk(order, summary) != "possible"
            or meny_order_matches_checkout(order, summary)):
        raise HouseholdError("Reconcile the original MENY receipt. Only a complete changed order can be reviewed")
    observed = {"order": order, "tracking": tracking, "visible": order_id in new_ids}
    review = {"original_total_ore": total, "observed_total_ore": money_cents(order["grossAmount"]),
              "original_items": summary["order_lines"], "observed_items": order["products"],
              "original_window": summary["delivery"]["display"], "observed_window": order["deliverySlotDisplay"],
              "tracking_status": order["status"], "allowed_relations": ["this_purchase"] if captured else
              ["this_purchase", "another_order"]}
    return observed, review


def handle(app, deadline, request):
    validate_request(request)
    if app.provider != "meny" or not app.managed_recovery or app.browser is None:
        raise HouseholdError("Order review requires managed MENY checkout")
    token, order_id = request["confirmation_id"], safe_order_id(request.get("order_id"))
    resolving = request["action"] == "resolve_meny_order"
    relation = request.get("meny_order_relation")
    if resolving and (relation not in ("this_purchase", "another_order") or not request.get("retirement_review_digest")):
        raise HouseholdError("Specify how the owner identified the reviewed MENY order")
    with app._browser_operation(deadline):
        state = app.store.read()
        prior = state.get("protected_results", {}).get(token, {})
        disposition = (prior.get("meny_attempt") or {}).get("owner_resolution")
        if disposition:
            if resolving and disposition["request_digest"] == _digest(_decision(request)):
                return app._read_protected_result(state, token, "checkout")
            raise HouseholdError("This MENY confirmation has already been resolved")
        attempt, record, digest = _journal(state, token)
        if resolving and digest != request["expected_checkout_digest"]:
            raise HouseholdError("The MENY checkout changed since review")
        observed, review = _observe(app, attempt, bool(record), order_id, deadline)
        fingerprint = _digest([digest, order_id, observed])
        result = {"confirmed": False, "payment_outcome": "unknown", "retry_allowed": False,
                  "confirmation_id": token, "order_id": order_id}
        if not resolving:
            if _journal(app.store.read(), token)[2] != digest:
                raise HouseholdError("The MENY checkout changed during review")
            return {**result, **review, "expected_checkout_digest": digest, "retirement_review_digest": fingerprint,
                    "next": "Show the changed receipt. Ask the owner which allowed relation applies before resolving it. Do not retry."}
        if relation not in review["allowed_relations"] or fingerprint != request["retirement_review_digest"]:
            raise HouseholdError("Review the current MENY order and its relationship again")
        same = relation == "this_purchase"
        result.update(meny_order_relation=relation, resolved_locally=True, fresh_review_required=not same,
                      next="The owner identified this purchase. Do not order it again. Payment remains unknown." if same else
                      "The owner identified a different order. Any replacement needs fresh review and explicit retry approval.")
        with app.store.locked() as current:
            if _journal(current, token)[2] != digest:
                raise HouseholdError("The MENY checkout changed during review")
            require_managed_recovery_reader(current)
            if not record:
                app._meny_release_review(current, attempt, "owner_review")
                current["pending_checkout"] = None
            protected = current["protected_results"][token]
            retained = protected["meny_attempt"]
            retained.pop("checking_order_ids", None)
            retained["possible_order_ids"] = [order_id] if same else []
            retained["owner_resolution"] = {"request_digest": _digest(_decision(request)),
                "owner_authorization": deepcopy(request["owner_authorization"]), "relation": relation,
                "observation": observed, "journal": deepcopy(attempt), "reviewed_at": app._now().isoformat()}
            protected["result"] = result
            for bound in current.get("protected_requests", {}).values():
                if bound.get("kind") == "checkout" and bound.get("confirmation_id") == token:
                    bound["result"] = deepcopy(result)
        return result


def _decision(request):
    return {key: request[key] for key in ("confirmation_id", "order_id", "expected_checkout_digest",
                                          "retirement_review_digest", "owner_authorization", "meny_order_relation")}

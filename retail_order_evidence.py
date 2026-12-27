"""Evidence for attributing an Oda or Mathem order to a new checkout."""
from collections.abc import Mapping
import hashlib

from core import HouseholdError, money_cents
from service_common import (order_delivery_matches_checkout, order_history_consistent, order_matches_checkout,
                            order_proven_unrelated, require_provider_identity, safe_order_id)


def listed_ids(value, *, require_complete=True):
    rows = value.get("orders") if isinstance(value, Mapping) else None
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        raise HouseholdError("An exact merchant order list and retained baseline are required")
    if require_complete and any(value.get(key) for key in ("hasMore", "has_more", "hasNext", "nextPage")):
        raise HouseholdError("Incomplete merchant history cannot prove a unique new order")
    ids = set()
    for row in rows:
        raw = row.get("orderNumber") or row.get("order_number") or row.get("id")
        if type(raw) not in (str, int) or any(
                type(row[name]) not in (str, int) for name in ("orderNumber", "order_number")
                if row.get(name) is not None):
            raise HouseholdError("Invalid merchant order identity")
        identity = safe_order_id(str(raw))
        require_provider_identity(row, identity)
        if identity in ids:
            raise HouseholdError("Duplicate merchant order in checkout evidence")
        ids.add(identity)
    return ids


def prior_ids(state, pending):
    """Merchant history can omit a receipt already seen by this household."""
    ids = set(state.get("order_snapshots", {}))
    for record in state.get("protected_results", {}).values():
        if not isinstance(record, Mapping):
            continue
        result = record.get("result")
        if not isinstance(result, Mapping):
            continue
        if record.get("kind") == "checkout":
            if not any(result.get(field) is True for field in
                       ("confirmed", "retired_locally", "abandoned_unpaid", "cancelled")):
                continue
        elif record.get("kind") == "cancellation":
            if (result.get("status") == "not_dispatched" and result.get("checkout_confirmation_id")
                    and result.get("original_confirmation_id", result["checkout_confirmation_id"])
                    == pending.get("confirmation_id")):
                continue
        else:
            continue
        for key in (record.get("target_id"), result.get("order_id")):
            if isinstance(key, str) and key:
                ids.add(key)
    return ids


def pay_order_id(pending):
    context = pending.get("vipps_request_context")
    if isinstance(context, Mapping) and "pay_response_order_id" in context:
        order_id = safe_order_id(context["pay_response_order_id"])
        if (context.get("order_id") is not None or pending.get("order_change")
                or (pending.get("checkout_payment") or {}).get("method") != "vipps"
                or pending.get("unpaid_order_id") not in (None, order_id)
                or (pending.get("recovery") or {}).get("order_id") not in (None, order_id)
                or (pending.get("payment_failure") or {}).get("order_id") not in (None, order_id)):
            raise HouseholdError("The retained order conflicts with the Oda payment response")
        return order_id
    return None


def outstanding(pending):
    identities = pending.get("retail_candidate_ids", [])
    if not isinstance(identities, list):
        raise HouseholdError("Invalid saved merchant candidates")
    return {safe_order_id(identity) for identity in identities}


def conflicts(pending, order_id):
    return (pending.get("candidate_binding_ambiguous") or bool(outstanding(pending) - {order_id})
            or pay_order_id(pending) not in (None, order_id))


def inferred_identity(pending):
    """An earlier unpaid match constrains attribution but cannot exclude new competitors."""
    return (bool(pending.get("unpaid_order_id"))
            and (pending.get("unpaid_order_id") in outstanding(pending)
                 or pending.get("unpaid_order_binding_source") == "oda_reconciled_exact_order")
            and pay_order_id(pending) is None and not pending.get("payment_failure")
            and (not pending.get("recovery") or pending["recovery"].get("status") == "awaiting_confirmation"))


def listed_order(history, order_id):
    return next((row for row in history["orders"]
                 if str(row.get("orderNumber") or row.get("order_number") or row.get("id")) == order_id), {})


def verify_pair(order, tracking, order_id, pending, listed=None):
    """Reject contradictory observations. Only detail can establish a complete receipt."""
    require_provider_identity(order, order_id)
    require_provider_identity(tracking, order_id, tracking=True)
    cancelled = {"cancelled", "canceled"}
    status = str(tracking.get("status")).casefold()
    digest = (pending.get("browser_review") or {}).get("account_reference_digest")
    for evidence in (order, listed or {}):
        reported = str(evidence.get("status")).casefold()
        if (status == "unpaid_order" and reported in {
                "paid", "paid_and_modifiable", "paid_and_not_modifiable", "picking", "shipped", "delivered"}
                or reported in cancelled and status not in cancelled
                or reported == "unpaid_order" and status not in cancelled | {"unpaid_order"}):
            raise HouseholdError("Merchant order status conflicts with tracking")
        if digest:
            ids = [evidence[k] for k in ("deliveryAddressId", "delivery_address_id", "addressId", "address_id")
                   if k in evidence]
            for key in ("deliveryAddress", "delivery_address"):
                address = evidence.get(key)
                if isinstance(address, Mapping) and "id" in address:
                    ids.append(address["id"])
            if any(type(key) not in (str, int) or hashlib.sha256(str(key).encode()).hexdigest() != digest
                   for key in ids):
                raise HouseholdError("Merchant order address differs from the reviewed account")
    if not listed:
        return
    if ("grossAmount" in listed and money_cents(listed["grossAmount"]) != money_cents(order.get("grossAmount"))
            or "currency" in listed and listed["currency"] != order.get("currency")):
        raise HouseholdError("Merchant history and order totals disagree")
    provider = "mathem" if order.get("currency") == "SEK" else "oda"
    if not order_history_consistent(listed, order, provider):
        raise HouseholdError("Merchant history and order details disagree")
    if any(key.startswith(("delivery", "slot_")) for key in listed):
        summary = pending["summary"]
        addressed = {"deliveryAddress": (summary.get("delivery") or {}).get("address"), **order}
        if (order_delivery_matches_checkout(addressed, summary, provider=provider)
                and not order_delivery_matches_checkout({**addressed, **listed}, summary, provider=provider)):
            raise HouseholdError("Merchant history contradicts the reviewed delivery")


def inspect_candidates(client, pending, provider, history, visible, remembered, deadline):
    """Only positive evidence can clear a competitor, never a missing detail or list row."""
    matches = {}
    unresolved = remembered - visible
    summary = pending["summary"]
    for identity in sorted(visible):
        try:
            request = {"order_number": identity}
            order = client.call("get_order", request, deadline=deadline)
            tracking = client.call("order_tracking", request, deadline=deadline)
            verify_pair(order, tracking, identity, pending, listed_order(history, identity))
        except HouseholdError:
            unresolved.add(identity)
            continue
        addressed = order if "deliveryAddress" in order or "delivery_address" in order else {
            **order, "deliveryAddress": (summary.get("delivery") or {}).get("address")}
        if order_matches_checkout(addressed, summary, provider=provider):
            matches[identity] = (order, tracking)
        elif not order_proven_unrelated(order, summary, provider=provider):
            unresolved.add(identity)
    return matches, unresolved

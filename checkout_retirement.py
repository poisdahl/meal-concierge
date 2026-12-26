"""Review a delivered Oda receipt for local disposition. No dispatch or payment authority."""
from collections.abc import Mapping
import hashlib
import re

from core import HouseholdError, cart_contents, money_cents
from service_common import canonical, order_delivery_matches_checkout, require_provider_identity, safe_order_id


def validate_request(request):
    confirmation = request.get("confirmation_id")
    if (not isinstance(confirmation, str) or not confirmation or request.get("scheduler")
            or request.get("occurrence") or request.get("idempotency_key")):
        raise HouseholdError("Local retirement needs an exact interactive checkout confirmation")
    if request["action"] == "review_retirement":
        return
    authorization = request.get("owner_authorization")
    digest = request.get("expected_checkout_digest")
    review = request.get("retirement_review_digest")
    if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or review is not None and (not isinstance(review, str) or not re.fullmatch(r"[0-9a-f]{64}", review))
            or not isinstance(authorization, Mapping)
            or set(authorization) != {"source", "reference", "instruction"}
            or authorization.get("source") != "explicit_owner_instruction"
            or any(not isinstance(authorization.get(key), str)
                   or not authorization[key].strip() or len(authorization[key]) > limit
                   for key, limit in (("reference", 200), ("instruction", 2000)))):
        raise HouseholdError("Local retirement requires the exact confirmation, journal digest and explicit owner instruction provenance")


def prior_receipts(state, pending):
    """Only protected receipts linked to this original confirmation share its disposition."""
    return {token: record for token, record in state.get("protected_results", {}).items()
            if isinstance(record, Mapping) and record.get("kind") == "checkout"
            and isinstance(record.get("result"), Mapping)
            and record["result"].get("original_confirmation_id") == pending["confirmation_id"]}


def restored_dispatch(pending, token, receipts):
    """Discard can restore the exact dispatched child archived by a replacement preview."""
    child = pending.get("recovery")
    archive = receipts.get(token, {}).get("failed_attempt")
    if (not isinstance(archive, Mapping) or not isinstance(child, Mapping)
            or child.get("confirmation_id") != token or child.get("status") == "awaiting_confirmation"
            or child != {key: value for key, value in archive.items() if key != "restore_recovery"}):
        return False
    return any(receipt["result"].get("status") == "review_discarded"
               and receipt["result"].get("active_confirmation_id") == token
               for receipt in receipts.values())


def retained_order(pending, requested, receipts):
    """Previews and switches can hide earlier dispatches. Check the whole retained chain."""
    retained = [pending]
    for token, receipt in receipts.items():
        result, previous = receipt["result"], receipt.get("failed_attempt")
        if (result.get("status") == "review_discarded" and result.get("confirmed") is False
                and result.get("confirmation_id") == token and previous is None
                and receipt.get("target_id") is None and result.get("order_id") is None):
            continue
        if (not isinstance(previous, Mapping) or previous.get("confirmation_id") != token
                or result.get("confirmation_id") != token or result.get("confirmed") is not False
                or not receipt.get("target_id") or result.get("order_id") != receipt["target_id"]
                or previous.get("order_id") != receipt["target_id"]):
            raise HouseholdError("Inconsistent archived payment identity")
        retained.append(previous)
    while retained:
        attempt = retained.pop()
        if not isinstance(attempt, Mapping):
            raise HouseholdError("Invalid retained checkout evidence")
        ids = [attempt.get("unpaid_order_id"), attempt.get("order_id")]
        retained.extend(attempt[key] for key in (
            "recovery", "restore_recovery", "closed_source", "vipps_request_context", "authentication_context",
            "payment_failure", "browser_review", "payment_abort", "payment_switch", "closure"
        ) if attempt.get(key) is not None)
        for identity in ids:
            if identity is None:
                continue
            if requested is not None and requested != identity:
                raise HouseholdError("The retirement order differs from a retained payment identity")
            requested = safe_order_id(identity)
    return requested


def disposed(state, order_id):
    for record in state.get("protected_results", {}).values():
        if not isinstance(record, Mapping) or record.get("kind") not in {"checkout", "cancellation"}:
            continue
        result = record.get("result")
        if (isinstance(result, Mapping) and order_id in (record.get("target_id"), result.get("order_id"))
                and any(result.get(key) is True for key in ("confirmed", "cancelled", "retired_locally", "abandoned_unpaid"))):
            return True
    return False


def listed_ids(value):
    rows = value.get("orders") if isinstance(value, Mapping) else None
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        raise HouseholdError("Retirement requires an exact merchant order list and retained baseline")
    if any(value.get(key) for key in ("hasMore", "has_more", "hasNext", "nextPage")):
        raise HouseholdError("Incomplete merchant history cannot prove a unique retirement order")
    ids = set()
    for row in rows:
        identity = safe_order_id(str(row.get("orderNumber") or row.get("order_number") or row.get("id") or ""))
        require_provider_identity(row, identity)
        if identity in ids:
            raise HouseholdError("Duplicate merchant order in retirement evidence")
        ids.add(identity)
    return ids


def _goods(items, source):
    counts = {key: source[key] for key in ("productQuantityCount", "count") if source.get(key) is not None}
    lines = cart_contents({"items": items, **counts}, require_quantities=True)["items"]
    result = {}
    for raw, line in zip(items, lines, strict=True):
        key = line["product_id"]
        product = raw.get("product") if isinstance(raw.get("product"), Mapping) else raw
        identifiers = [product.get("id"), product.get("product_id"), raw.get("product_id")]
        if (not key.strip() or key in result
                or any(type(value) not in (str, int) or str(value) != key for value in identifiers if value is not None)):
            raise HouseholdError("Retirement requires unique merchant product identities")
        result[key] = line
    if not result:
        raise HouseholdError("Retirement requires a complete list of goods")
    return result


def compare(summary, order, binding):
    original = money_cents(summary.get("total"))
    observed = money_cents(order.get("grossAmount"))
    if not original or not observed:
        raise HouseholdError("Retirement requires both original and observed order totals")
    addressed = order if "deliveryAddress" in order or "delivery_address" in order else {
        **order, "deliveryAddress": binding["receipt_address"]}
    if (order.get("currency") != "NOK"
            or not order_delivery_matches_checkout(addressed, summary, provider="oda")):
        raise HouseholdError("The retirement order currency, delivery or address differs from the checkout")
    if "status" in order and str(order["status"]).casefold() != "delivered":
        raise HouseholdError("Merchant detail does not corroborate delivered tracking")
    for key in ("deliveryAddressId", "delivery_address_id", "addressId", "address_id"):
        if key in order and (type(order[key]) not in (str, int)
                             or hashlib.sha256(str(order[key]).encode()).hexdigest() != binding["account_reference_digest"]):
            raise HouseholdError("The retirement order account differs from the checkout")
    for key in ("deliverySlotId", "delivery_slot_id"):
        if key in order and str(order[key]) != str(summary["delivery"]["slot"]["provider_slot_id"]):
            raise HouseholdError("The retirement order slot differs from the checkout")
    before, after = _goods(summary.get("items"), summary), _goods(order.get("products"), order)
    changes = []
    prices = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if not old or not new or old["quantity"] != new["quantity"] or old["name"] != new["name"]:
            changes.append({"product_id": key, "original": old, "delivered": new})
        elif old["price"] != new["price"]:
            prices.append({"product_id": key, "original": old["price"], "delivered": new["price"]})
    return {"original_total_ore": original, "observed_total_ore": observed,
            "difference_ore": observed - original, "goods_changes": changes, "line_price_observations": prices}


def review_digest(journal_digest, order, binding, comparison, receipts):
    # Bind the visible changes and the whole delivered basket, including unchanged
    # lines. Exclude volatile observation times, payment tabs and unrelated orders.
    scope = {"journal": journal_digest, "provider": "oda", "tracking": "delivered",
             "order": order, "binding": binding, "comparison": comparison, "receipts": receipts}
    return hashlib.sha256(canonical(scope).encode()).hexdigest()

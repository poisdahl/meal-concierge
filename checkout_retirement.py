"""Review a delivered Oda receipt for local disposition. No dispatch or payment authority."""
from collections.abc import Mapping
import hashlib
import re

from core import HouseholdError, cart_contents, money_cents
from service_common import UNRESOLVED_CHECKOUT_STATUSES, canonical, order_delivery_matches_checkout, safe_order_id


def validate_request(request):
    confirmation = request.get("confirmation_id")
    if (not isinstance(confirmation, str) or not confirmation or request.get("scheduler")
            or request.get("occurrence") or request.get("idempotency_key")):
        raise HouseholdError("Local retirement needs an exact interactive checkout confirmation")
    if request["action"] in {"review_retirement", "review_meny_order", "review_unattributed_closure"}:
        return
    authorization = request.get("owner_authorization")
    digest = request.get("expected_checkout_digest")
    closure = request["action"] == "close_unattributed"
    review = request.get("closure_review_digest" if closure else "retirement_review_digest")
    if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or (closure or review is not None) and (not isinstance(review, str) or not re.fullmatch(r"[0-9a-f]{64}", review))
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


def discarded_preview(token, receipt):
    result = receipt["result"]
    return (result.get("status") == "review_discarded" and result.get("confirmed") is False
            and result.get("confirmation_id") == token and receipt.get("failed_attempt") is None
            and receipt.get("target_id") is None and result.get("order_id") is None)


def restored_dispatch(pending, token, receipts):
    """A discarded preview can restore an attempt with an older supersession receipt."""
    child = pending.get("recovery") or {}
    order_id = pending.get("unpaid_order_id")
    if (not order_id or pending.get("order_change") or pending.get("automatic_checkout")
            or pending.get("status") not in UNRESOLVED_CHECKOUT_STATUSES
            or child.get("status") not in UNRESOLVED_CHECKOUT_STATUSES
            or child.get("confirmation_id") != token or child.get("order_id") != order_id):
        return False
    record = receipts.get(token) or {}
    result = record.get("result") or {}
    archived = record.get("failed_attempt")
    if (not isinstance(archived, Mapping) or result.get("confirmed") is not False
            or result.get("confirmation_id") != token or result.get("order_id") != order_id
            or record.get("target_id") != order_id):
        return False
    # A previous reconciliation may already have observed expiry or failure.
    # The payment target, frozen review, and dispatch must still match.
    observed = {"vipps_request_status", "vipps_expiry_gateway_digest", "payment_failure",
                "owner_vipps_approval_completed_at", "authentication_unresolved"}
    original = {k: v for k, v in archived.items() if k != "restore_recovery" and k not in observed}
    return (original == {k: v for k, v in child.items() if k not in observed}
            and retained_order(pending, order_id, receipts) == order_id
            and any(discarded_preview(key, receipt)
                    and receipt["result"].get("active_confirmation_id") == token
                    for key, receipt in receipts.items()))


def retained_order(pending, requested, receipts):
    """Previews and switches can hide earlier dispatches. Check the whole retained chain."""
    retained = [pending]
    for token, receipt in receipts.items():
        result, previous = receipt["result"], receipt.get("failed_attempt")
        if discarded_preview(token, receipt):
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
        ids = [attempt.get("unpaid_order_id"), attempt.get("order_id"), attempt.get("pay_response_order_id")]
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


def _receipt_goods(order):
    """Keep signed Oda credits visible even if the net goods equal the checkout."""
    items = order.get("products")
    if not isinstance(items, list):
        raise HouseholdError("Retirement requires a complete list of goods")
    signed = any(isinstance(row, Mapping) and str(row.get(key)).lstrip().startswith("-")
                 for row in items for key in ("quantity", "totalGrossAmount", "price"))
    if not signed:
        for item in items:
            if isinstance(item, Mapping) and any(
                key in item and (type(item[key]) is not int or item[key] != item.get("quantity"))
                for key in ("uncreditedQuantity", "uncredited_quantity")
            ):
                raise HouseholdError("An Oda quantity adjustment requires matching signed credit rows")
        return _goods(items, order), {}

    # Use the same strict signed product and amount contract as the hosted
    # Oda order reader. This never changes what a cart or checkout accepts.
    from hosted_oda import order_ledger, product_line

    try:
        ledger = order_ledger([product_line(item, signed=True) for item in items])
        if not ledger.credits:
            raise ValueError("No signed Oda credit")
    except ValueError as exc:
        raise HouseholdError("Retirement requires exact Oda purchases and matching signed credits") from exc
    for item in items:
        pid = item["product"]["id"]
        for source in (item, item["product"]):
            for key in ("product_id", "productId"):
                if key in source and (type(source[key]) not in (str, int) or str(source[key]) != str(pid)):
                    raise HouseholdError("Retirement requires unique merchant product identities")
        for key in ("uncreditedQuantity", "uncredited_quantity"):
            if key in item and (item["quantity"] < 0 or type(item[key]) is not int
                                or item[key] != ledger.goods[pid]["quantity"]):
                raise HouseholdError("The Oda effective quantity conflicts with the signed receipt")
    units = sum(line["quantity"] for line in ledger.goods.values())
    for key in ("productQuantityCount", "count"):
        if key in order and (type(order[key]) is not int or order[key] != units):
            raise HouseholdError("The Oda order count conflicts with the signed receipt")
    after = _goods([item for item in items if item["quantity"] > 0], {})
    credited = {}
    for pid, _, count, amount in ledger.credits:
        net = ledger.goods[pid]
        balance = net["amount_ore"]
        details = credited.setdefault(str(pid), {"purchased": ledger.purchases[pid], "credits": [],
                                                  "net_amount_ore": balance, "quantity_scope": "signed_receipt"})
        details["credits"].append({"quantity": -count, "amount_ore": -amount})
        if net["quantity"]:
            after[str(pid)].update(quantity=net["quantity"], price=f"{balance // 100}.{balance % 100:02d}")
        else:
            after.pop(str(pid), None)
    return after, credited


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
    before = _goods(summary.get("items"), summary)
    after, credited = _receipt_goods(order)
    changes = []
    prices = []
    for key in sorted(before.keys() | after.keys() | credited.keys()):
        old, new = before.get(key), after.get(key)
        # Every credit requires a previously verified order, including a
        # fully offset extra purchase that no longer appears in the net goods.
        if key in credited or not old or not new or old["quantity"] != new["quantity"] or old["name"] != new["name"]:
            changes.append({"product_id": key, "original": old, "delivered": new, **credited.get(key, {})})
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


def retired_menu_order_id(state, menu):
    """Find the receipt linked to a locally closed menu without asserting payment."""
    menu_id = menu.get("menu_id") if isinstance(menu, Mapping) else None
    if not menu_id or state.get("provider") not in {"oda", "meny"}:
        return None
    for record in state.get("protected_results", {}).values():
        if not isinstance(record, Mapping) or record.get("kind") != "checkout":
            continue
        result = record.get("result")
        if state["provider"] == "meny":
            attempt = record.get("meny_attempt") or {}
            if ((attempt.get("owner_resolution") or {}).get("relation") == "this_purchase"
                    and (attempt.get("menu_ref") or {}).get("menu_id") == menu_id
                    and isinstance(result, Mapping) and result.get("resolved_locally") is True):
                return result.get("order_id")
            continue
        attempt = record.get("retired_attempt")
        if (not isinstance(result, Mapping) or result.get("retired_locally") is not True
                or not isinstance(attempt, Mapping) or attempt.get("cart_only") or attempt.get("order_change")):
            continue
        # A new week gets a new menu ID. Editing the draft or binding its
        # calendar changes its revision without changing the purchase intent.
        source = attempt.get("menu_ref") or attempt.get("menu")
        if not isinstance(source, Mapping) or source.get("menu_id") != menu_id:
            continue
        attribution = (attempt.get("summary") or {}).get("menu_attribution")
        if attribution is None:
            # Legacy reviews may contain a saved menu alongside unrelated
            # extras. Require the same frozen cart-plan evidence as checkout.
            plan = attempt.get("cart_plan") or {}
            ref = {key: source.get(key) for key in ("menu_id", "revision", "digest")}
            if not (plan.get("provider") == "oda" and plan.get("menu_ref") == ref
                    and plan.get("required_quantities")):
                continue
        elif attribution != "menu_bound":
            continue
        return result.get("order_id") or record.get("target_id")
    return None


REPEAT_REVIEW = (
    "The basket or a recurring item for the same period matches an earlier delivered order "
    "whose local payment attempt was retired. "
    "Show the prior order IDs, new basket, total and delivery. Only after explicit approval to purchase "
    "again, confirm this exact confirmation_id with repeat_purchase_approved=true."
)


def _basket_quantities(summary):
    quantities = {}
    for row in summary.get("items") or []:
        product, quantity = row.get("product_id"), row.get("quantity")
        if not product or type(quantity) is not int or quantity < 1:
            return {}
        key = str(product)
        quantities[key] = quantities.get(key, 0) + quantity
    return quantities


def _recurring_keys(plan, basket):
    # Substitutions keep the occurrence key but change the product in the cart.
    return {item["fulfillment_key"] for item in (plan or {}).get("recurring_items", [])
            if isinstance(item.get("fulfillment_key"), str) and item["fulfillment_key"]
            and str(item.get("product_id")) in basket}


def _unattributed_attempts(state):
    if state.get("provider") != "oda":
        return
    for record in state.get("protected_results", {}).values():
        if not isinstance(record, Mapping) or record.get("kind") != "checkout":
            continue
        result = record.get("result")
        if not isinstance(result, Mapping) or result.get("closed_unattributed") is not True:
            continue
        attempt = record.get("unattributed_attempt")
        if isinstance(attempt, Mapping) and not attempt.get("order_change"):
            yield attempt


def unattributed_menu(state, menu):
    """A revised or rescheduled draft retains its original menu identity."""
    menu_id = menu.get("menu_id") if isinstance(menu, Mapping) else None
    if not menu_id:
        return False
    for attempt in _unattributed_attempts(state):
        source = attempt.get("menu_ref") or attempt.get("menu")
        if (not attempt.get("cart_only") and isinstance(source, Mapping)
                and source.get("menu_id") == menu_id
                and (attempt.get("summary") or {}).get("menu_attribution") == "menu_bound"):
            return True
    return False


def guard_unattributed_basket(state, summary, cart_plan=None, *, order_change=None):
    """A local closure without an order number cannot authorize a repeat purchase."""
    if state.get("provider") != "oda":
        return
    if order_change:
        if (order_change.get("requested_delivery") or order_change.get("delivery_only")
                or order_change.get("kind") == "reduction"):
            return
        # An addition buys the staged goods, including a cart already present
        # at change_begin. It does not buy the household's saved menu plan.
        cart_plan = None
    proposed = _basket_quantities(summary)
    recurring = _recurring_keys(cart_plan, proposed)
    for attempt in _unattributed_attempts(state):
        original = _basket_quantities(attempt.get("summary") or {})
        if not original or (summary.get("items") and not proposed):
            raise HouseholdError("Cannot verify the basket of an unattributed Oda checkout")
        if proposed == original:
            raise HouseholdError("This basket matches an unattributed Oda checkout. "
                                 "Check the earlier receipts before preparing a different basket.")
        if recurring.intersection(_recurring_keys(attempt.get("cart_plan"), original)):
            raise HouseholdError("This recurring occurrence was included in an unattributed Oda checkout. "
                                 "Review the earlier receipts and leave this occurrence out of the new basket.")


def matching_retired_orders(state, summary, cart_plan=None):
    """Match the whole basket and, for menu plans, the same recurring occurrence."""
    if state.get("provider") != "oda":
        return []
    proposed = _basket_quantities(summary)
    due = _recurring_keys(cart_plan, proposed).difference(state.get("recurring_fulfilled", {}))
    matches, approved, recurring = set(), set(), set()
    for record in state.get("protected_results", {}).values():
        if not isinstance(record, Mapping) or record.get("kind") != "checkout":
            continue
        result = record.get("result") or {}
        if result.get("confirmed") is True:
            approved.update(result.get("repeat_of_retired_order_ids", []))
        if not result.get("retired_locally") or not result.get("order_id"):
            continue
        retired = record.get("retired_attempt") or {}
        original = _basket_quantities(retired.get("summary") or {})
        if not original:
            continue  # Only the parent is guaranteed to have the full basket.
        delivered = original.copy()
        for change in result.get("goods_changes", []):
            if change.get("delivered"):
                delivered[change["product_id"]] = change["delivered"]["quantity"]
            else:
                delivered.pop(change["product_id"], None)
        if proposed and proposed in (original, delivered):
            matches.add(result["order_id"])
        if due and due.intersection(_recurring_keys(retired.get("cart_plan"), original)):
            recurring.add(result["order_id"])
    return sorted((matches - approved) | recurring)

"""Owner review of an interrupted order edit. No merchant mutation or retry."""
from collections.abc import Mapping
from copy import deepcopy
import hashlib
import re
import unicodedata

from core import HouseholdError, require_managed_recovery_reader
from oda_browser import require_order_binding
from service_common import canonical, require_provider_identity, safe_order_id


def _digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _hex(value, size=64):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


def _validate(request, accepting):
    required = {"operation", "action", "order_id", "operation_id"}
    if accepting:
        required.update({"cart_digest", "edit_review_digest", "owner_authorization"})
    if set(request) != required or not _hex(request["operation_id"], 32):
        raise HouseholdError("Use the exact original order and cart operation for this edit review")
    safe_order_id(request["order_id"])
    if not accepting:
        return
    instruction = request["owner_authorization"]
    if (not _hex(request["cart_digest"]) or not _hex(request["edit_review_digest"])
            or not isinstance(instruction, Mapping)
            or set(instruction) != {"source", "reference", "instruction"}
            or instruction.get("source") != "explicit_owner_instruction"
            or any(not isinstance(instruction[k], str) or not instruction[k].strip()
                   or len(instruction[k]) > limit for k, limit in (("reference", 200), ("instruction", 2000)))):
        raise HouseholdError("Accepting the current cart and ending the local edit requires the owner's "
                             "explicit instruction, its reference and both review digests")


def review_action(state):
    """A read-only continuation. In particular, MENY still needs a fresh neutral-mode check."""
    pending = state.get("pending_cart_change") or {}
    change = state.get("order_change") or {}
    token = pending.get("operation_id")
    if (state.get("provider") not in {"oda", "mathem", "meny"}
            or not _hex(token, 32) or not _hex(pending.get("request_digest"))
            or token in state.get("cart_change_receipts", {})
            or any(state.get(k) for k in ("pending_checkout", "pending_cancellation", "pending_delivery_selection"))
            or set(pending) != {"provider", "operation_id", "request_digest", "before", "expected",
                                "order_change", "operations"}
            or pending.get("provider") != state["provider"] or change.get("provider") != state["provider"]
            or change.get("status") != "editing" or not change.get("order_id") or not change.get("started_at")
            or not isinstance(change.get("before"), Mapping)
            or change.get("requested_delivery") or change.get("delivery_only")
            or change.get("kind") not in (None, "full_order" if state["provider"] == "meny" else "addition")
            or canonical(pending.get("order_change")) != canonical(change)
            or not pending["operations"]):
        return None
    return {"operation": "cart", "action": "review_edit_abort", "order_id": change["order_id"],
            "operation_id": token,
            "reason": "The cart write is uncertain. Check whether the owner can end this local edit and "
                      "keep the observed cart. Do not send the change again."}


def _journal(app, state, request):
    action = review_action(state)
    if not action or any(action[k] != request[k] for k in ("operation_id", "order_id")):
        raise HouseholdError("No matching interrupted cart edit is available for review")
    pending = state["pending_cart_change"]
    change = state["order_change"]
    if (not isinstance(pending["operations"], list)
            or any(not isinstance(pending[key], dict) or any(
                type(count) is not int or count < 1 or app._product_id(pid) != pid
                for pid, count in pending[key].items()) for key in ("before", "expected"))):
        raise HouseholdError("The interrupted edit has incomplete quantities")
    for item in pending["operations"]:
        if (not isinstance(item, Mapping) or set(item) != {"productId", "quantity"}
                or type(item["quantity"]) is not int or not item["quantity"]
                or app._product_id(item["productId"]) != str(item["productId"])):
            raise HouseholdError("The interrupted edit has an invalid cart operation")
    if app._quantities_after_operations(pending["before"], pending["operations"]) != pending["expected"]:
        raise HouseholdError("The edit's expected quantities conflict with its original request")
    if app.provider != "meny" and pending["before"] != change.get("expected_cart_quantities"):
        raise HouseholdError("The staged cart does not belong to this edit")
    return pending


def _check_address(source, binding):
    def normalized(value):
        if not isinstance(value, str):
            raise HouseholdError("Invalid address in edit evidence")
        return " ".join(unicodedata.normalize("NFC", value).casefold().split())

    if not isinstance(source, Mapping):
        raise HouseholdError("Missing order or cart observation")
    ids = [source[key] for key in ("deliveryAddressId", "delivery_address_id", "addressId", "address_id")
           if key in source]
    addresses = []
    for key in ("deliveryAddress", "delivery_address"):
        if key not in source:
            continue
        address = source[key]
        if isinstance(address, Mapping):
            if "id" in address:
                ids.append(address["id"])
            addresses.extend(address[field] for field in ("address", "display") if field in address)
            if not {"id", "address", "display"}.intersection(address):
                raise HouseholdError("The observed delivery address is incomplete")
        else:
            addresses.append(address)
    if (any(type(key) not in (str, int) or hashlib.sha256(str(key).encode()).hexdigest()
            != binding["account_reference_digest"] for key in ids)
            or any(normalized(value) != normalized(binding["receipt_address"]) for value in addresses)):
        raise HouseholdError("The observed order or cart belongs to a different address")


def _observe_retail(app, change, deadline):
    identity = change["order_id"]
    binding = require_order_binding(change.get("binding"))
    original = change["before"]
    require_provider_identity(original.get("order"), identity)
    require_provider_identity(original.get("tracking"), identity, tracking=True)
    if original["tracking"].get("status") != "paid_and_modifiable":
        raise HouseholdError("The original order was not verified for editing")
    current = app._orders({"action": "get", "order_id": identity, "_deadline": deadline})
    order, tracking = current["order"], current["tracking"]
    currency = "NOK" if app.provider == "oda" else "SEK"
    if (not isinstance(tracking.get("status"), str) or tracking["status"].strip().casefold() in {"", "unknown"}
            or order.get("currency") != currency
            or original["order"].get("currency") != currency):
        raise HouseholdError("Check the original order and account before ending this edit")
    # Delivery or expiry of the edit window need not leave the household stuck.
    # Reading this order on the original account gives no authority to edit it.
    current_binding = app.browser.read_order_binding(identity, order, expected_binding=binding, deadline=deadline)
    if canonical(require_order_binding(current_binding)) != canonical(binding):
        raise HouseholdError("The original account binding changed")
    cart = app.provider_client.call("get_cart", {}, deadline=deadline)
    for source in (original["order"], original["tracking"], order, tracking, cart):
        if (not isinstance(source, Mapping) or source.get("provider", app.provider) != app.provider
                or source.get("currency", currency) != currency or source.get("signed_in", True) is not True
                or source.get("authenticated", True) is not True):
            raise HouseholdError("The order or cart observation conflicts with the configured store")
        _check_address(source, binding)
    return cart, order, tracking


def _review_quantities(app, cart):
    quantities, names = app._owner_cart_lines(cart)
    if "items" in cart and "groups" in cart:
        # Do not let one representation hide the contents of the other.
        flat = {key: value for key, value in cart.items() if key != "groups"}
        if not isinstance(cart["groups"], list) or app._owner_cart_lines(flat) != (quantities, names):
            raise HouseholdError("The cart groups and item list disagree")
    for group in [cart, *(cart.get("groups") or [])]:
        for row in group.get("items", []):
            product = row.get("product") if isinstance(row.get("product"), Mapping) else row
            # A nested product can have a different ID from the *line* ID.
            ids = [product["id"]] if "id" in product else []
            ids.extend(source[key] for source in (row, product) for key in ("product_id", "productId")
                       if key in source)
            if len({app._product_id(value) for value in ids}) != 1:
                raise HouseholdError("Conflicting cart product identifiers")
    return quantities


def handle(app, request, deadline):
    accepting = request["action"] == "accept_edit_abort"
    _validate(request, accepting)
    if (not app.managed_recovery or not app.allow_observed_cart_recovery or app.browser is None
            or callable(getattr(app.provider_client, "validate_cart_reconciliation", None))):
        raise HouseholdError("Local edit abandonment requires a managed store and its original browser")
    token = request["operation_id"]
    with app._browser_operation(deadline, allow_pending_cart=True):
        state = app.store.read()
        prior = state.get("cart_change_receipts", {}).get(token)
        if prior and accepting and prior.get("edit_acceptance_digest") == _digest(request):
            return {**deepcopy(prior["result"]), "idempotent": True}
        pending = _journal(app, state, request)
        saved = canonical(pending)
        change = pending["order_change"]
        if app.provider == "meny":
            from meny_edit_observation import observe
            cart, order, tracking = observe(app, change, deadline)
        else:
            cart, order, tracking = _observe_retail(app, change, deadline)
        quantities = _review_quantities(app, cart)
        cart_digest = app._cart_digest(quantities)
        evidence = {"cart": cart, "order": order, "tracking": tracking}
        review_digest = _digest({"operation": pending, "evidence": evidence})
        result = {"operation_id": token, "order_id": change["order_id"], "tracking_status": tracking["status"],
                  "dispatch_outcome": "unknown", "retry_allowed": False, "cart_digest": cart_digest}

        def unchanged(current):
            if canonical(_journal(app, current, request)) != saved:
                raise HouseholdError("The edit changed during observation. Review the exact cart again.")

        if not accepting:
            unchanged(app.store.read())
            return {**result, "edit_abort_available": True, "cart_write_pending": True, "cart": cart,
                    "edit_review_digest": review_digest,
                    "next": "Show the order and every cart item, including an empty cart. The earlier change "
                            "could still arrive. Only if the owner explicitly accepts these contents and wants "
                            "to stop editing this order, use accept_edit_abort with the exact review."}
        if request["cart_digest"] != cart_digest or request["edit_review_digest"] != review_digest:
            raise HouseholdError("The edit, cart or order changed. Show a fresh review before continuing.")
        result.update(status="edit_abandoned", editing_aborted=True, cart_retained=True, cart_write_pending=False,
                      next="The local edit ended and the owner accepted the ordinary cart. The earlier change "
                           "could still arrive. Read the cart again before shopping. Never resend the delta. "
                           "For an authorized minimum quantity use ensure.")
        with app.store.locked() as current:
            unchanged(current)
            require_managed_recovery_reader(current)
            current.setdefault("cart_change_receipts", {})[token] = {
                "status": result["status"], "dispatch_outcome": "unknown", "original_operation": deepcopy(pending),
                "edit_evidence": evidence, "observed_digest": cart_digest, "edit_review_digest": review_digest,
                "owner_authorization": deepcopy(request["owner_authorization"]),
                "edit_acceptance_digest": _digest(request), "result": deepcopy(result),
                "completed_at": app._now().isoformat(),
            }
            current["order_change"] = None
            current.pop("pending_cart_change")
        return result

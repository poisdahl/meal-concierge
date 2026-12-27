"""Read a managed MENY edit after the merchant has returned to its ordinary cart."""
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
import re
import time

from core import HouseholdError, money_cents
from service_common import _meny_lines, require_provider_identity


def _snapshot(value, *, started=None, app=None):
    if (not isinstance(value, Mapping) or value.get("provider", "meny") != "meny"
            or value.get("currency", "NOK") != "NOK"
            or value.get("authenticated", True) is not True or value.get("signed_in", True) is not True
            or value.get("backend_freshness", "verified") != "verified"):
        raise HouseholdError("MENY requires fresh signed-in evidence from the same store")
    result = deepcopy(dict(value))
    # The managed browser waits for a new exact GET. If the transport also
    # provides a retrieval time, validate it before excluding it from the review.
    if "observed_at" in result:
        try:
            observed = datetime.fromisoformat(result.pop("observed_at"))
            if not observed.tzinfo or started is not None and not started <= observed <= app._now():
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise HouseholdError("MENY observation time is stale or unverified") from exc
    return result


def _check_order(order, tracking, order_id, code):
    require_provider_identity(order, order_id)
    require_provider_identity(tracking, order_id, tracking=True)
    for row in (order, tracking):
        if (any(row[key] != order_id for key in ("orderNumber", "order_number", "order_id", "id") if key in row)
                or row.get("code", code) != code or row.get("editing", False) is not False):
            raise HouseholdError("MENY returned a different order or edit")
    lines = _meny_lines(order.get("products"))
    if (order.get("provider") != "meny" or order.get("code") != code or order.get("currency", "NOK") != "NOK"
            or order.get("status") not in ("confirmed", "cancelled", "delivered")
            or tracking.get("status") != order["status"]
            or order.get("merchant_deleted") and order["status"] != "cancelled"
            or not lines or type(order.get("productQuantityCount")) is not int
            or order["productQuantityCount"] != sum(lines.values())
            or not isinstance(order.get("deliverySlotDisplay"), str) or not order["deliverySlotDisplay"].strip()
            or money_cents(order.get("grossAmount")) is None
            or "order_total" in order and money_cents(order["order_total"]) is None):
        raise HouseholdError("MENY order detail or tracking is incomplete or contradictory")


def observe(app, change, deadline):
    """The caller holds browser ownership throughout and separately binds the edit journal."""
    if (app.provider != "meny" or app.browser is not app.provider_client
            or not isinstance(change, Mapping) or change.get("provider") != "meny"
            or change.get("status") != "editing" or change.get("kind") not in (None, "full_order")
            or change.get("delivery_only") or change.get("requested_delivery")
            or not isinstance(change.get("before"), Mapping)):
        raise HouseholdError("A matching managed MENY cart edit is required")
    order_id, code = change.get("order_id"), change.get("code")
    if (not isinstance(order_id, str) or not re.fullmatch(r"[0-9]{1,20}", order_id)
            or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9-]{2,40}", code)):
        raise HouseholdError("The original MENY order or edit code is missing")
    original = _snapshot(change["before"].get("order"))
    _check_order(original, _snapshot(change["before"].get("tracking")), order_id, code)
    if original["status"] != "confirmed":
        raise HouseholdError("The original MENY order was not confirmed")

    def read(tool, arguments):
        if deadline is not None and time.monotonic() >= deadline:
            raise HouseholdError("MENY edit observation deadline reached")
        started = app._now()
        value = app.provider_client.call(tool, arguments, deadline=deadline)
        return _snapshot(value, started=started, app=app)

    def ordinary_cart():
        cart = read("get_cart", {"observe_order_mode": True})
        quantities, _ = app._owner_cart_lines(cart)
        total = money_cents(cart.get("total"))
        if (cart.get("provider") != "meny" or cart.get("editing", False) is not False
                or cart.get("order_id") is not None or cart.get("order_change_code") is not None
                or type(cart.get("count")) is not int or total is None or bool(quantities) != bool(total)):
            raise HouseholdError("MENY did not return a complete ordinary cart")
        return cart

    # Check the existing page before any navigation. A prompt or another
    # checkout must survive for its own recovery. Recheck after the order reads.
    first = ordinary_cart()
    order = read("get_order", {"order_number": order_id})
    tracking = read("order_tracking", {"order_number": order_id})
    _check_order(order, tracking, order_id, code)
    changed = {key for key in original.keys() | order.keys()
               if key not in original or key not in order or original[key] != order[key]}
    if order["status"] in ("delivered", "cancelled"):
        changed -= {"status", "merchant_deleted", "products", "productQuantityCount",
                    "deliverySlotDisplay", "grossAmount", "order_total"}
    if changed:
        raise HouseholdError("The MENY order changed outside this edit")
    neutral = app.browser.verify_order_change(None, None, deadline=deadline)
    if (neutral != {"provider": "meny", "order_id": None, "code": None, "editing": False}
            or neutral["editing"] is not False):
        raise HouseholdError("MENY must leave order-change mode before this edit can be closed")
    cart = ordinary_cart()
    if cart != first:
        raise HouseholdError("The ordinary MENY cart changed during review")
    return cart, order, tracking

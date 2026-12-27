"""One managed delivery reservation at a time. Reconciliation never calls select."""
from collections.abc import Mapping
from datetime import date, datetime
import hashlib
import re
import secrets
import unicodedata
from zoneinfo import ZoneInfo

from core import HouseholdError, delivery_price_display, require_managed_recovery_reader, validate_delivery_slot
from retail_mcp import _retail_timestamp
from service_common import canonical, oda_order_address_identity, UNRESOLVED_CHECKOUT_STATUSES


def _digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _intent(request):
    return {key: request.get(key) for key in ("slot_ref", "address_id", "unattended", "max_total_ore")}


def replay(state, request):
    token = request.get("operation_id")
    if token is None:
        # Older callers lack an intent ID. An identical immediate retry is
        # indistinguishable from a deliberate renewal. Require a new ID for
        # the latter instead of dispatching twice after a lost reply.
        last = state.get("last_delivery_receipt")
        if not last or last["intent_digest"] != _digest(_intent(request)):
            return None
        token = last["operation_id"]
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", token):
        raise HouseholdError("Use a bounded delivery operation_id")
    receipt = state.get("delivery_receipts", {}).get(token)
    if not receipt:
        receipt = state.get("last_delivery_receipt")
    if not receipt or receipt["operation_id"] != token:
        return None
    if request["action"] == "select" and receipt["intent_digest"] != _digest(_intent(request)):
        raise HouseholdError("Delivery operation_id belongs to another selection")
    if request["action"] == "accept_current" and request.get("current_digest") != receipt.get("accepted_digest"):
        raise HouseholdError("Delivery acceptance does not match the original review")
    superseded = (state.get("last_delivery_receipt") or {}).get("operation_id") != token
    return {**receipt["result"], "historical": True, "idempotent": True,
            **({"superseded": True} if superseded else {})}


def _guard(state, claim):
    if (state["provider"] != claim["provider"] or _digest(state.get("order_change")) != claim["change_digest"]
            or state.get("pending_cart_change") or (state.get("pending_cancellation") or {}).get("status") in {"clicking", "uncertain"}
            or (state.get("pending_checkout") or {}).get("status") in UNRESOLVED_CHECKOUT_STATUSES):
        raise HouseholdError("The delivery operation's original order or store context changed")


def claim_selection(state, claim):
    _guard(state, claim)
    if replay(state, {**claim, "action": "select"}):
        raise HouseholdError("Delivery operation already completed. Read its receipt.")
    require_managed_recovery_reader(state)
    state["pending_delivery_selection"] = claim


def release_unsent(store, claim):
    with store.locked() as state:
        if state.get("pending_delivery_selection") == claim:
            del state["pending_delivery_selection"]


def _scope(app, cart):
    quantities, _ = app._observed_cart_lines(cart)
    return _digest([cart.get("id", cart.get("cartId", cart.get("cart_id"))), quantities])


def _address_identity(app, cart, change, address_id, deadline, *, readback=False):
    if app.provider == "meny":
        return None, None
    response = app.provider_client.call("get_delivery_addresses", {}, deadline=deadline)
    rows = response.get("result") if isinstance(response, Mapping) else None
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        raise HouseholdError("Delivery address list is unavailable")
    selected = [row for row in rows if row.get("isSelected") is True]
    check_selected = address_id is None or readback
    if address_id is None:
        address_id = selected[0].get("id") if len(selected) == 1 else None
    matches = [row for row in rows if type(row.get("id")) is int and row["id"] == address_id]
    if (type(address_id) is not int or len(matches) != 1 or not isinstance(matches[0].get("address"), str)
            or not matches[0]["address"].strip() or check_selected and selected != matches):
        raise HouseholdError("Delivery address does not match the original selection")

    def normalized(text):
        return " ".join(unicodedata.normalize("NFC", text).split()) if isinstance(text, str) else None

    address = normalized(matches[0]["address"])
    binding = (change or {}).get("binding") or {}
    if binding and (normalized(binding.get("receipt_address")) != address
                    or binding.get("account_reference_digest") != hashlib.sha256(str(address_id).encode()).hexdigest()):
        raise HouseholdError("Delivery address does not match the original order binding")
    order = (change or {}).get("before", {}).get("order", {})
    for source in (order, cart if check_selected else {}):
        if (any(oda_order_address_identity({key: source[key]}) != str(address_id)
                for key in ("deliveryAddressId", "delivery_address_id", "addressId", "address_id") if key in source)
                or any(normalized(source[key]) != address
                       for key in ("deliveryAddress", "delivery_address") if source.get(key) is not None)):
            raise HouseholdError("The delivery address changed")
    return address_id, _digest([address_id, address])


def _cutoff(slot, cutoff):
    start = datetime.fromisoformat(slot["start_at"].replace("Z", "+00:00"))
    return min(start, cutoff) if cutoff else start


def _cart_deadlines(cart):
    for field in ("deliverySlot", "delivery"):
        hold = cart.get(field)
        if isinstance(hold, Mapping):
            for key in ("cutoffTime", "expireAt"):
                if hold.get(key) is not None:
                    yield _retail_timestamp(hold[key])[1]


def managed_hold_closed(app, state, cart, slot):
    """A closed manual hold can still look selected on the store calendar."""
    if not app.managed_recovery:
        return False
    deadlines = list(_cart_deadlines(cart))
    receipt = state.get("last_delivery_receipt") or {}
    result = receipt.get("result") or {}
    if (result.get("provider") == app.provider and result.get("selected")
            and app._same_delivery_identity(slot, result["selected"])):
        if result.get("booking_closed"):
            return True
        if receipt.get("hold_deadline"):
            deadlines.append(datetime.fromisoformat(receipt["hold_deadline"]))
    return bool(deadlines) and _cutoff(slot, min(deadlines)) <= app._now()


def reserve(app, state, request, select, arguments, candidate, deadline, cutoff=None):
    cart = app.provider_client.call("get_cart", {}, deadline=deadline)
    change = state.get("order_change")
    if change and app.provider != "meny" and app._delivery_cart_summary(cart)["items"]:
        raise HouseholdError(f"a {app.provider.title()} delivery-window change must be prepared without staged item additions")
    address_id, address_digest = _address_identity(app, cart, change, request.get("address_id"), deadline)
    if address_id is not None:
        arguments = {**arguments, "delivery_address_id": address_id}
    unattended = request.get("unattended")
    if unattended is None and type(cart.get("isUnattendedDelivery")) is bool:
        unattended = cart["isUnattendedDelivery"]
    cutoff = _cutoff(candidate, cutoff)
    if cutoff <= app._now():
        raise HouseholdError("The requested delivery slot is no longer available")
    claim = {**_intent(request), "operation_id": request.get("operation_id") or secrets.token_hex(16),
             "caller_keyed": request.get("operation_id") is not None, "provider": app.provider,
             "candidate": candidate, "change_digest": _digest(change), "cart_digest": _scope(app, cart),
             "resolved_address_id": address_id, "address_digest": address_digest,
             "cart_address_required": bool(cart.get("deliveryAddress") or cart.get("delivery_address")),
             "expected_unattended": unattended,
             "cutoff_at": cutoff.isoformat()}
    result = select(arguments, claim)
    if app.provider == "meny":
        selected = validate_delivery_slot(result.get("selected") if isinstance(result, Mapping) else None)
        if selected["slot_ref"] != candidate["slot_ref"] or not selected["selected"]:
            raise HouseholdError("MENY selected delivery does not match the requested slot")
    return _settle(app, claim, change, deadline, immediate=True)


def reconcile(app, request, deadline):
    accepting = request["action"] == "accept_current"
    if (not request.get("operation_id") or request.get("dates") is not None
            or any(value is not None for value in _intent(request).values())
            or accepting != bool(request.get("current_digest"))):
        raise HouseholdError("Use the original delivery operation_id and only the reviewed digest for accept_current")
    state = app.store.read()
    if receipt := replay(state, request):
        return receipt
    claim = state.get("pending_delivery_selection")
    if not claim or request["operation_id"] != claim["operation_id"]:
        raise HouseholdError("Delivery operation_id does not match the pending selection")
    _guard(state, claim)
    return _settle(app, claim, state.get("order_change"), deadline, current_date=request.get("current_delivery_date"),
                   acceptance=request.get("current_digest"))


def _observe(app, claim, change, deadline, current_date):
    provider = app.provider
    address_id = claim["resolved_address_id"]
    if provider == "meny":
        app.browser.verify_order_change((change or {}).get("order_id"), (change or {}).get("code"), deadline=deadline)
        dates = None
    else:
        dates = [app._delivery_slot_date(claim["candidate"])]
        if current_date is not None:
            try:
                if date.fromisoformat(current_date).isoformat() != current_date:
                    raise ValueError
            except (ValueError, TypeError) as exc:
                raise HouseholdError("Use the exact ISO date of the current delivery") from exc
            if current_date not in dates:
                dates.append(current_date)
    cutoffs = {}
    slots = app._normalized_provider_slots(dates, deadline=deadline, address_id=address_id,
                                           require_selected=provider != "meny", for_booking=True, booking_cutoffs=cutoffs)
    # MENY may paint the picker before its reservation marker. An empty
    # picker is never evidence of release, even alongside an empty cart.
    if provider == "meny" and not any(row["selected"] for row in slots):
        if not slots or not (slots := app._normalized_provider_slots(deadline=deadline)):
            raise HouseholdError("MENY reservation evidence is unavailable")
    selected = [slot for slot in slots if slot["selected"]]
    if len(selected) > 1:
        raise HouseholdError("The current delivery selection is ambiguous")
    slot = selected[0] if selected else None
    cutoff = _cutoff(slot, cutoffs.get(slot["slot_ref"])) if slot else None
    cart = app.provider_client.call("get_cart", {}, deadline=deadline)
    if _scope(app, cart) != claim["cart_digest"]:
        raise HouseholdError("The original delivery cart changed. Preserve the selection for reconciliation.")
    if provider == "meny":
        app.browser.verify_order_change((change or {}).get("order_id"), (change or {}).get("code"), deadline=deadline)
        delivery = cart.get("delivery", False)
        if slot is None:
            matches = delivery is None
        elif isinstance(delivery, Mapping) and slot["provider_slot_id"] is None:
            from meny import meny_delivery_window_identity, meny_selected_delivery
            matches = (meny_delivery_window_identity(delivery.get("display"))
                       == meny_delivery_window_identity(meny_selected_delivery([slot])["display"]))
        else:
            matches = isinstance(delivery, Mapping) and delivery.get("slot_id") == slot["provider_slot_id"]
        if not matches:
            raise HouseholdError("MENY cart and reservation disagree")
    else:
        delivery = app._delivery_cart_summary(cart)["delivery"]
        aliases = [cart[key] for key in ("deliverySlot", "delivery") if key in cart]
        absent = bool(aliases) and all(value is None for value in aliases)
        if len(aliases) > 1 and not absent:
            raise HouseholdError("The cart returned ambiguous delivery fields")
        if (slot is None and not absent
                or slot and (absent or not app._cart_delivery_matches_slot(delivery, slot))):
            raise HouseholdError("Delivery selection is uncertain. Cart and calendar disagree. Supply current_delivery_date if the reservation moved.")
        if slot:
            cutoff = min([cutoff, *_cart_deadlines(cart)])
        if slot and claim["cart_address_required"] and not (cart.get("deliveryAddress") or cart.get("delivery_address")):
            raise HouseholdError("The selected cart delivery address is missing")
        if _address_identity(app, cart, change, address_id, deadline, readback=True) != (address_id, claim["address_digest"]):
            raise HouseholdError("Delivery address does not match the original selection")
        if claim["expected_unattended"] is not None and cart.get("isUnattendedDelivery") is not claim["expected_unattended"]:
            raise HouseholdError("The unattended delivery selection is unverified")
    return cart, slot, cutoff


def _settle(app, claim, change, deadline, *, immediate=False, current_date=None, acceptance=None):
    cart, slot, cutoff = _observe(app, claim, change, deadline, current_date)
    token = claim["operation_id"]
    observed = slot == {**claim["candidate"], "selected": True}
    if slot and app._same_delivery_identity(slot, claim["candidate"]):
        cutoff = min(datetime.fromisoformat(claim["cutoff_at"]), cutoff)
    closed = cutoff is not None and cutoff <= app._now()
    review = _digest([claim, slot, current_date, cutoff.isoformat() if cutoff else None, closed])
    if acceptance and acceptance != review:
        raise HouseholdError("The current delivery changed after review. Reconcile again.")
    if not observed or closed:
        if immediate:
            raise HouseholdError("Delivery changed after selection. Reconcile the original operation without reserving again.")
        if not acceptance:
            return {"reconciled": False, "target_observed": observed, "current_selection": slot,
                    "operation_id": token, "current_digest": review, "booking_closed": closed, "retry_allowed": False,
                    "next": "Show this reservation or its absence. Only if the owner accepts it, call delivery.accept_current "
                            "with this operation_id, current_digest and the same current_delivery_date. This does not amend an order."}
    result = {"provider": app.provider, "operation_id": token, "selected": slot, "reconciled": True,
              "target_observed": observed, "retry_allowed": False,
              **({"booking_closed": True} if closed else {}),
              **({"price_display": delivery_price_display(slot)} if slot else {}),
              **({"accepted_current": True} if acceptance else {}),
              **({"dispatch_outcome": "unknown"} if not immediate else {})}
    with app.store.locked() as state:
        _guard(state, claim)
        if state.get("pending_delivery_selection") != claim:
            raise HouseholdError("The original delivery selection changed during readback")
        observed_at = app._now()
        if cutoff is not None and closed != (cutoff <= observed_at):
            raise HouseholdError("The delivery cutoff changed during readback. Reconcile the same operation.")
        if change:
            if observed and not closed:
                stage_change(app, state["order_change"], slot, cart, claim["max_total_ore"])
                result.update(staged_for_order=change["order_id"],
                              next="Review the exact delivery window and full order totals before confirming the change.")
            else:
                state["order_change"].pop("requested_delivery", None)
                result["next"] = "No order change was authorized. Review the order before any new selection."
        state["delivery_selection"] = {
            "provider": app.provider, "scope": app._delivery_scope(state, cart), "origin": "explicit",
            "slot": slot, "candidate_digest": None, "observed_at": observed_at.isoformat(),
        } if slot and not closed else None
        receipt = {"operation_id": token, "intent_digest": _digest(_intent(claim)),
                   "hold_deadline": cutoff.isoformat() if cutoff else None,
                   "accepted_digest": acceptance, "result": result}
        receipts = state.setdefault("delivery_receipts", {})
        # Older builds kept generated IDs only on the most recent receipt.
        if previous := state.get("last_delivery_receipt"):
            receipts.setdefault(previous["operation_id"], previous)
        receipts[token] = receipt
        state["last_delivery_receipt"] = receipt
        del state["pending_delivery_selection"]
    if slot and not change and not closed and (context := app._menu_start_context(state, slot)):
        result["menu_start"] = context
    return result


def stage_change(app, change, slot, cart, maximum):
    if app.provider == "meny" and not change.get("delivery_only"):
        change["kind"] = "full_order"
        return
    target = {"slot_id": slot["provider_slot_id"], "slot": slot, "max_total_ore": maximum}
    if app.provider != "meny":
        display = app._delivery_cart_summary(cart)["delivery"].get("display")
        if not isinstance(display, str) or not display.strip() or len(display) > 500:
            raise HouseholdError(f"{app.provider.upper()} delivery selection returned no verified display")
        if app.provider == "mathem":
            # Freeze the window. Relative labels change meaning after midnight.
            start, end = [datetime.fromisoformat(slot[key].replace("Z", "+00:00")).astimezone(
                ZoneInfo("Europe/Stockholm")) for key in ("start_at", "end_at")]
            if start.date() != end.date() or any(value.second or value.microsecond for value in (start, end)):
                raise HouseholdError("Mathem delivery window cannot be represented exactly in checkout")
            month = ("jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec")[start.month - 1]
            display = f"{start.day} {month} {start:%H:%M} - {end:%H:%M}"
        target["display"] = display.strip()
    change.update(kind="delivery", requested_delivery=target)

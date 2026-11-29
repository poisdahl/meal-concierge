"""Bind shared order cancellation to an exact rendered MENY browser review."""
from datetime import datetime, timezone
import re

from clients import dots, dots_meny_delivery, dots_meny_edit
from core import HouseholdError
from payment_attempts import can_discard_expired_review


ACTIONS = {"cancel_prepare", "cancel_confirm", "cancel_reconcile"}
FRAME_KEY = "native_meny_cancellation_dispatch"
PENDING = {"clicking", "uncertain"}
OPEN_CONTROL = "Kanseller bestilling"
CONFIRM_CONTROL = "Kanseller"
DISMISS_CONTROL = "Avbryt"
CONFIRMATION_MESSAGE = "Bestillingen er kansellert"
PRE_FINAL_STOP = {"dispatched": False, "stopped_before_final_click": True, "no_pending_clicks": True}


def is_command(request):
    return (isinstance(request, dict) and request.get("operation") == "orders"
            and isinstance(request.get("action"), str) and request["action"] in ACTIONS)


def validate(request):
    action = request["action"]
    fields = {"operation", "action", "order_id"}
    if action != "cancel_prepare":
        fields.add("confirmation_id")
    allowed = fields | ({"observation_tab_id", "original_executor_stopped"} if action == "cancel_reconcile" else set())
    dots.object_fields(request, allowed, fields)
    if not isinstance(request["order_id"], str) or re.fullmatch(r"[0-9]{1,20}", request["order_id"]) is None:
        raise ValueError("native MENY cancellation requires the exact decimal order identity")
    if action != "cancel_prepare" and (not isinstance(request["confirmation_id"], str)
            or re.fullmatch(r"[A-Za-z0-9_-]{24}", request["confirmation_id"]) is None):
        raise ValueError("use the exact original MENY cancellation confirmation")
    if ("observation_tab_id" in request or "original_executor_stopped" in request) and (
            "observation_tab_id" not in request or request.get("original_executor_stopped") is not True):
        raise ValueError("establish that the original MENY executor stopped before replacement-tab reads")


def unresolved(state):
    return (state.get("pending_cancellation") or {}).get("status") in PENDING


def require_idle(state):
    if (any(state.get(key) for key in ("pending_cart_change", "pending_checkout", "order_change",
                                      "managed_product_apply_fence"))
            or dots_meny_edit.active(state)
            or (state.get(dots_meny_delivery.STATE_KEY) or {}).get("status") in dots_meny_delivery.PENDING):
        raise HouseholdError("resolve the original MENY cart, delivery, checkout or edit before cancellation")


def require_target(state, request, binding_sha256):
    action, order_id = request["action"], request["order_id"]
    pending = state.get("pending_cancellation") or {}
    if action == "cancel_prepare":
        if unresolved(state):
            raise HouseholdError("reconcile the original MENY cancellation before preparing another")
        require_idle(state)
        return
    confirmation_id = request["confirmation_id"]
    saved = state.get("protected_results", {}).get(confirmation_id)
    if saved is not None:
        if (saved.get("kind") != "cancellation" or saved.get("target_id") != order_id
                or (saved.get("result") or {}).get("order_id") != order_id):
            raise HouseholdError("the original cancellation belongs to a different order")
        return
    if (pending.get("order_id") != order_id or pending.get("confirmation_id") != confirmation_id
            or (pending.get("browser") or {}).get("native_binding_sha256") != binding_sha256):
        raise HouseholdError("use the original MENY cancellation and browser binding")
    require_idle(state)
    if action == "cancel_confirm" and pending.get("status") != "awaiting_confirmation":
        raise HouseholdError("reconcile the original MENY cancellation without another click")
    if action == "cancel_reconcile" and not unresolved(state):
        raise HouseholdError("the original MENY cancellation has not reached reconciliation")
    if action == "cancel_reconcile":
        frame = state.get(FRAME_KEY) or {}
        if (frame.get("confirmation_id") != confirmation_id or frame.get("order_id") != order_id
                or frame.get("native_binding_sha256") != binding_sha256
                or frame.get("review_digest") != dots.digest(dots.encoded(pending["browser"]))):
            raise HouseholdError("restore the original MENY cancellation permit before recovery")
        if datetime.now(timezone.utc) < dots.timestamp(frame["expires_at"]):
            raise HouseholdError("wait until the original MENY cancellation permit expires before reading again")


def expire_preview(store):
    def expired(state):
        pending = state.get("pending_cancellation") or {}
        return ((pending.get("browser") or {}).get("native_binding_sha256") is not None
                and can_discard_expired_review(pending, datetime.now(timezone.utc)))

    if expired(store.read()):
        with store.locked() as state:
            if expired(state):
                state["pending_cancellation"] = None


def stable_order(order):
    return {key: value for key, value in order.items() if key != "observed_at"}


def dialog_title(order):
    return f"Sikker på at du vil kansellere bestilling {order['code']}?"


def review_proof(order, binding):
    return {
        "available": True,
        "authenticated": True,
        "ordinary_cart": True,
        "no_payment_pending": True,
        "account_sha256": binding["account_sha256"],
        "source_path": order["source_path"],
        "order_number": order["order_number"],
        "order_code": order["code"],
        "preview_control": OPEN_CONTROL,
        "dialog_title": dialog_title(order),
        "confirm_control": CONFIRM_CONTROL,
        "dismiss_control": DISMISS_CONTROL,
        "unique_visible_enabled_controls": True,
        "no_additional_terms": True,
        "dialog_closed": True,
    }


def merchant_confirmation(order, binding):
    return {
        "message": CONFIRMATION_MESSAGE,
        "source_origin": binding["origin"],
        "source_path": order["source_path"],
        "source_query_keys": [],
        "source_hash": "",
        "order_number": order["order_number"],
        "order_number_label": "Ordrenummer",
        "order_code": order["code"],
        "account_sha256": binding["account_sha256"],
        "same_receipt_after_click": True,
    }


def recorded_confirmation(state, request):
    frame = state.get(FRAME_KEY) or {}
    if (frame.get("order_id") == request["order_id"]
            and frame.get("confirmation_id") == request.get("confirmation_id")):
        return frame.get("merchant_confirmation")
    return None


def matches(result, expected):
    return result == expected and all(type(result[key]) is type(value) for key, value in expected.items())

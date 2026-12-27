"""Read-only menu coverage and household workflow, derived from existing state."""
from collections.abc import Mapping
import menu_planning as mp
import retail_order_evidence as retail_evidence
from planner import request_days
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
import unicodedata
from checkout_retirement import REPEAT_REVIEW, retired_menu_order_id, unattributed_menu
import unattributed_closure
from payment_attempts import current_review, oda_retirement_review, review_method, review_expired
from service_common import UNRESOLVED_CHECKOUT_STATUSES, expired_bound_cancellation_review, independent_cancellation_review


def _text(value):
    return " ".join(unicodedata.normalize("NFC", str(value)).casefold().split())


def feedback_targets(menu):
    if not isinstance(menu, Mapping):
        return []
    reference = {k: menu[k] for k in ("menu_id", "revision", "digest")}
    if menu.get("slots"):
        return [{"menu_ref": reference, "slot_id": slot["slot_id"], "recipe_key": slot["recipe_key"], "reference": deepcopy(slot["reference"])} for slot in menu["slots"]]
    return [{"menu_ref": reference, "recipe_key": recipe["recipe_key"],
             "reference": deepcopy(recipe.get("library_recipe_ref") or recipe.get("recipe_ref") or {"recipe_key": recipe["recipe_key"]})}
            for recipe in [*menu.get("dishes", []), *menu.get("salads", [])]]


def assess_menu(state):
    menu = state.get("menu")
    if not isinstance(menu, Mapping):
        return {"ready": False, "status": "missing", "issues": [{"code": "menu_missing"}]}
    profile = state["profile"]
    meals = profile["meals"]
    selection = menu.get("planner_selection") or {}
    requested = menu.get("planning_scope") or selection.get("request") or {}
    expected_days = len(request_days(requested)) if "dates" in requested or "days" in requested else meals["dinner_days"]
    expected_portions = requested.get("portions") or meals["portions"]
    dishes = menu.get("dishes", [])
    recipes = [*dishes, *menu.get("salads", [])]
    slots = menu.get("slots") or []
    covered_days = len({mp.slot_day(slot) for slot in slots if slot.get("meal_type") == "dinner"}) if slots else None
    issues = []
    actual_dates = {mp.slot_day(slot) for slot in slots if slot.get("meal_type") == "dinner"}
    if slots and (covered_days != expected_days or (("dates" in requested or "days" in requested) and actual_dates != set(request_days(requested)))):
        issues.append({"code": "dinner_day_coverage", "expected": expected_days, "actual": covered_days})
    if not slots and len(dishes) != meals["dishes"]:
        issues.append({"code": "dish_coverage", "expected": meals["dishes"], "actual": len(dishes)})
    if not slots:
        issues.append({"code": "meal_dates_unverified", "detail": "Legacy recipe lists do not establish which dates are covered."})
    unknown_quantities = []
    from dietary_assessment import assess
    findings = []
    conflicts = []
    diet = profile["diet"]
    rules = [*diet["allergies_or_sensitivities"], *diet["avoid"]]
    for recipe in recipes:
        key = recipe.get("recipe_key")
        from planner import equipment_conflicts
        if missing := equipment_conflicts(profile, recipe):
            issues.append({"code": "equipment_unavailable", "recipe_key": key, "equipment": missing})
        findings.extend({**f, "recipe_key": key} for f in assess(profile, recipe, recipe=True))
        if not slots and recipe.get("portions") != expected_portions:
            issues.append({"code": "portion_mismatch", "recipe_key": key, "expected": expected_portions, "actual": recipe.get("portions")})
        for index, ingredient in enumerate(recipe.get("ingredients", [])):
            if ingredient.get("quantity") is None or not ingredient.get("unit"):
                unknown_quantities.append({"recipe_key": key, "ingredient_index": index, "item": ingredient.get("item"), "pantry": ingredient.get("pantry", False)})
    conflicts = [f for f in findings if f['blocked']]
    if conflicts:
        issues.append({'code': 'explicit_ingredient_conflict', 'conflicts': conflicts})
    result = {"menu_ref": {k: menu[k] for k in ("menu_id", "revision", "digest")},
              "ready": not issues, "status": "ready" if not issues else "needs_input",
              "dinner_days": {"expected": expected_days, "verified": covered_days},
              "dietary_assessments": findings, "portions": expected_portions, "issues": issues[:25], "issue_count": len(issues),
              "ingredients_needing_quantity_or_pantry_decision": unknown_quantities[:25],
              "ingredients_needing_decision_count": len(unknown_quantities),
              "scope": "Menu coverage and explicit conflicts only; nutrition and allergy safety are not certified."}
    result["assessment_digest"] = hashlib.sha256(json.dumps({"menu": result["menu_ref"], "profile": profile, "assessment": result}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return result


def _payment_guidance(summary, attempt, action):
    """An unused replacement must never hide a hold on its source."""
    if not summary:
        return None
    if retail_evidence.conflicting_history(summary):
        return retail_evidence.hold_reason(summary)
    if summary["payment_evidence"] == "approval_recorded":
        return ("Payment approval or completion was recorded. The order is still unconfirmed. "
                "Reconcile this checkout without approving or sending another payment.")
    if summary["payment_evidence"] == "card_dispatch_unresolved":
        return "The card payment outcome is unknown. Reconcile this attempt without starting another payment."
    if summary["payment_evidence"] == "mobile_request_unresolved":
        if attempt.get("explicit_switch") and attempt.get("status") == "awaiting_confirmation" and action != "confirm":
            return ("The earlier Vipps request may still be open. Reconcile this checkout. "
                    "Only an explicit request to switch to the same card can renew the review with switch_payment.")
        if (action == "confirm" and attempt.get("explicit_switch") is True
                or action == "abort_payment"
                or action == "reconcile" and attempt.get("vipps_request_status") == "sent"
                and attempt.get("vipps_request_context") and attempt.get("payment_requested_at")):
            return None
        return ("An earlier Vipps request may still be open. Reconcile this checkout. "
                "Do not start another payment or renew an expired switch automatically.")
    return None


def workflow_status(state, *, now=None, managed_recovery=True, browser_available=True):
    assessment = assess_menu(state)
    menu = state.get("menu") or {}
    cart = state.get("cart_plan") or {}
    current_ref = {k: menu.get(k) for k in ("menu_id", "revision", "digest")}
    bound_cart = cart if cart.get("menu_ref") == current_ref else {}
    pending = state.get("pending_checkout") or {}
    cancellation = state.get("pending_cancellation") or {}
    change = state.get("order_change") or {}
    order_id = menu.get("order_id")
    active_checkout_status = pending.get("status", "confirmed" if order_id else "not_started")
    recovery = retail_evidence.recovery_summary(state) if managed_recovery else None
    jobs = [j for j in state.get("email_jobs", []) if j.get("order_id") == order_id and j.get("provider") == state["provider"]] if order_id else []
    next_action = {"operation": "menu", "action": "plan", "reason": "Prepare a menu."}
    if state.get("pending_delivery_selection"):
        next_action = {"operation": "delivery", "action": "reconcile",
                       "operation_id": state["pending_delivery_selection"]["operation_id"],
                       "reason": "Check the current reservation without selecting again."}
    elif state.get("pending_cart_change"):
        next_action = {"operation": "cart", "action": "reconcile_change", "reason": "Reconcile the original cart without resending it. If it still differs, use cart get. When the cart offers accept_current, show the contents and honor the household’s choice to use them."}
        if managed_recovery and browser_available and change:
            from cart_edit_abort import review_action
            next_action = review_action(state) or next_action
    elif pending:
        child = pending.get("recovery")
        attempt = current_review(pending)
        status = attempt.get("status")
        active_checkout_status = status or active_checkout_status
        method = review_method(pending, attempt)
        expired = review_expired(attempt, now)
        expired_child = expired and attempt is child
        action = "prepare" if expired else "confirm" if status == "awaiting_confirmation" else "reconcile"
        if expired_child:
            legacy_child = (attempt.get("owner_reported_no_vipps_request") is True
                            and attempt.get("original_confirmation_id") == pending.get("confirmation_id")
                            and pending.get("unpaid_order_binding_source") == "oda_retry_available_page"
                            and isinstance(attempt.get("order_id"), str) and bool(attempt["order_id"]))
            reason = ("This same-order recovery review expired without payment. If the owner currently confirms no Vipps request or manual payment, "
                      "prepare a fresh review for the exact order with the original confirmation_id, vipps_request_not_received=true "
                      "and the same checkout_payment; the service must reverify the order. Preserve the original journal."
                      if legacy_child else "This same-order recovery review expired without payment. Prepare a fresh review with the same checkout_payment; preserve the original journal.")
        elif expired:
            reason = "This checkout review expired without dispatch. Prepare a fresh review; do not confirm the expired reference."
        elif action == "confirm":
            reason = "Review and confirm this exact prepared recovery under the existing confirmation policy." if attempt is child else "Continue the exact prepared checkout under the existing confirmation policy."
            if attempt is pending and (pending.get("summary") or {}).get("retired_order_ids"):
                reason = REPEAT_REVIEW
        elif (attempt.get("payment_abort") or {}).get("status") == "closed":
            reason = ("The exact payment is closed. For an explicit order cancellation, "
                      "use orders cancel_prepare for this same order; a different payment method needs a fresh reviewed switch.")
        elif (attempt.get("payment_abort") or {}).get("status") in {"observing", "closing", "unknown"}:
            action = "abort_payment"
            reason = ("Observe the already started exact payment abort with this confirmation. "
                      "An unknown result remains recorded. For this same unpaid new order, "
                      "a separate fresh merchant payment review may be inspected; never repeat the abort click or create another order."
                      if state.get("provider") == "oda" and not pending.get("order_change") else
                      "Observe the already started exact payment abort with this confirmation. "
                      "An unknown result remains pending; do not repeat the addition payment.")
        elif (method == "vipps" and attempt.get("vipps_request_status") == "sent"
              and isinstance(attempt.get("vipps_request_context"), Mapping)
              and bool(attempt["vipps_request_context"])
              and isinstance(attempt.get("payment_requested_at"), str)
              and bool(attempt["payment_requested_at"])):
            reason = "A Vipps request was sent for this attempt. Approve that exact request on your phone if still pending, then reconcile; do not send another payment."
        elif (state.get("provider") == "meny" and status == "awaiting_user_payment"
              and isinstance(attempt.get("payment_requested_at"), str) and bool(attempt["payment_requested_at"])
              and isinstance(attempt.get("payment_expires_at"), str) and bool(attempt["payment_expires_at"])):
            reason = "A MENY Vipps request was sent for this attempt. Approve that exact request on your phone if still pending, then reconcile; do not send another payment."
            method = "vipps"
        elif (method == "vipps" and attempt is pending and state.get("provider") == "oda"
              and not pending.get("order_change") and not pending.get("automatic_checkout")
              and not pending.get("authentication_unresolved") and not pending.get("authentication_context")
              and pending.get("unpaid_order_binding_source") in {None, "oda_retry_available_page"}
              and all(attempt.get(key) is None for key in (
                  "vipps_request_status", "vipps_request_context", "vipps_request_attempted_at",
                  "payment_requested_at", "owner_vipps_approval_completed_at", "payment_failure", "payment_switch"))):
            reason = ("No sent Vipps request is proven. Reconcile this original attempt. If the owner confirms no Vipps request or manual payment and identifies the exact same order, "
                      "checkout prepare with recovery=true, that order_id, this original confirmation_id and vipps_request_not_received=true can review a same-order payment; "
                      "choose the requested existing saved_card or vipps method with checkout_payment. "
                      "The service must independently verify it before any confirmation. Do not erase the journal or retry from the report alone.")
        else:
            reason = "Reconcile this exact payment attempt. If the merchant still offers payment for the same identified unpaid order, inspect a fresh recovery review; an unknown local outcome does not itself forbid that review."
            if pending.get("order_change") or state.get("provider") == "meny":
                reason = "Reconcile this exact payment attempt; its outcome is not established. This flow has no verified same-order payment review."
            if (state.get("provider") == "oda" and method == "saved_card"
                    and isinstance(attempt.get("authentication_context"), Mapping)):
                reason += (" For an explicit cancellation or method change, abort_payment with this active "
                           "confirmation can close the retained 3D Secure payment; an unknown closure stays pending.")
        next_action = {"operation": "checkout", "action": action, "reason": reason}
        if expired_child:
            next_action["recovery"] = True
            payment_choice = (attempt.get("browser_review") or {}).get("payment_choice")
            if isinstance(payment_choice, Mapping):
                next_action["checkout_payment"] = deepcopy(payment_choice)
            if legacy_child:
                next_action["order_id"] = attempt["order_id"]
                next_action["confirmation_id"] = pending["confirmation_id"]
        if expired and attempt is pending:
            if pending.get("cart_only"):
                next_action["cart_only"] = True
            elif pending.get("weekly"):
                next_action["weekly"] = True
        if (expired and attempt is pending and state.get("provider") == "oda"
                and not pending.get("automatic_checkout") and "payment_preference" in pending):
            next_action["checkout_payment"] = deepcopy(pending["checkout_payment"])
        if method in {"vipps", "saved_card"}:
            next_action["payment_method"] = method
        if not expired and isinstance(attempt.get("confirmation_id"), str) and attempt["confirmation_id"]:
            next_action["confirmation_id"] = attempt["confirmation_id"]
        if (state.get("provider") == "oda" and method == "saved_card"
                and isinstance(attempt.get("authentication_context"), Mapping)
                and action == "reconcile" and not cancellation):
            next_action["on_explicit_cancellation"] = {
                "operation": "checkout", "action": "abort_payment",
                "confirmation_id": attempt["confirmation_id"]}
        if hold := _payment_guidance(recovery, attempt, action):
            next_action = {"operation": "checkout", "action": "reconcile", "reason": hold,
                           "confirmation_id": attempt.get("confirmation_id")}
            if method in {"vipps", "saved_card"}:
                next_action["payment_method"] = method
        elif recovery and action == "confirm" and attempt.get("explicit_switch") is True:
            next_action["reason"] += " The earlier Vipps request may still be open. Do not approve both payments."
        if (managed_recovery and browser_available and state.get("provider") == "oda"
                and not change and not cancellation and not retail_evidence.conflicting_history(recovery)):
            review = oda_retirement_review(pending, now or datetime.now(timezone.utc))
            if review:
                next_action = review
        if managed_recovery and browser_available and (closure := unattributed_closure.next_review(state)):
            next_action = closure
        if (cancellation and pending.get("status") in UNRESOLVED_CHECKOUT_STATUSES
                and independent_cancellation_review(state)):
            next_action = {"operation": "checkout", "action": "reconcile",
                           "confirmation_id": attempt["confirmation_id"],
                           "reason": "Reconcile the dispatched checkout. Its unused, unrelated cancellation review will be closed without cancelling an order."}
        elif cancellation and managed_recovery and expired_bound_cancellation_review(state, now or datetime.now(timezone.utc)):
            next_action = {"operation": "checkout", "action": "reconcile",
                           "confirmation_id": attempt["confirmation_id"],
                           "reason": "The cancellation review expired unused. Reconcile this checkout without cancelling the order, then check whether a delivered receipt needs review."}
        elif cancellation:
            next_action = {"operation": "orders", "action": "cancel_reconcile" if cancellation.get("status") in {"clicking", "uncertain"} else "cancel_confirm",
                           "confirmation_id": cancellation.get("confirmation_id"), "order_id": cancellation.get("order_id"),
                           "reason": "Finish the exact prepared order cancellation; do not start another payment."}
    elif cancellation:
        next_action = {"operation": "orders", "action": "cancel_reconcile" if cancellation.get("status") in {"clicking", "uncertain"} else "cancel_confirm", "reason": "Finish the existing cancellation.", "confirmation_id": cancellation.get("confirmation_id"), "order_id": cancellation.get("order_id")}
    elif change:
        next_action = {"operation": "orders", "action": "get", "reason": "Review the exact order being changed before continuing.", "order_id": change.get("order_id")}
    elif not order_id and unattributed_menu(state, menu):
        active_checkout_status = "closed_unattributed"
        next_action = {"operation": "menu", "action": "get",
                       "reason": "The owner closed the checkout without identifying an order. "
                                 "Payment is unknown. Do not buy this menu again."}
    elif not order_id and (retired_order := retired_menu_order_id(state, menu)):
        meny = state["provider"] == "meny"
        active_checkout_status = "resolved_locally" if meny else "retired_locally"
        reason = ("The owner linked this menu to an existing MENY order." if meny else
                  "The local checkout was retired against a delivered receipt.")
        next_action = {"operation": "orders", "action": "get", "order_id": retired_order,
                       "reason": reason + " Review that order without purchasing this menu again. Settlement remains unknown."}
    elif menu.get("phase") == "ordered" and menu.get("calendar_status"):
        next_action = {"operation": "menu", "action": "get",
                       "reason": "The purchase is confirmed, but the meal calendar needs review. Read the saved menu and ask how to schedule the remaining meals. Preserve the confirmed order and recorded meal history; do not purchase again or schedule/send recipes to repair the calendar."}
    elif menu.get("phase") == "ordered" and any(
            j.get("trigger") == "after_purchase"
            and j.get("status") in {"pending", "claimed", "sending", "uncertain"} for j in jobs):
        job = next(j for j in jobs if j.get("trigger") == "after_purchase"
                   and j.get("status") in {"pending", "claimed", "sending", "uncertain"})
        from delivery_operations import legacy_held
        reconcile = job.get("status") != "pending"
        if not reconcile and legacy_held(state, job):
            next_action = {"operation": "email", "action": "status",
                           "reason": "Recipe email is paused, disabled or held. Keep it stopped; do not send or release it without an explicit new instruction."}
        else:
            next_action = {"operation": "email_sender", "action": "reconcile_order" if reconcile else "send_order",
                           "provider": state["provider"], "order_id": order_id,
                           "reason": ("Reconcile the original recipe email attempt; never resend an uncertain delivery. If no original executor receipt is available, inspect status rather than starting another send."
                                      if reconcile else "Complete the existing authorized after-purchase recipe email through its managed sender. No further checkout is needed.")}
    elif (menu.get("phase") == "ordered" and not jobs and state.get("email_recipient")
          and ((state.get("recipe_delivery") or {}).get("sender_binding") or {}).get("timing") not in {"on_request", "after_purchase"}):
        next_action = {"operation": "email", "action": "schedule", "reason": "Schedule recipes for the exact confirmed order and delivery date."}
    elif menu.get("phase") == "ordered" and any(j.get("status") in {"claimed", "sending", "uncertain"} for j in jobs):
        next_action = {"operation": "email", "action": "status", "reason": "Resolve the existing email dispatch before sending again."}
    elif menu.get("phase") == "ordered":
        next_action = {"operation": "email", "action": "automation_plan", "reason": "Apply any pending recipe-email scheduling changes."} if any(j.get("status") == "pending" and j.get("automation_protocol") != 4 for j in jobs) else {"operation": "feedback", "action": "experience", "reason": "Record cooking experience only when the household reports it."}
    elif menu:
        completion = state.get("product_plan_completion") or {}
        if completion.get("menu_ref") == current_ref and completion.get("nothing_to_buy"):
            next_action = {"operation": "menu", "action": "get", "reason": "All ingredient needs were explicitly covered at home; no grocery purchase is required. Continue cooking and record reported experience."}
        elif not assessment["ready"]:
            next_action = {"operation": "menu", "action": "assess", "reason": "Resolve the listed menu coverage or ingredient issues."}
        elif bound_cart.get("status") == "needs_input":
            next_action = {"operation": "cart", "action": "get", "reason": "Read the current cart and resolve its exact reconciliation question."}
        elif not bound_cart.get("product_plan_digest"):
            next_action = {"operation": "products", "action": "prepare", "reason": "Map ingredient needs to observed packages and resolve pantry assumptions."}
        elif not state.get("delivery_selection"):
            next_action = {"operation": "delivery", "action": "list", "reason": "Choose a delivery window."}
        else:
            next_action = {"operation": "checkout", "action": "prepare", "reason": "Read the final provider total and prepare checkout."}
    if next_action["operation"] == "orders" and next_action["action"] == "cancel_confirm" and review_expired(cancellation, now):
        next_action = {"operation": "orders", "action": "cancel_prepare", "order_id": cancellation.get("order_id"),
                       "reason": "The cancellation review expired without dispatch; prepare a fresh review for the same order."}
    continuation = _continuation(next_action, state, menu, bound_cart)
    return {**continuation, "menu": assessment, "cart_status": bound_cart.get("status", "not_prepared"),
            "product_plan": deepcopy(bound_cart.get("product_plan_summary")),
            "delivery_status": ("outcome_unknown" if state.get("pending_delivery_selection") else
                                "observed_requires_revalidation" if state.get("delivery_selection") else "not_observed"),
            "checkout_status": active_checkout_status,
            **({"checkout_recovery": recovery} if recovery else {}),
            "email_status": [j.get("status") for j in jobs], "next_action": next_action}


def _continuation(action, state, menu, cart):
    """Add executable argument shape without inventing input or authorization."""
    operation, name = action['operation'], action['action']
    arguments = {'action': name}
    for key in ('confirmation_id', 'order_id', 'operation_id', 'recovery', 'checkout_payment', 'cart_only', 'weekly', 'provider'):
        if action.get(key) is not None:
            arguments[key] = deepcopy(action[key])
    needs = []
    if operation == 'products' and name == 'prepare':
        arguments['menu_ref'] = {key: menu[key] for key in ('menu_id', 'revision', 'digest')}
    if operation == 'email' and name == 'schedule':
        if menu.get('order_id'):
            arguments['order_id'] = menu['order_id']
        else:
            needs.append('order_id')
        needs.extend(['delivery_date', 'email_scheduling_authorized'])
    if operation == 'menu' and name == 'plan':
        needs.append('planning_request_and_recipe_selection')
    if operation == 'feedback':
        needs.extend(['reported_cooking_experience', 'exact_feedback_target', 'idempotency_key'])
    if operation == 'products' or (operation == 'checkout' and name == 'prepare' and not state.get('pending_checkout')):
        needs.append('shopping_requested')
    if operation == 'checkout' and name in {'confirm', 'abort_payment'} or operation == 'orders' and name == 'cancel_confirm':
        needs.append('authorization_under_existing_confirmation_policy')
    if operation == 'checkout' and name == 'prepare' and action.get('recovery') and action.get('order_id'):
        needs.append('vipps_request_not_received=true_only_after_current_owner_report')
        # This boolean is user evidence, never inferred from missing local evidence.
    if operation in {'checkout', 'orders'} and name in {'confirm', 'reconcile', 'abort_payment', 'cancel_confirm', 'cancel_reconcile'} and not arguments.get('confirmation_id'):
        needs.append('exact_confirmation_id')
    if operation == 'orders' and name in {'get', 'cancel_confirm'} and not arguments.get('order_id'):
        needs.append('exact_order_id')
    if operation == 'checkout' and name == 'confirm':
        pending = state.get('pending_checkout') or {}
        if ((pending.get('summary') or {}).get('delivery_change') or {}).get('confirmation_required'):
            needs.append('delivery_price_approved=true_after_exact_total_approval')
        if not pending.get("recovery") and (pending.get("summary") or {}).get("retired_order_ids"):
            needs.append("repeat_purchase_approved=true_after_explicit_repeat_approval")
        needs.append('current_summary_dietary_review_if_required')
    action['arguments'] = arguments
    action['needs_input'] = needs
    action['ready_to_call'] = not needs
    resume = {}
    if menu:
        resume['menu_ref'] = {key: menu[key] for key in ('menu_id', 'revision', 'digest') if key in menu}
    for key in ('confirmation_id', 'order_id', 'operation_id'):
        if action.get(key):
            resume[key] = action[key]
    return {'settled': {'menu_saved': bool(menu), 'order_confirmed': bool(menu.get('order_id'))},
            'resume': resume}


def capacity_warnings(state):
    """Report approaching existing bounds without deleting operational evidence."""
    from menu_planning import MAX_PLANNING_MENUS
    from planner import MAX_HISTORY_RECORDS
    collections = [(f'menu_planning.{name}', len(records), MAX_PLANNING_MENUS)
                   for name, records in state.get('menu_planning', {}).items()]
    collections.append(('recipe_usage', len(state.get('recipe_usage', {})), MAX_HISTORY_RECORDS))
    return [{'collection': name, 'count': count, 'limit': limit,
             'status': 'at_limit' if count >= limit else 'approaching_limit',
             'next': 'Request maintenance before further planning edits; retain history and unresolved operations.'}
            for name, count, limit in collections if count >= limit * .9]

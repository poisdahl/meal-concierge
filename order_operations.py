"""Delivery and protected checkout/order state transitions.

Application owns shared state and locks; these methods run on that same instance.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import menu_planning as mp
from datetime import date, datetime, timedelta
import hashlib
import math
import re
import secrets
import time
from typing import Any, Mapping
import unicodedata
from zoneinfo import ZoneInfo
import delivery_choices
import checkout_retirement
import unattributed_closure
import retail_order_evidence as retail_evidence
from retail_history import complete_history, MAX_CANDIDATES
import meny_order_review
from core import require_checkout_evidence_reader, require_managed_recovery_reader, require_unattributed_closure_reader
import manual_delivery
from oda_browser import (ODA_CHECKOUT_AMOUNT_KEYS, OdaCheckoutMismatchError, OdaCheckoutQuoteMismatchError,
                         RecoveryClickNotDispatchedError,
                         _oda_checkout_amounts_minor,
                         delivery_signature as oda_delivery_signature,
                         require_order_binding)
from core import CancellationPreconditionError, CheckoutPreconditionError, HouseholdError, cart_contents, cart_summary, checkout_payment_settings, cheapest_delivery_slot, delivery_candidate_digest, delivery_price_display, validate_delivery_slot
from retail_mcp import RetailPreDispatchError, _retail_timestamp, retail_cart_delivery_matches_slot, oda_cart_delivery_window, retail_delivery_slot_date
from meny import MENY_ORDER_TIMEOUT, MENY_READ_TIMEOUT, MenyOrderChangeDispatchError, meny_checkout_reviews_match, meny_delivery_list_price_display
from planning_assessment import assess_menu
from service_common import (
    CANCELLATION_OPERATION_TIMEOUT,
    MENY_CHECKOUT_OPERATION_TIMEOUT,
    MENY_VIPPS_EXPIRY_BUFFER,
    SCHEDULE_OCCURRENCE_LEASE,
    SCHEDULE_WEEKDAYS,
    UNRESOLVED_CHECKOUT_STATUSES,
    bounded_limit,
    canonical,
    checkout_intent_signature,
    delivery_matches,
    email_job_provider,
    expired_awaiting_confirmation,
    independent_cancellation_review,
    meny_checkout_duplicate_risk,
    meny_display_day,
    meny_order_matches_checkout,
    money_cents,
    oda_order_address_identity,
    oda_order_matches_addition,
    oda_order_quantities,
    order_matches_checkout,
    require_provider_identity,
    safe_order_id,
    scheduled_occurrence,
    scheduler_settings_digest,
    unbound_cancellation_review,
    validate_schedule
)


DELIVERY_SNAPSHOT_TIMEOUT = 15.0
CHECKOUT_REVIEW_TTL = timedelta(minutes=20)


ODA_VIPPS_ORDER_BINDING_SOURCES = frozenset({
    "oda_checkout_pay_response",
    "oda_reconciled_exact_order",
    "oda_retry_available_page",
})


from payment_attempts import (
    VIPPS_REJECTIONS, archived_expiry_matches, declined_card_switch, unobserved_card_recovery, vipps_context_digest,
    can_discard_expired_review, confirmation_deadline_expired, current_review as checkout_review,
    checkout_payment_closed, switch_closes_active_attempt, unclosed_vipps_dispatch, vipps_expiry_proven,
    attempt_approved, meny_retry_decision, oda_page_bound_before_retry, oda_tracking_conflict,
    oda_retirement_review, payment_approval_recorded, retained_payment_attempts, review_method,
)

class OrderOperations:
    managed_recovery = True

    @staticmethod
    def _addition_payment_summary(pending, attempt):
        summary = deepcopy(pending["summary"])
        if pending.get("order_change") and isinstance(attempt, Mapping):
            context = attempt.get("vipps_request_context") or {}
            charge = context.get("provider_charge_minor")
            total = money_cents(summary.get("total"))
            if type(charge) is int and total is not None and 0 < charge <= total:
                summary["provider_charge_total"] = charge / 100
        return summary

    @staticmethod
    def _vipps_context_matches(context, pending, order_id, *, child=False):
        if (not isinstance(context, Mapping)
                or "pay_response_order_id" in context and (child or pending.get("order_change"))
                or context.get("order_id") != (order_id if child or pending.get("order_change") else None)
                or type(context.get("expected_total")) is not int
                or context["expected_total"] != money_cents(pending["summary"].get("total"))):
            return False
        charge = context.get("provider_charge_minor")
        if charge is None:
            return True  # Existing exact-amount journals retain their original contract.
        attempt = pending.get("recovery") if child else None
        frozen_charge = ((attempt.get("browser_review") or {}).get("provider_charge_minor")
                         if isinstance(attempt, Mapping) else None)
        target = (((attempt.get("payment_switch") or {}).get("target") or {})
                  if isinstance(attempt, Mapping) else {})
        return (bool(pending.get("order_change")) and type(charge) is int
                and 0 < charge <= context["expected_total"]
                and isinstance(context.get("payment_id"), str)
                and re.fullmatch(r"[1-9][0-9]*", context["payment_id"]) is not None
                and isinstance(context.get("order_change_id"), str)
                and re.fullmatch(r"[1-9][0-9]*", context["order_change_id"]) is not None
                and (not child or frozen_charge == charge)
                and (not target or target.get("order_change_id") == context["order_change_id"]))

    @staticmethod
    def _checkout_cancellation_digest(pending):
        return hashlib.sha256(canonical(pending).encode()).hexdigest()

    def _exact_checkout_order_for_cancellation(self, pending, order_id, deadline):
        """Bind an order to the frozen checkout, regardless of payment status."""
        if (self.provider != "oda" or not isinstance(pending, Mapping)
                or pending.get("automatic_checkout")
                or pending.get("unpaid_order_id") not in {None, order_id}):
            raise HouseholdError("Cancellation requires the exact pending Oda order")
        change = pending.get("order_change")
        if change:
            if (not isinstance(change, Mapping) or change.get("order_id") != order_id
                    or change.get("kind") not in {None, "addition"}
                    or change.get("requested_delivery") or change.get("delivery_only")
                    or not pending.get("summary", {}).get("items")
                    or (money_cents(pending["summary"].get("total")) or 0) <= 0
                    or canonical(self.store.read().get("order_change")) != canonical(change)):
                raise HouseholdError("Cancellation requires the exact pending Oda addition")
        elif pending.get("unpaid_order_id") != order_id:
            raise HouseholdError("Cancellation requires the exact pending Oda order")
        elif self.managed_recovery and retail_evidence.incomplete_baseline(pending, self.provider):
            raise HouseholdError("Cancellation requires independent evidence for this incomplete order history")
        elif self.managed_recovery and retail_evidence.conflicts(pending, order_id):
            raise HouseholdError("Cancellation conflicts with retained checkout evidence")
        elif self.managed_recovery and retail_evidence.inferred_identity(pending):
            excluded = retail_evidence.listed_ids(pending["orders_before"]) | retail_evidence.prior_ids(
                self.store.read(), pending)
            history = self.provider_client.call("get_orders", {"page": 1, "size": 20}, deadline=deadline)
            history = self._checkout_candidate_history(pending, history, excluded, deadline)
            candidates = self._remaining_checkout_orders(pending, history, excluded, deadline)
            if candidates != {order_id}:
                self._remember_checkout_candidates(pending, retail_evidence.outstanding(pending) | candidates)
                raise HouseholdError("Reconcile all possible orders before cancelling the inferred order")
        child = pending.get("recovery")
        if isinstance(child, Mapping) and child.get("order_id") != order_id:
            raise HouseholdError("The recovery belongs to another order")
        current = self._orders({"action": "get", "order_id": order_id, "_deadline": deadline})
        order = current["order"]
        require_provider_identity(order, order_id)
        require_provider_identity(current["tracking"], order_id, tracking=True)
        if change:
            expected_binding = require_order_binding(change.get("binding"))
            if canonical(require_order_binding(pending["browser_review"].get("binding"))) != canonical(expected_binding):
                raise HouseholdError("The addition account differs from the original order")
            original = change["before"]["order"]
            if not (oda_order_matches_addition(original, order, {"items": [], "total": 0}, provider="oda")
                    or oda_order_matches_addition(original, order, pending["summary"], provider="oda")):
                raise HouseholdError("The merchant order differs from the pending addition")
        else:
            delivery = pending["summary"]["delivery"]
            expected_binding = require_order_binding({
                "account_reference_digest": pending["browser_review"].get("account_reference_digest"),
                "receipt_address": delivery["address"],
            })
            addressed = order if "deliveryAddress" in order or "delivery_address" in order else {
                **order, "deliveryAddress": delivery["address"]}
            if not order_matches_checkout(addressed, pending["summary"], provider="oda"):
                raise HouseholdError("The merchant order differs from the pending checkout")
        observed_binding = self.browser.read_order_binding(
            order_id, order, deadline=deadline, expected_binding=expected_binding)
        if canonical(require_order_binding(observed_binding)) != canonical(expected_binding):
            raise HouseholdError("The merchant account differs from the pending checkout")
        return current

    @staticmethod
    def _checkout_attempt_for_abort(pending, confirmation_id):
        child = pending.get("recovery")
        attempt = checkout_review(pending)
        if (attempt.get("confirmation_id") != confirmation_id
                or attempt.get("status") not in {"clicking", "uncertain", "awaiting_user_payment"}):
            raise HouseholdError("Use the exact current dispatched checkout confirmation")
        return attempt

    def _archive_cancelled_checkout(self, state, pending, order_id):
        """Close both confirmation IDs only after exact merchant cancellation."""
        if canonical(state.get("pending_checkout")) != canonical(pending):
            raise HouseholdError("The checkout changed while closing the cancelled order")
        for attempt in (pending, pending.get("recovery")):
            if not isinstance(attempt, Mapping):
                continue
            confirmation_id = attempt["confirmation_id"]
            terminal = {
                "confirmed": False, "cancelled": True, "order_id": order_id,
                "confirmation_id": confirmation_id, "retry_allowed": False,
                "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"},
                "next": "The exact merchant order is cancelled. Do not confirm or retry this payment.",
            }
            self._store_protected_result(state, confirmation_id, "checkout", terminal,
                                         target_id=order_id,
                                         intent_signature=checkout_intent_signature(pending["summary"]))
            state["protected_results"][confirmation_id]["cancelled_attempt"] = deepcopy(attempt)
        if pending.get("order_change"):
            if canonical(state.get("order_change")) != canonical(pending["order_change"]):
                raise HouseholdError("The order change changed while closing the cancelled order")
            state["order_change"] = None
        else:
            self._release_detached_checkout_usage(state, pending)
        state["pending_checkout"] = None

    @staticmethod
    def _menu_usage_still_active(state, menu_id):
        current = state.get("menu")
        if not isinstance(current, Mapping):
            return False
        if current.get("menu_id") == menu_id:
            return True
        owners = current.get("slot_owners") or {}
        return isinstance(owners, Mapping) and menu_id in owners.values()

    def _release_detached_checkout_usage(self, state, pending):
        menu = pending.get("menu")
        if not isinstance(menu, Mapping):
            return
        if ((pending.get("summary") or {}).get("menu_attribution")
                or self._checkout_menu_attribution(menu, pending.get("cart_plan"))) != "menu_bound":
            return
        self._release_detached_menu_usage(state, menu)

    def _release_detached_menu_usage(self, state, menu):
        owners = {menu.get("menu_id")}
        owners.update((menu.get("slot_owners") or {}).values())
        for menu_id in owners - {None}:
            if self._menu_usage_still_active(state, menu_id):
                continue
            usage = state.get("recipe_usage", {}).get(menu_id)
            if (isinstance(usage, dict) and usage.get("status") == "planned"
                    and not usage.get("order_id")):
                usage["status"] = "cancelled"
                usage["updated_at"] = self._now().isoformat()

    def _cancellation_checkout_guard(self, state, cancellation):
        checkout = state.get("pending_checkout")
        digest = cancellation.get("checkout_digest")
        if digest is None:
            if (checkout or {}).get("status") in UNRESOLVED_CHECKOUT_STATUSES:
                raise HouseholdError("reconcile the pending checkout before cancelling an order")
            return None
        if (not isinstance(checkout, Mapping)
                or self._checkout_cancellation_digest(checkout) != digest
                or (checkout.get("recovery") or checkout).get("confirmation_id") != cancellation.get("checkout_confirmation_id")
                or checkout.get("unpaid_order_id") not in ({None, cancellation.get("order_id")} if checkout.get("order_change") else {cancellation.get("order_id")})
                or (checkout.get("order_change") and
                    (canonical(state.get("order_change")) != canonical(checkout["order_change"])
                     or self._checkout_cancellation_digest(state.get("order_change")) != cancellation.get("order_change_digest")))
                or (not checkout.get("order_change") and not checkout_payment_closed(checkout))):
            raise HouseholdError("the bound payment changed before order cancellation")
        return checkout

    def _delivery_price_review(self, summary, change):
        """One authorization rule; adapters supply actual full-order totals."""
        requested = change.get("requested_delivery") if change else None
        if not requested:
            return None
        original = change["before"]["order"]
        currency = "SEK" if self.provider == "mathem" else "NOK"
        before = money_cents(original.get("order_total") if self.provider == "meny" else original.get("grossAmount"))
        payable = money_cents(summary.get("total"))
        if self.provider == "meny":
            after = payable
            # MENY reviews show the full new order total; this is not evidence
            # of a new charge. Match the original goods independently of it.
            unchanged = {**summary, "total": original.get("grossAmount"),
                         "delivery": {"display": original.get("deliverySlotDisplay")}}
            if not meny_order_matches_checkout(original, unchanged):
                raise HouseholdError("A delivery-only change must preserve the original MENY goods")
        else:
            amounts = summary.get("order_amounts")
            keys = ("original_minor", "original_count", "combined_minor", "combined_count", "payable_minor")
            if not isinstance(amounts, Mapping) or any(type(amounts.get(k)) is not int or (k != "payable_minor" and amounts[k] < 0) for k in keys):
                raise HouseholdError("Delivery change requires verified original, final and payable order totals")
            payable = amounts["payable_minor"]
            if (original.get("currency") != currency or amounts["original_minor"] != before
                    or isinstance(summary.get("total"), bool) or summary.get("total") != payable / 100
                    or amounts["original_count"] != amounts["combined_count"]):
                raise HouseholdError("Delivery change amounts or original goods do not match")
            after = amounts["combined_minor"]
        if before is None or after is None or payable is None:
            raise HouseholdError("Delivery change requires exact full order totals, including fees and discounts")
        maximum = requested.get("max_total_ore")
        covered = after <= before or (maximum is not None and after <= maximum)
        return {"currency": currency, "original_total_ore": before, "new_total_ore": after,
                "difference_ore": after - before, "payable_ore": payable,
                "max_total_ore": maximum, "confirmation_required": not covered,
                "authorization": "requested_window" if after <= before else "price_limit" if covered else "required"}

    @staticmethod
    def _payment_evidence(tracking_status=None):
        # Merchant fulfillment status is not bank authorization/capture evidence.
        return {'provider_status': tracking_status, 'source': 'order_tracking' if tracking_status else None,
                'authorization': 'unknown', 'charge': 'unknown'}

    @staticmethod
    def _protected_result_view(result, kind):
        value = deepcopy(dict(result))
        if kind == 'checkout' and value.get('confirmed'):
            value.setdefault('payment', OrderOperations._payment_evidence(value.get('tracking_status')))
        elif kind == 'cancellation' and value.get('cancelled'):
            value.setdefault('payment_resolution', {'authorization_release': 'unknown', 'refund': 'unknown'})
        return value

    @staticmethod
    def _abandoned_order_ids(state: Mapping[str, Any]) -> set[str]:
        records = state.get("protected_results")
        if not isinstance(records, Mapping):
            return set()
        return {
            str(record["result"]["order_id"])
            for record in records.values()
            if (
            isinstance(record, Mapping)
            and record.get("kind") == "checkout"
            and isinstance(record.get("result"), Mapping)
            and (record["result"].get("abandoned_unpaid") is True
                 or record["result"].get("retired_locally") is True)
            and isinstance(record["result"].get("order_id"), str)
            and record.get("target_id") == record["result"]["order_id"]
            )
        }

    @classmethod
    def _order_was_abandoned(cls, state: Mapping[str, Any], order_id: str) -> bool:
        return order_id in cls._abandoned_order_ids(state)

    def _guard_scheduled_context(self, state, context):
        if context is None:
            return
        row = state["occurrences"].get(context["occurrence"])
        if not isinstance(row, Mapping) or row.get("attempt_id") != context["attempt_id"]:
            raise HouseholdError("scheduled worker attempt is stale")
        if context.get("manual") is True:
            return
        self._require_weekly_scheduler(state, context["scheduler"])
        if (not state["schedule"].get("enabled")
                or scheduler_settings_digest(state["schedule"]) != context["settings_digest"]):
            raise HouseholdError("scheduled settings changed while the worker was running")

    def _pending_scheduler_guard(self, state, pending):
        if (pending.get("scheduler_context") or {}).get("manual") is True:
            self._guard_scheduled_context(state, pending["scheduler_context"])
            return
        if pending.get("automatic_checkout", bool(pending.get("occurrence"))):
            context = pending.get("scheduler_context")
            if context is None and self._scheduler_owner(state):
                raise HouseholdError("original automatic checkout has no managed scheduler identity")
            self._guard_scheduled_context(state, context)

    def _weekly_attempt_status(self, state, context, status):
        try:
            self._guard_scheduled_context(state, context)
        except HouseholdError:
            return False
        row = state["occurrences"][context["occurrence"]]
        if row.get("status") != "completed":
            row["status"] = status
        return True

    @contextmanager
    def _delivery_selection(self, request, deadline):
        """Track uncertainty through the reply, readback and local recording."""
        attempted = False

        def select(arguments, claim=None):
            nonlocal attempted
            self._claim_delivery_selection(request, claim)
            try:
                if claim and datetime.fromisoformat(claim["cutoff_at"]) <= self._now():
                    raise RetailPreDispatchError("The delivery cutoff passed before dispatch")
                attempted = True
                return self.provider_client.call("select_delivery_slot", arguments, deadline=deadline)
            except RetailPreDispatchError:
                attempted = False
                if claim:
                    manual_delivery.release_unsent(self.store, claim)
                self._record_scheduled_effect(request.get("_scheduler_context"), "not_dispatched")
                raise
            except Exception:
                self._record_scheduled_effect(request.get("_scheduler_context"), "uncertain")
                raise

        try:
            yield select
        except HouseholdError as exc:
            if attempted:
                exc.outcome_unknown = True
            raise

    def _claim_delivery_selection(self, request, claim):
        context = request.get("_scheduler_context")
        with self.store.locked() as state:
            if self._unresolved_scheduled_effects(state):
                raise HouseholdError("reconcile the original scheduled delivery selection before another selection")
            if state.get("pending_delivery_selection"):
                raise HouseholdError("reconcile the original delivery selection before another selection")
            if claim:
                manual_delivery.claim_selection(state, claim)
            if context is not None:
                self._guard_scheduled_context(state, context)
                state["occurrences"][context["occurrence"]]["delivery_effect"] = {
                    "attempt_id": context["attempt_id"], "provider": self.provider,
                    "slot_ref": request["slot_ref"], "state": "dispatching",
                }

    def _record_scheduled_effect(self, context, outcome, selected=None):
        if context is None:
            return
        with self.store.locked() as state:
            row = state["occurrences"].get(context["occurrence"])
            effect = row.get("delivery_effect") if isinstance(row, Mapping) else None
            if not isinstance(effect, dict) or effect.get("attempt_id") != context["attempt_id"]:
                raise HouseholdError("original scheduled delivery effect is unavailable")
            if selected is not None and selected["slot_ref"] != effect["slot_ref"]:
                raise HouseholdError("selected delivery does not match the original scheduled effect")
            if effect.get("state") != "resolved":
                effect["state"] = outcome
                if selected is not None:
                    effect["selected"] = deepcopy(selected)

    def _reconcile_scheduled_delivery(self, request):
        occurrence = request.get("occurrence")
        if not isinstance(occurrence, str) or not occurrence:
            raise HouseholdError("reconciliation requires the original scheduled occurrence")
        deadline = request.get("_deadline") or time.monotonic() + 240
        with self._browser_operation(deadline):
            with self.store.locked() as state:
                row = state["occurrences"].get(occurrence)
                effect = deepcopy(row.get("delivery_effect")) if isinstance(row, Mapping) else None
                if ((state.get("pending_checkout") or {}).get("status") in UNRESOLVED_CHECKOUT_STATUSES
                        and isinstance(effect, Mapping) and effect.get("state") not in {"resolved", "not_dispatched"}):
                    raise HouseholdError("reconcile the protected checkout before reading delivery selection")
            if not isinstance(effect, Mapping) or effect.get("provider") != self.provider:
                raise HouseholdError("no original delivery effect for this provider occurrence")
            if effect.get("state") == "not_dispatched":
                return {"resolved": True, "occurrence": occurrence, "dispatched": False, "retry_allowed": False}
            if effect.get("state") == "resolved":
                return {"resolved": True, "occurrence": occurrence, "retry_allowed": False}
            dates = None
            reference = effect["slot_ref"]
            if self.provider in {"oda", "mathem"} and reference.startswith(f"{self.provider}:"):
                dates = [retail_delivery_slot_date(reference, provider=self.provider)]
            selected = [slot for slot in self._normalized_provider_slots(
                dates, deadline=deadline, require_selected=self.provider == "mathem") if slot["selected"]]
            if len(selected) != 1 or selected[0]["slot_ref"] != reference:
                return {"resolved": False, "occurrence": occurrence, "retry_allowed": False}
            self._record_scheduled_effect({"occurrence": occurrence, "attempt_id": effect["attempt_id"]}, "resolved", selected[0])
            return {"resolved": True, "occurrence": occurrence, "retry_allowed": False, "selected": selected[0]}

    @staticmethod
    def _find_delivery_slot(value: Any, slot_id: Any) -> dict[str, Any] | None:
        if isinstance(value, Mapping):
            candidate_id = value.get("id", value.get("slot_id", value.get("deliverySlotId")))
            if candidate_id is not None and str(candidate_id) == str(slot_id):
                display = value.get("name", value.get("display", value.get("description")))
                if isinstance(display, str) and display.strip():
                    return {"slot_id": candidate_id, "display": display.strip()}
            for child in value.values():
                if found := OrderOperations._find_delivery_slot(child, slot_id):
                    return found
        elif isinstance(value, list):
            for child in value:
                if found := OrderOperations._find_delivery_slot(child, slot_id):
                    return found
        return None

    @staticmethod
    def _delivery_scope(state: Mapping[str, Any], cart: Mapping[str, Any] | None = None) -> dict[str, str | None]:
        raw_cart_id = None
        if isinstance(cart, Mapping):
            raw_cart_id = cart.get("id", cart.get("cartId", cart.get("cart_id")))
        order_change = state.get("order_change")
        pending = state.get("pending_checkout")
        return {
            "cart_id": str(raw_cart_id)[:128] if raw_cart_id not in {None, ""} else None,
            "order_id": str(order_change.get("order_id"))[:128] if isinstance(order_change, Mapping) and order_change.get("order_id") else None,
            "occurrence": str(pending.get("occurrence"))[:128] if isinstance(pending, Mapping) and pending.get("occurrence") else None,
        }

    def _record_delivery_selection(
        self,
        slot: Mapping[str, Any],
        *,
        origin: str,
        candidate_digest: str | None,
        baseline: Mapping[str, Any],
        cart: Mapping[str, Any] | None = None,
        occurrence: str | None = None,
        scheduler_context: Mapping[str, Any] | None = None,
    ) -> None:
        normalized = validate_delivery_slot(slot)
        if origin not in {"explicit", "cheapest"}:
            raise HouseholdError("delivery selection origin is invalid")
        if candidate_digest is not None and (
            not isinstance(candidate_digest, str)
            or re.fullmatch(r"[a-f0-9]{64}", candidate_digest) is None
        ):
            raise HouseholdError("delivery candidate digest is invalid")
        observation = {
            "provider": self.provider,
            "scope": {
                **self._delivery_scope(baseline, cart),
                **({"occurrence": occurrence} if occurrence else {}),
            },
            "origin": origin,
            "slot": normalized,
            "candidate_digest": candidate_digest,
            "observed_at": self._now().isoformat(),
        }
        with self.store.locked() as state:
            self._guard_scheduled_context(state, scheduler_context)
            if canonical(state.get("order_change")) != canonical(baseline.get("order_change")):
                raise HouseholdError("order change state changed while recording delivery")
            state["delivery_selection"] = observation

    def _delivery_observation_applies(
        self,
        observation: Any,
        state: Mapping[str, Any],
        *,
        cart: Mapping[str, Any] | None,
        occurrence: str | None,
    ) -> bool:
        if not isinstance(observation, Mapping) or observation.get("provider") != self.provider:
            return False
        scope = observation.get("scope")
        if not isinstance(scope, Mapping):
            return False
        current = self._delivery_scope(state, cart)
        if scope.get("cart_id") != current["cart_id"] or scope.get("order_id") != current["order_id"]:
            return False
        if scope.get("occurrence") not in {None, occurrence}:
            return False
        if self.provider in {"oda", "mathem"}:
            if cart is None:
                return False
            cart_delivery = self._delivery_cart_summary(cart).get("delivery")
            observed_slot = observation.get("slot")
            if cart_delivery is None or observed_slot is None:
                return False
            if not self._cart_delivery_matches_slot(
                cart_delivery, observed_slot, provider=self.provider,
            ):
                return False
        return True

    def _delivery_cart_summary(self, cart):
        native = getattr(self.provider_client, "delivery_cart_summary", None)
        return native(cart) if callable(native) else cart_summary(cart)

    def _cart_delivery_window(self, delivery, *, today=None):
        native = getattr(self.provider_client, "cart_delivery_window", None)
        return native(delivery, today=today) if callable(native) else oda_cart_delivery_window(delivery, today=today)

    def _cart_delivery_matches_slot(self, delivery, slot, *, provider=None, today=None):
        native = getattr(self.provider_client, "cart_delivery_matches_slot", None)
        return (native(delivery, slot, today=today) if callable(native)
                else retail_cart_delivery_matches_slot(delivery, slot, provider=provider or self.provider, today=today))

    @staticmethod
    def _same_delivery_identity(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
        keys = ("slot_ref", "provider_slot_id", "start_at", "end_at")
        return all(left.get(key) == right.get(key) for key in keys)

    @staticmethod
    def _delivery_slot_date(slot: Mapping[str, Any]) -> str:
        normalized = validate_delivery_slot(slot)
        return datetime.fromisoformat(
            normalized["start_at"].replace("Z", "+00:00")
        ).astimezone(ZoneInfo("Europe/Oslo")).date().isoformat()

    def _normalized_provider_slots(
        self,
        dates: list[str] | None = None,
        *,
        deadline: float | None = None,
        address_id: Any = None,
        allow_recovery: bool = False,
        display_metadata: dict[str, str] | None = None,
        require_selected: bool = False,
        availability: list[dict[str, Any]] | None = None,
        checked_dates: list[str] | None = None,
        stop_on_offer: datetime | None = None,
        picker_selection: dict | None = None,
        booking_cutoffs: dict | None = None,
        for_booking: bool = False,
    ) -> list[dict[str, Any]]:
        batch_dates = (
            self.provider == "meny" and not require_selected and address_id is None
            and len(dates or ()) > 1
            and getattr(self.provider_client, "supports_delivery_date_batch", False) is True
        )
        if booking_cutoffs is None:
            booking_cutoffs = {}
        calls = [None] if batch_dates else dates or [None]
        slots: list[dict[str, Any]] = []
        for delivery_date in calls:
            arguments = {"delivery_date": delivery_date} if delivery_date else {}
            if batch_dates:
                arguments["delivery_dates"] = dates
            if address_id is not None:
                arguments["delivery_address_id"] = address_id
            if self.provider == "meny":
                if require_selected:
                    arguments["require_selected"] = True
                if picker_selection is not None and getattr(self.provider_client, "supports_picker_selection", False) is True:
                    arguments["include_current"] = True
                result = self.provider_client.call(
                    "get_delivery_slots", arguments, deadline=deadline, allow_recovery=allow_recovery,
                )
            else:
                result = self.provider_client.call("get_delivery_slots", arguments, deadline=deadline)
            raw_slots = result.get("slots") if isinstance(result, Mapping) else None
            if not isinstance(raw_slots, list):
                raise HouseholdError(f"{self.provider.upper()} delivery slots are not normalized")
            normalized_call = [validate_delivery_slot(slot) for slot in raw_slots]
            # A full reservation is evidence only when verifying a selection.
            # Never offer it in calendars or use it to initiate a booking.
            held_supported = self.provider == "mathem" or self.provider == "oda" and self.managed_recovery
            if held_supported and require_selected and result.get("current_selected") is not None:
                held = validate_delivery_slot(result["current_selected"])
                if (not held["selected"] or not held["slot_ref"].startswith(self.provider + ":")
                        or any(slot["selected"] or slot["slot_ref"] == held["slot_ref"] for slot in normalized_call)):
                    raise HouseholdError("Selected delivery slot is ambiguous")
                normalized_call.append(held)
            scoped = dates if batch_dates else [delivery_date]
            if for_booking:
                # Some adapters only report a timestamp per slot. Always bind
                # those timestamps to this read, not just the requested weekday.
                if dates and ((result.get("delivery_date") is not None and result["delivery_date"] not in scoped)
                              or any(self._delivery_slot_date(slot) not in scoped for slot in normalized_call)):
                    raise HouseholdError("delivery slots do not match the requested dates")
            if for_booking or checked_dates is not None:
                cutoffs = result.get("booking_cutoffs", {})
                if not isinstance(cutoffs, Mapping):
                    raise HouseholdError("invalid delivery booking cutoffs")
                for ref, value in cutoffs.items():
                    _, cutoff = _retail_timestamp(value)
                    if booking_cutoffs.setdefault(ref, cutoff) != cutoff:
                        raise HouseholdError("conflicting delivery booking cutoffs")
            if checked_dates is not None:
                reported = result.get("availability")
                ref_prefix = getattr(self.provider_client, "delivery_option_ref_prefix", self.provider + ":")
                if (result.get("provider") != self.provider
                        or (self.provider in {"oda", "mathem"} and result.get("delivery_date") != delivery_date)
                        or (isinstance(reported, Mapping) and reported.get("date") not in scoped)
                        or any(not slot["slot_ref"].startswith(ref_prefix)
                               or self._delivery_slot_date(slot) not in scoped for slot in normalized_call)):
                    raise HouseholdError("delivery options did not match the requested store and dated calendar")
                checked_dates.extend(scoped)
                if picker_selection is not None and "picker_selected" in result:
                    current = result["picker_selected"]
                    if current is not None:
                        current = validate_delivery_slot(current)
                        if not current["selected"] or not current["slot_ref"].startswith(ref_prefix):
                            raise HouseholdError("the current picker selection is ambiguous")
                    if "slot" in picker_selection and picker_selection["slot"] != current:
                        raise HouseholdError("the current delivery selection changed between calendar reads")
                    picker_selection["slot"] = current
            if availability is not None and isinstance(result.get("availability"), Mapping):
                availability.append(deepcopy(result["availability"]))
            if display_metadata is not None:
                raw_display = result.get("display") if isinstance(result, Mapping) else None
                if self.provider == "meny" and (
                    not isinstance(raw_display, Mapping)
                    or set(raw_display) != {slot["slot_ref"] for slot in normalized_call}
                ):
                    raise HouseholdError("MENY delivery display metadata is unavailable")
                if isinstance(raw_display, Mapping):
                    for slot in normalized_call:
                        reference = slot["slot_ref"]
                        label = raw_display.get(reference)
                        if (
                            not isinstance(label, str)
                            or not label.strip()
                            or len(label.encode("utf-8")) > 500
                        ):
                            raise HouseholdError("provider delivery display metadata is invalid")
                        normalized_label = " ".join(label.split())
                        previous = display_metadata.get(reference)
                        if previous is not None and previous != normalized_label:
                            raise HouseholdError("provider returned conflicting delivery display metadata")
                        display_metadata[reference] = normalized_label
            slots.extend(normalized_call)
            if (stop_on_offer is not None and len(checked_dates) >= 2
                    and any(not slot["selected"] and (slot["slot_ref"] not in booking_cutoffs or booking_cutoffs[slot["slot_ref"]] > self._now())
                            and datetime.fromisoformat(slot["start_at"].replace("Z", "+00:00")).timestamp() > stop_on_offer.timestamp()
                            for slot in slots)):
                break
        unique: dict[str, dict[str, Any]] = {}
        for slot in slots:
            reference = slot["slot_ref"]
            if reference in unique and canonical(unique[reference]) != canonical(slot):
                raise HouseholdError("provider returned conflicting delivery slot references")
            unique[reference] = slot
        return list(unique.values())

    @staticmethod
    def _booking_closed(slot, cutoffs, instant):
        cutoff = cutoffs.get(slot["slot_ref"])
        return cutoff is not None and cutoff <= instant

    def _scheduled_slots(self, dates, *, deadline=None, allow_recovery=False):
        cutoffs = {}
        slots = self._normalized_provider_slots(
            dates, deadline=deadline, allow_recovery=allow_recovery,
            for_booking=True, booking_cutoffs=cutoffs)
        now = self._now()
        return [slot for slot in slots
                if not self._booking_closed(slot, cutoffs, now)
                and datetime.fromisoformat(slot["start_at"].replace("Z", "+00:00")) > now]

    @staticmethod
    def _scheduled_delivery_dates(schedule: Mapping[str, Any], occurrence: str) -> list[str]:
        preference = schedule["delivery"]
        # Selection and every revalidation share the original local due date.
        try:
            day = SCHEDULE_WEEKDAYS[str(schedule["weekday"]).casefold()] + 1
            local_day = date.fromisoformat(f"{occurrence}-{day}")
        except (KeyError, ValueError) as exc:
            raise HouseholdError("invalid delivery occurrence or schedule weekday") from exc
        weekday = str(preference.get("weekday") or "").casefold()
        if weekday:
            offset = (SCHEDULE_WEEKDAYS[weekday] - local_day.weekday()) % 7
            return [(local_day + timedelta(days=offset)).isoformat()]
        return [(local_day + timedelta(days=offset)).isoformat() for offset in range(7)]

    def _scheduled_delivery_choice(
        self,
        schedule: Mapping[str, Any],
        *,
        occurrence: str,
        deadline: float | None,
        scheduler_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        preference = schedule["delivery"]
        state = self.store.read()
        scope_cart = (
            self.provider_client.call("get_cart", {}, deadline=deadline)
            if self.provider == "meny"
            else self.provider_client.call("get_cart", {}, deadline=deadline)
        )
        if self.provider == "oda" and state.get("version") == unattributed_closure.READER:
            checkout_retirement.guard_unattributed_basket(state, cart_contents(scope_cart), state.get("cart_plan"))
        observation = state.get("delivery_selection")
        applicable = self._delivery_observation_applies(
            observation, state, cart=scope_cart, occurrence=occurrence,
        )
        cart_delivery = self._delivery_cart_summary(scope_cart).get("delivery") if self.provider in {"oda", "mathem"} else None
        current_dates = None
        if applicable and isinstance(observation.get("slot"), Mapping):
            current_dates = [self._delivery_slot_date(observation["slot"])]
        elif self.provider == "oda" and isinstance(cart_delivery, Mapping):
            oda_today = self._now().astimezone(ZoneInfo("Europe/Oslo")).date()
            current_dates = [self._cart_delivery_window(cart_delivery, today=oda_today)["date"]]
        # Preserve a verified hold when we intend to keep it. An automatic
        # cheapest comparison still requires a complete bookable calendar.
        keep_current = not applicable or observation.get("origin") == "explicit" or preference["strategy"] == "keep_selected"
        cutoffs = {}
        current_slots = self._normalized_provider_slots(
            current_dates, deadline=deadline, require_selected=self.provider in {"oda", "mathem"} and keep_current,
            for_booking=True, booking_cutoffs=cutoffs)
        selected = [slot for slot in current_slots if slot["selected"]]
        if len(selected) > 1:
            raise HouseholdError("provider-selected delivery is ambiguous")
        selected_slot = selected[0] if selected else None
        if self.provider in {"oda", "mathem"}:
            if isinstance(cart_delivery, Mapping):
                if (
                    selected_slot is None
                    or not self._cart_delivery_matches_slot(cart_delivery, selected_slot, provider=self.provider)
                ):
                    raise HouseholdError("Cart and selected delivery listing disagree")
            elif selected_slot is not None:
                raise HouseholdError("Cart and selected delivery listing disagree")
        if selected_slot is not None and (
            keep_current and self._booking_closed(selected_slot, cutoffs, self._now())
            or manual_delivery.managed_hold_closed(self, state, scope_cart, selected_slot)
        ):
            return {"ready": False, "reason": "selected delivery booking cutoff has passed", "candidates": []}
        if selected_slot is not None and not applicable:
            return {
                "ready": True,
                "origin": "external",
                "selected": selected_slot,
                "price_display": delivery_price_display(selected_slot),
            }
        if applicable:
            observed_slot = observation.get("slot")
            if (
                selected_slot is None
                or not isinstance(observed_slot, Mapping)
                or not self._same_delivery_identity(
                    selected_slot, validate_delivery_slot(observed_slot),
                )
            ):
                raise HouseholdError("provider delivery and local selection provenance disagree")
            if keep_current:
                self._record_delivery_selection(
                    selected_slot,
                    origin=str(observation["origin"]),
                    candidate_digest=observation.get("candidate_digest"),
                    baseline=state,
                    cart=scope_cart,
                    occurrence=occurrence,
                    scheduler_context=scheduler_context,
                )
                return {
                    "ready": True,
                    "origin": observation["origin"],
                    "selected": selected_slot,
                    "price_display": delivery_price_display(selected_slot),
                }
        elif preference["strategy"] == "keep_selected":
            return {"ready": False, "reason": "select a delivery slot", "candidates": []}

        dates = self._scheduled_delivery_dates(schedule, occurrence)
        candidates = [
            slot for slot in self._scheduled_slots(dates, deadline=deadline)
            if delivery_matches(
                preference, slot, timezone_name=str(schedule["timezone"]),
            )
        ]
        rendered = [
            {"slot": slot, "price_display": delivery_price_display(slot)}
            for slot in candidates
        ]
        if not candidates:
            return {"ready": False, "reason": "no delivery slot satisfies the hard constraints", "candidates": []}
        if any(slot["price_kind"] != "exact" for slot in candidates):
            return {
                "ready": False,
                "reason": "eligible delivery prices are not all exact",
                "candidates": rendered,
            }
        digest = delivery_candidate_digest(candidates)
        winner = cheapest_delivery_slot(
            candidates,
            preferred_end=preference.get("preferred_end"),
            timezone_name=str(schedule["timezone"]),
        )
        if selected_slot is not None and self._same_delivery_identity(selected_slot, winner) and selected_slot["price_ore"] == winner["price_ore"]:
            self._record_delivery_selection(
                selected_slot,
                origin="cheapest",
                candidate_digest=digest,
                baseline=state,
                cart=scope_cart,
                occurrence=occurrence,
                scheduler_context=scheduler_context,
            )
            return {
                "ready": True,
                "origin": "cheapest",
                "selected": selected_slot,
                "candidate_digest": digest,
                "price_display": delivery_price_display(selected_slot),
            }
        selection_error = None
        try:
            result = self._delivery({
                "action": "select",
                "slot_ref": winner["slot_ref"],
                "_deadline": deadline,
                "_origin": "cheapest",
                "_candidate_digest": digest,
                "_occurrence": occurrence,
                "_defer_record": True,
                "_scheduler_context": scheduler_context,
            })
        except HouseholdError as exc:
            selection_error = exc
            result = None
            if scheduler_context is not None and scheduler_context.get("scheduler") is not None:
                # An attempted mutation with a lost outcome is reconciled
                # separately; a fresh read here must not silently retry it.
                raise
        verified = result.get("selected") if isinstance(result, Mapping) else None
        fresh_slots = self._scheduled_slots(dates, deadline=deadline)
        fresh_selected = [slot for slot in fresh_slots if slot["selected"]]
        fresh_candidates = [
            slot for slot in fresh_slots
            if delivery_matches(
                preference, slot, timezone_name=str(schedule["timezone"]),
            )
        ]
        if (
            len(fresh_selected) != 1
            or (selection_error is None and not isinstance(verified, Mapping))
            or (
                isinstance(verified, Mapping)
                and not self._same_delivery_identity(
                    fresh_selected[0], validate_delivery_slot(verified),
                )
            )
            or not fresh_candidates
            or any(slot["price_kind"] != "exact" for slot in fresh_candidates)
        ):
            raise HouseholdError(
                "automatic delivery selection failed and fresh provider state is not the exact winner"
                if selection_error is not None
                else "automatic delivery selection changed; inspect the provider selection"
            ) from selection_error
        fresh_digest = delivery_candidate_digest(fresh_candidates)
        fresh_winner = cheapest_delivery_slot(
            fresh_candidates,
            preferred_end=preference.get("preferred_end"),
            timezone_name=str(schedule["timezone"]),
        )
        if fresh_digest != digest or canonical(fresh_selected[0]) != canonical(fresh_winner):
            raise HouseholdError(
                "automatic delivery selection failed and fresh candidates do not prove the winner"
                if selection_error is not None
                else "automatic delivery candidates changed; inspect the provider selection"
            ) from selection_error
        verified = fresh_selected[0]
        fresh_scope_cart = (
            self.provider_client.call("get_cart", {}, deadline=deadline)
            if self.provider == "meny"
            else self.provider_client.call("get_cart", {}, deadline=deadline)
        )
        if self.provider in {"oda", "mathem"}:
            cart_delivery = cart_summary(fresh_scope_cart).get("delivery")
            if (
                not isinstance(cart_delivery, Mapping)
                or not self._cart_delivery_matches_slot(cart_delivery, verified, provider=self.provider)
            ):
                raise HouseholdError(
                    "automatic delivery selection is uncertain; provider cart and slots disagree"
                ) from selection_error
        if manual_delivery.managed_hold_closed(self, state, fresh_scope_cart, verified):
            raise HouseholdError("the selected delivery booking cutoff has passed")
        self._record_delivery_selection(
            verified,
            origin="cheapest",
            candidate_digest=fresh_digest,
            baseline=self.store.read(),
            cart=fresh_scope_cart,
            occurrence=occurrence,
            scheduler_context=scheduler_context,
        )
        if scheduler_context is not None:
            self._record_scheduled_effect(scheduler_context, "resolved", verified)
        return {
            "ready": True,
            "origin": "cheapest",
            "selected": validate_delivery_slot(verified),
            "candidate_digest": digest,
            "price_display": delivery_price_display(verified),
        }

    def _current_delivery_choice(
        self,
        *,
        occurrence: str | None,
        deadline: float | None,
        allow_recovery: bool = False,
        expected_slot: Mapping[str, Any] | None = None,
        scope_cart: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        state = self.store.read()
        if scope_cart is None:
            scope_cart = (
                self.provider_client.call(
                    "get_cart", {}, deadline=deadline, allow_recovery=allow_recovery,
                )
                if self.provider == "meny"
                else self.provider_client.call("get_cart", {}, deadline=deadline)
            )
        observation = state.get("delivery_selection")
        applicable = self._delivery_observation_applies(
            observation, state, cart=scope_cart, occurrence=occurrence,
        )
        target = expected_slot
        if target is None and applicable and isinstance(observation.get("slot"), Mapping):
            target = observation["slot"]
        cart_delivery = self._delivery_cart_summary(scope_cart).get("delivery") if self.provider in {"oda", "mathem"} else None
        dates = [self._delivery_slot_date(target)] if isinstance(target, Mapping) else None
        if dates is None and self.provider == "oda" and isinstance(cart_delivery, Mapping):
            oda_today = self._now().astimezone(ZoneInfo("Europe/Oslo")).date()
            dates = [self._cart_delivery_window(cart_delivery, today=oda_today)["date"]]
        cutoffs = {}
        selected = [
            slot for slot in self._normalized_provider_slots(
                dates, deadline=deadline, allow_recovery=allow_recovery, require_selected=True,
                for_booking=True, booking_cutoffs=cutoffs,
            )
            if slot["selected"]
        ]
        if self.provider in {"oda", "mathem"}:
            if isinstance(cart_delivery, Mapping):
                if (
                    len(selected) != 1
                    or not self._cart_delivery_matches_slot(cart_delivery, selected[0], provider=self.provider)
                ):
                    raise HouseholdError("Cart and selected delivery listing disagree")
            elif selected:
                raise HouseholdError("Cart and selected delivery listing disagree")
        if len(selected) != 1:
            raise HouseholdError("select one unambiguous provider delivery slot before checkout")
        slot = selected[0]
        if (cutoffs and self._booking_closed(slot, cutoffs, self._now())
                or manual_delivery.managed_hold_closed(self, state, scope_cart, slot)):
            raise HouseholdError("the selected delivery booking cutoff has passed")
        if applicable:
            observed_slot = observation.get("slot")
            if (
                not isinstance(observed_slot, Mapping)
                or not self._same_delivery_identity(
                    slot, validate_delivery_slot(observed_slot),
                )
            ):
                raise HouseholdError("provider delivery and local selection provenance disagree")
            origin = str(observation["origin"])
            digest = observation.get("candidate_digest")
            self._record_delivery_selection(
                slot,
                origin=origin,
                candidate_digest=digest,
                baseline=state,
                cart=scope_cart,
                occurrence=occurrence,
            )
        else:
            origin = "external"
            digest = None
        return {
            "ready": True,
            "origin": origin,
            "selected": slot,
            "candidate_digest": digest,
            "price_display": delivery_price_display(slot),
        }

    @staticmethod
    def _bind_delivery_summary(summary: Mapping[str, Any], binding: Mapping[str, Any], *, provider: str = "oda", discount_breakdown: Mapping[str, Any] | None = None) -> dict[str, Any]:
        result = deepcopy(dict(summary))
        slot = validate_delivery_slot(binding["selected"])
        existing = result.get("delivery")
        delivery = deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
        delivery.update({
            "slot": slot,
            "price_display": str(binding["price_display"]),
            "candidate_digest": binding.get("candidate_digest"),
            "selection_origin": binding["origin"],
        })
        result["delivery"] = delivery
        if result.get("delivery_change"):
            # The slot quote is displayed above; it is not a missing fee row in
            # the merchant's final original/new order overview.
            return result
        if provider == "mathem" and discount_breakdown is not None:
            result["discount_breakdown"] = deepcopy(dict(discount_breakdown))
        amounts = result.get("amounts")
        if slot["price_kind"] == "exact" and isinstance(amounts, Mapping):
            amounts = deepcopy(dict(amounts))
            exact_price = slot["price_ore"] / 100
            supplied = amounts.get("delivery_price")
            # Mathem exposes gross delivery and an observed full delivery credit
            # as separate checkout rows; the selected slot reports the net price.
            credit = discount_breakdown.get("delivery_discount") if provider == "mathem" and discount_breakdown is not None else None
            free_mathem_delivery = supplied is not None and supplied > 0 and credit == -supplied and exact_price == 0
            if supplied is not None and supplied != exact_price and not free_mathem_delivery:
                raise HouseholdError("provider checkout delivery price disagrees with the selected slot")
            if not free_mathem_delivery:
                amounts["delivery_price"] = exact_price
            result["amounts"] = amounts
        return result

    def _unchanged_delivery_binding(
        self,
        binding: Mapping[str, Any],
        *,
        occurrence: str | None,
        deadline: float | None,
        allow_recovery: bool = False,
        scope_cart: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        expected = binding.get("selected", binding.get("slot"))
        if not isinstance(expected, Mapping):
            raise HouseholdError("checkout delivery binding is invalid")
        expected_slot = validate_delivery_slot(expected)
        expected_origin = str(binding.get("origin", binding.get("selection_origin")) or "")
        current = self._current_delivery_choice(
            occurrence=occurrence,
            deadline=deadline,
            allow_recovery=allow_recovery,
            expected_slot=expected_slot,
            scope_cart=scope_cart,
        )
        current_slot = validate_delivery_slot(current["selected"])
        if canonical(current_slot) != canonical(expected_slot):
            raise HouseholdError("delivery changed while preparing the protected checkout summary")
        if expected_origin in {"explicit", "cheapest"} and current.get("origin") != expected_origin:
            raise HouseholdError("delivery selection provenance changed")
        if expected_origin != "cheapest":
            return current
        if not occurrence:
            raise HouseholdError("automatic cheapest delivery is not bound to a scheduled occurrence")
        state = self.store.read()
        schedule = state.get("schedule")
        if not isinstance(schedule, Mapping):
            raise HouseholdError("scheduled delivery configuration is unavailable")
        preference = schedule["delivery"]
        candidates = [
            slot
            for slot in self._scheduled_slots(
                self._scheduled_delivery_dates(schedule, occurrence),
                deadline=deadline,
                allow_recovery=allow_recovery,
            )
            if delivery_matches(
                preference, slot, timezone_name=str(schedule["timezone"]),
            )
        ]
        if not candidates or any(slot["price_kind"] != "exact" for slot in candidates):
            raise HouseholdError("delivery candidates changed and are no longer all exact")
        digest = delivery_candidate_digest(candidates)
        winner = cheapest_delivery_slot(
            candidates,
            preferred_end=preference.get("preferred_end"),
            timezone_name=str(schedule["timezone"]),
        )
        if digest != binding.get("candidate_digest") or canonical(winner) != canonical(expected_slot):
            raise HouseholdError("cheapest delivery candidates changed")
        return {
            "ready": True,
            "origin": "cheapest",
            "selected": current_slot,
            "candidate_digest": digest,
            "price_display": delivery_price_display(current_slot),
        }

    def _scheduled_checkout_problem(
        self,
        summary: Mapping[str, Any],
        occurrence: str | None,
        *, automatic: bool = True,
    ) -> str | None:
        if not occurrence or not automatic:
            return None
        state = self.store.read()
        schedule = state.get("schedule")
        if not isinstance(schedule, Mapping):
            return "scheduled checkout configuration changed"
        maximum_total = validate_schedule(schedule, self.provider)
        if state.get("menu"):
            assessment = assess_menu(state)
            if not assessment["ready"]:
                return "menu coverage or explicit ingredient constraints need review"
            plan = state.get("cart_plan") or {}
            if plan.get("menu_ref") == assessment["menu_ref"] and self._menu_shortfall(plan, summary):
                return "required menu products are missing; review or restore the incomplete cart before automatic checkout"
            if plan.get("menu_ref") != assessment["menu_ref"] or not plan.get("product_plan_digest"):
                return "menu ingredients need an applied, exact product plan before automatic checkout"
        if not schedule.get("enabled") or not schedule.get("auto_checkout"):
            return "scheduled checkout is no longer enabled"
        total = summary.get("total")
        if (isinstance(total, bool) or not isinstance(total, (int, float))
                or not math.isfinite(float(total))):
            return "total is unavailable"
        if maximum_total is not None and total > maximum_total:
            return "total exceeds maximum"
        if not delivery_matches(
            schedule["delivery"],
            summary.get("delivery"),
            timezone_name=str(schedule["timezone"]),
        ):
            return "delivery does not match preference"
        return None

    def _checkout_menu_attribution(self, menu, plan):
        # A supplemental-only cart proves nothing about the saved menu. Use the
        # frozen plan, including during recovery of older pending checkouts.
        return "menu_bound" if (
            isinstance(menu, Mapping) and isinstance(plan, Mapping)
            and plan.get("provider") == self.provider
            and plan.get("menu_ref") == self._cart_menu_ref(menu)
            and bool(plan.get("required_quantities"))
        ) else "cart_only"

    def _menu_shortfall(self, plan, summary):
        if not isinstance(plan, Mapping):
            return []
        return [{"product_id": row["product_id"], "name": row["name"],
                 "required_quantity": row["required_quantity"], "live_quantity": row["live_quantity"],
                 "missing_quantity": row["required_quantity"] - row["live_quantity"]}
                for row in self._cart_plan_view(plan, summary)["items"]
                if row["required_quantity"] > row["live_quantity"]]

    def _revalidate_checkout_delivery(
        self,
        pending: Mapping[str, Any],
        *,
        deadline: float | None,
    ) -> dict[str, Any] | None:
        with self.store.locked() as state:
            self._pending_scheduler_guard(state, pending)
        change = pending.get("order_change")
        if self.provider in {"oda", "mathem"} and change and not change.get("requested_delivery"):
            # Additions inherit the existing order's delivery, not a new cart
            # reservation. Revalidate that original order without selecting one.
            current = self._orders({"action": "get", "order_id": change["order_id"], "_deadline": deadline})
            if canonical(current) != canonical(change["before"]):
                raise HouseholdError("the target retailer order changed; prepare a new review")
            return None
        delivery = (pending.get("summary") or {}).get("delivery")
        expected = delivery.get("slot") if isinstance(delivery, Mapping) else None
        if not isinstance(expected, Mapping):
            raise HouseholdError("protected checkout summary has no normalized delivery binding")
        expected_slot = validate_delivery_slot(expected)
        origin = delivery.get("selection_origin")
        occurrence = str(pending.get("occurrence") or "")
        reselections = pending.get("delivery_reselections", 0)
        if isinstance(reselections, bool) or not isinstance(reselections, int) or reselections not in {0, 1}:
            raise HouseholdError("checkout delivery reselection state is invalid")
        # Read the MENY cart before either branch can navigate to the delivery picker.
        scope_cart = self.provider_client.call(
            "get_cart", {"confirm_order_code": (change or {}).get("code")}, deadline=deadline,
        ) if self.provider == "meny" else None
        if origin == "cheapest":
            state = self.store.read()
            current = [
                slot for slot in self._normalized_provider_slots(
                    [self._delivery_slot_date(expected_slot)], deadline=deadline, require_selected=self.provider == "meny",
                )
                if slot["selected"]
            ]
            if len(current) != 1 or not self._same_delivery_identity(current[0], expected_slot):
                raise HouseholdError("provider delivery and local selection provenance disagree")
            schedule = state["schedule"]
            preference = schedule["delivery"]
            candidates = [
                slot for slot in self._scheduled_slots(
                    self._scheduled_delivery_dates(schedule, occurrence), deadline=deadline,
                )
                if delivery_matches(
                    preference, slot, timezone_name=str(schedule["timezone"]),
                )
            ]
            if not candidates or any(slot["price_kind"] != "exact" for slot in candidates):
                raise HouseholdError("delivery candidates changed and no exact cheapest window is available")
            digest = delivery_candidate_digest(candidates)
            winner = cheapest_delivery_slot(
                candidates,
                preferred_end=preference.get("preferred_end"),
                timezone_name=str(schedule["timezone"]),
            )
            changed = (
                canonical(winner) != canonical(expected_slot)
                or digest != delivery.get("candidate_digest")
            )
            if changed and reselections >= 1:
                raise HouseholdError("delivery changed a second time; checkout stopped before payment")
            choice = (
                self._scheduled_delivery_choice(
                    schedule, occurrence=occurrence, deadline=deadline, scheduler_context=pending.get("scheduler_context"),
                )
                if changed
                else {
                    "ready": True,
                    "origin": "cheapest",
                    "selected": current[0],
                    "candidate_digest": digest,
                    "price_display": delivery_price_display(current[0]),
                }
            )
        else:
            choice = self._current_delivery_choice(
                occurrence=occurrence or None, deadline=deadline, expected_slot=expected_slot,
                scope_cart=scope_cart,
            )
            current = validate_delivery_slot(choice["selected"])
            if not self._same_delivery_identity(current, expected_slot):
                raise HouseholdError("explicit or external delivery selection changed; inspect it before checkout")
            changed = canonical(current) != canonical(expected_slot)
        if not changed:
            return None
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("checkout state changed while revalidating delivery")
            state["pending_checkout"] = None
        prepared = self._checkout_prepare(
            deadline,
            occurrence=occurrence or None,
            delivery_binding=choice,
            delivery_reselections=reselections + 1,
            automatic_checkout=pending.get("automatic_checkout", bool(occurrence)),
            scheduler_context=pending.get("scheduler_context"),
            payment_override=pending["checkout_payment"] if "payment_preference" in pending else None,
            cart_only=bool(pending.get("cart_only")),
            weekly=bool(pending.get("weekly")),
        )
        if "summary" not in prepared:
            return {"confirmed": False, "reprepared": True, **prepared}
        problem = self._scheduled_checkout_problem(prepared["summary"], occurrence or None, automatic=pending.get("automatic_checkout", bool(occurrence)))
        if problem is not None:
            with self.store.locked() as state:
                replacement = state.get("pending_checkout")
                if (
                    isinstance(replacement, Mapping)
                    and replacement.get("confirmation_id") == prepared.get("confirmation_id")
                    and replacement.get("status") == "awaiting_confirmation"
                ):
                    state["pending_checkout"] = None
            raise HouseholdError(f"scheduled checkout stopped: {problem}")
        return {
            "confirmed": False,
            "reprepared": True,
            "reason": "delivery price or cheapest candidate set changed",
            **prepared,
        }

    def _menu_start_context(self, state, delivery):
        menu = state.get("menu") or {}
        if not mp.relative(menu) or state.get("order_change"):
            return None
        slot = delivery.get("slot", delivery)
        context = {"menu_ref": mp.menu_ref(menu), "status": "needs_start_date",
            "dinner_time": state["profile"]["meals"].get("dinner_time"),
            "next": "Reuse the user's stated first-meal date or authorized discretion. Otherwise suggest a start from the delivery window and known meal plans; clarify when ambiguous. No universal hour cutoff. Resolve first_meal_date in checkout prepare and show the proposed range before purchase; choosing a start is not purchase approval."}
        zone = ZoneInfo(state.get("schedule", {}).get("timezone") or "Europe/Oslo")
        try:
            end = datetime.fromisoformat(slot["end_at"].replace("Z", "+00:00"))
            if end.utcoffset() is None:
                raise ValueError()
            end = end.astimezone(zone)
            day = end.date()
            context.update(delivery_end=end.isoformat(), timezone=zone.key,
                choices=[day.isoformat(), (day + timedelta(days=1)).isoformat()], other_start_date_allowed=True)
        except (KeyError, TypeError, ValueError):
            context["delivery_time_status"] = "unknown"
        return context

    def _delivery_restriction_snapshot(self, request):
        """Bind optional browser evidence to the same cart and selected address."""
        deadline = request.get("_deadline")
        cart = cart_contents(self.provider_client.call("get_cart", {}, deadline=deadline))
        addresses = self.provider_client.call("get_delivery_addresses", {}, deadline=deadline)
        rows = addresses.get("result") if isinstance(addresses, Mapping) else None
        if not isinstance(rows, list):
            raise HouseholdError("delivery diagnostic address unavailable")
        selected = [row for row in rows if isinstance(row, Mapping) and row.get("isSelected") is True]
        if len(selected) != 1 or not isinstance(selected[0].get("address"), str):
            raise HouseholdError("delivery diagnostic selected address unavailable")
        address = {key: selected[0].get(key) for key in ("id", "address")}
        # Prices and row order can change without changing the goods being diagnosed.
        items = sorted((row["product_id"], row["quantity"]) for row in cart["items"])
        return {"items": items, "address": address}

    def _one_off_cart_selection(self, request, instant):
        """An ordinary cart can display a hold outside the offered dates, without quoting it."""
        deadline = request.get("_deadline")
        if request.get("address_id") is not None:
            addresses = self.provider_client.call("get_delivery_addresses", {}, deadline=deadline)
            selected = [row.get("id") for row in addresses.get("result", []) if row.get("isSelected") is True]
            if selected != [request["address_id"]]:
                return None
        cart = self.provider_client.call("get_cart", {}, deadline=deadline)
        slot = cart.get("deliverySlot", cart.get("delivery"))
        if not isinstance(slot, Mapping):
            return None
        identity = slot.get("id", slot.get("slot_id"))
        display = slot.get("name", slot.get("display"))
        if not isinstance(display, str) or not display.isprintable() or not 1 <= len(display) <= 240:
            return None
        if identity is not None and (type(identity) is not int or not 0 <= identity <= 2**53 - 1):
            return None
        result = {"provider_slot_id": identity, "display": display, "selected": True, "price_kind": "unavailable",
                  "price_ore": None, "source": "current_cart", "reservation_status": "unverified"}
        if self.provider == "oda":
            try:
                window = self._cart_delivery_window({"slot_id": identity, "display": display},
                    today=instant.astimezone(delivery_choices.store_zone(self.provider)).date())
            except HouseholdError:
                return result
            result.update(date=window["date"], start_local_time=window["start"], end_local_time=window["end"])
        return result

    def _delivery(self, request: Mapping[str, Any]) -> dict[str, Any]:
        action = request.get("action", "list")
        if self.managed_recovery and action in {"reconcile", "accept_current"}:
            deadline = request.get("_deadline") or time.monotonic() + MENY_ORDER_TIMEOUT
            with self._browser_operation(deadline, allow_pending_delivery=True):
                return manual_delivery.reconcile(self, request, deadline)
        if action in {"list", "options"}:
            dates = request.get("dates")
            if dates is not None and (
                not isinstance(dates, list)
                or not dates
                or len(dates) > 7
                or not all(isinstance(item, str) for item in dates)
            ):
                raise HouseholdError("delivery dates must be one to seven ISO dates")
            if dates is not None:
                for item in dates:
                    try:
                        if date.fromisoformat(item).isoformat() != item:
                            raise ValueError
                    except ValueError as exc:
                        raise HouseholdError("delivery dates must be one to seven ISO dates") from exc
            checked_dates = stop_on_offer = None
            picker_selection, booking_cutoffs = {}, {}
            if action == "options":
                instant = self._now()
                if any(request.get(field) is not None for field in ("slot_ref", "unattended", "max_total_ore")):
                    raise HouseholdError("delivery options accepts dates and the supported address only")
                if (address_id := request.get("address_id")) is not None:
                    if self.provider == "meny":
                        raise HouseholdError("MENY lists options for its signed-in delivery context")
                    if type(address_id) is not int or not 0 < address_id <= 2**53 - 1:
                        raise HouseholdError("delivery options requires an exact delivery address ID")
                if dates is None:
                    dates = delivery_choices.one_off_dates(instant, self.provider)
                    stop_on_offer = instant
                else:
                    dates = list(dict.fromkeys(dates))
                checked_dates = []
            display: dict[str, str] = {}
            availability: list[dict[str, Any]] = []
            inspect = getattr(self.browser, "cart_delivery_restrictions", None)
            snapshot = None
            pending_keys = ("pending_checkout", "pending_cart_change", "pending_cancellation", "order_change")
            remaining = (request.get("_deadline") or float("inf")) - time.monotonic()
            if self.provider == "oda" and callable(inspect) and remaining > 10 and not any(self.store.read().get(key) for key in pending_keys):
                try:
                    # Two fresh provider sessions need a bounded network budget; reserve
                    # at least ten for the requested provider slot reads.
                    before_deadline = min(time.monotonic() + DELIVERY_SNAPSHOT_TIMEOUT, (request.get("_deadline") or float("inf")) - 10)
                    snapshot = self._delivery_restriction_snapshot({**request, "_deadline": before_deadline})
                    if request.get("address_id") is not None and request["address_id"] != snapshot["address"]["id"]:
                        snapshot = None
                except HouseholdError:
                    pass  # Optional diagnosis must not block the provider's slot list.
            slots = self._normalized_provider_slots(
                dates,
                deadline=request.get("_deadline"),
                address_id=request.get("address_id"),
                allow_recovery=request.get("_allow_browser_recovery") is True,
                display_metadata=display,
                availability=availability,
                checked_dates=checked_dates, stop_on_offer=stop_on_offer,
                picker_selection=picker_selection if action == "options" and self.provider == "meny" else None,
                booking_cutoffs=booking_cutoffs if action == "options" else None,
            )
            diagnostics = {"availability": availability} if availability else {}
            # Available windows do not establish that the assembled goods are
            # still in stock. Inspect a bound cart even when all dates have slots.
            if (self.provider == "oda" and callable(inspect)) or not slots or any(row.get("selectable") == 0 for row in availability):
                guidance = "Report observed current-cart stock notices before offering delivery. If checked dates have no selectable slots, unavailable is not the same as full; a purchasable product is not a delivery-date promise. Offer an authorized replacement or omission for this shop for stock notices; waiting is also an option for an observed delivery-delay restriction. Preserve recipe coverage and recurring settings. Re-list after an authorized cart change. Unknown does not mean no restriction; do not blame a historical item or infer that a stock notice caused an unavailable date."
                diagnostics.update({"restriction_status": "unknown",
                    "restriction_reason": "inspection_unavailable",
                    "cart_stock_status": "unknown",
                    "next": guidance})
                if (self.provider == "oda" and callable(inspect) and snapshot is not None and snapshot["items"]
                        and (request.get("_deadline") or float("inf")) - time.monotonic() > DELIVERY_SNAPSHOT_TIMEOUT):
                    # Keep a final snapshot budget after the browser stage, even
                    # when the caller supplied a shorter overall deadline.
                    deadline = min((request.get("_deadline") or float("inf")) - DELIVERY_SNAPSHOT_TIMEOUT, time.monotonic() + 30)
                    try:
                        with self._browser_operation(deadline):
                            state = self.store.read()
                            if any(state.get(key) for key in pending_keys):
                                diagnostics["restriction_reason"] = "protected_operation_pending"
                            elif self._delivery_restriction_snapshot({**request, "_deadline": deadline}) != snapshot:
                                diagnostics["restriction_reason"] = "cart_or_address_changed"
                            else:
                                try:
                                    observed = inspect(snapshot, deadline=deadline)
                                    if observed.get("cart_stock_notices"):
                                        diagnostics["cart_stock_status"] = "observed"
                                        diagnostics["cart_stock_notices"] = observed["cart_stock_notices"]
                                        diagnostics["cart_stock_source"] = "current_cart_page"
                                        diagnostics["restriction_reason"] = "stock_notice_is_not_delivery_cause"
                                        diagnostics["next"] = "The current cart has an observed stock/availability notice, even if delivery windows are selectable. Offer a suitable replacement or omission for this shop, preserving recipe coverage and recurring settings. Resolve it before selecting delivery, then re-list the windows. Do not claim this notice caused a full or unavailable date. Checkout still rechecks stock and the final total."
                                    elif "cart_restrictions" in observed:
                                        warnings = observed["cart_restrictions"]
                                        diagnostics["restriction_status"] = "observed" if warnings else "not_observed"
                                        diagnostics["restriction_reason"] = "current_delivery_page"
                                        diagnostics["cart_restrictions"] = warnings
                                finally:
                                    # A changed cart can itself make inspection fail.
                                    # Compare even on that path; an unreadable check
                                    # cannot establish either a cause or a change.
                                    after_deadline = min(request.get("_deadline") or float("inf"), time.monotonic() + DELIVERY_SNAPSHOT_TIMEOUT)
                                    try:
                                        after = self._delivery_restriction_snapshot({**request, "_deadline": after_deadline})
                                    except HouseholdError:
                                        after = None
                                    if after != snapshot:
                                        diagnostics["restriction_status"] = "unknown"
                                        diagnostics.pop("cart_restrictions", None)
                                        diagnostics["cart_stock_status"] = "unknown"
                                        diagnostics.pop("cart_stock_notices", None)
                                        diagnostics.pop("cart_stock_source", None)
                                        diagnostics["next"] = guidance
                                        diagnostics["restriction_reason"] = "cart_or_address_changed" if after is not None else "inspection_unavailable"
                    except HouseholdError:
                        pass
                if diagnostics.get("restriction_reason") == "cart_or_address_changed":
                    diagnostics["next"] = "The cart or address changed while delivery was being inspected. Re-list the requested dates for the current cart before offering or selecting a window. No restriction has been attributed to these stale observations."
                    slots = []
                    diagnostics["availability_stale"] = True
            if action == "options":
                checked = self._now()
                if delivery_choices.one_off_dates(checked, self.provider)[0] != delivery_choices.one_off_dates(instant, self.provider)[0]:
                    raise HouseholdError("the local delivery date changed during inspection; read fresh delivery options")
                slots = [slot for slot in slots if slot["selected"] or slot["slot_ref"] not in booking_cutoffs or booking_cutoffs[slot["slot_ref"]] > checked]
                choices = delivery_choices.shortlist(slots, checked_dates, checked, self.provider, selected=picker_selection.get("slot"))
                for choice in choices["options"]:
                    cutoff = booking_cutoffs.get(choice["slot_ref"])
                    choice["booking_cutoff_at"] = cutoff.isoformat() if cutoff else None
                if diagnostics.get("availability_stale"):
                    choices["tomorrow_status"] = "unknown" if choices["tomorrow"] in checked_dates else "not_checked"
                # A date-scoped list can omit an active hold outside the dates or on a sold-out window.
                choices["current_selection_evidence"] = "observed_in_calendar" if choices["current_selected"] else "not_established"
                if not choices["current_selected"] and self.provider in {"oda", "mathem"} and not diagnostics.get("availability_stale"):
                    try:
                        held = self._one_off_cart_selection(request, instant)
                    except HouseholdError:
                        held = None
                    if held:
                        choices.update(current_selected=held, current_selection_evidence="observed_in_cart")
                shown = {row["slot_ref"] for row in choices["options"]}
                if choices["current_selected"] and "slot_ref" in choices["current_selected"]:
                    shown.add(choices["current_selected"]["slot_ref"])
                slots = [slot for slot in slots if slot["slot_ref"] in shown]
                display = {ref: label for ref, label in display.items() if ref in shown}
            return {
                "provider": self.provider,
                **(choices if action == "options" else {"slots": slots}),
                **diagnostics,
                "price_display": {
                    slot["slot_ref"]: (
                        meny_delivery_list_price_display(slot, display[slot["slot_ref"]])
                        if self.provider == "meny" else delivery_price_display(slot)
                    )
                    for slot in slots
                },
                "display": display,
            }
        if action == "select":
            managed = self.managed_recovery and not request.get("_defer_record")
            if managed and any(request.get(key) is not None for key in ("current_digest", "current_delivery_date")):
                raise HouseholdError("Do not use delivery recovery arguments for a new selection")
            slot_ref = request.get("slot_ref")
            if slot_ref is None:
                raise HouseholdError("delivery select requires the exact slot_ref returned by delivery list")
            arguments = {"delivery_slot_id": slot_ref}
            if request.get("address_id") is not None:
                if type(request["address_id"]) is not int or request["address_id"] < 0:
                    raise HouseholdError("address_id must be an exact nonnegative provider address number")
                arguments["delivery_address_id"] = request["address_id"]
            if request.get("unattended") is not None:
                if type(request["unattended"]) is not bool:
                    raise HouseholdError("unattended must be true or false")
                arguments["is_unattended_delivery"] = request["unattended"]
            if managed and self.provider == "meny" and len(arguments) != 1:
                raise HouseholdError("MENY delivery selection preserves the current address and unattended preference")
            deadline = request.get("_deadline")
            if deadline is None and (managed or self.provider == "meny"):
                deadline = time.monotonic() + MENY_ORDER_TIMEOUT
            with self._browser_operation(deadline), self._delivery_selection(request, deadline) as select:
                state = self.store.read()
                if managed and (receipt := manual_delivery.replay(state, request)):
                    return receipt
                if (state.get("pending_checkout") or {}).get("status") in UNRESOLVED_CHECKOUT_STATUSES:
                    raise HouseholdError("reconcile the pending checkout before changing delivery")
                change = deepcopy(state.get("order_change"))
                if change and change.get("status") != "editing":
                    raise HouseholdError("the order change is still starting")
                maximum = request.get("max_total_ore")
                if maximum is not None and (not change or type(maximum) is not int or not 0 <= maximum <= 100_000_000):
                    raise HouseholdError("max_total_ore requires an existing-order change and an explicit nonnegative integer price limit in the provider currency")
                if maximum is not None and self.provider == "meny" and not change.get("delivery_only"):
                    raise HouseholdError("Begin the exact MENY change with delivery_only=true before authorizing a delivery price limit")
                if self.provider in {"oda", "mathem"}:
                    if change and not managed:
                        cart = cart_summary(self.provider_client.call("get_cart", {}, deadline=deadline))
                        if cart["items"]:
                            raise HouseholdError(f"a {self.provider.title()} delivery-window change must be prepared without staged item additions")
                    requested_dates = None
                    if isinstance(slot_ref, str) and slot_ref.startswith(f"{self.provider}:"):
                        requested_dates = [retail_delivery_slot_date(slot_ref, provider=self.provider)]
                    cutoffs = {}
                    available = self._normalized_provider_slots(
                        requested_dates, deadline=deadline, address_id=request.get("address_id"),
                        for_booking=True, booking_cutoffs=cutoffs)
                    candidates = [slot for slot in available if slot["slot_ref"] == slot_ref
                                  and not self._booking_closed(slot, cutoffs, self._now())]
                    if len(candidates) != 1:
                        raise HouseholdError("the requested provider delivery slot is no longer available")
                    candidate = candidates[0]
                    provider_slot_id = candidate["provider_slot_id"]
                    if provider_slot_id is None:
                        native_arguments = getattr(self.provider_client, "delivery_selection_arguments", None)
                        if not callable(native_arguments) or set(arguments) != {"delivery_slot_id"}:
                            raise HouseholdError("the requested provider delivery slot has no provider id")
                        arguments = native_arguments(candidate)
                    else:
                        arguments["delivery_slot_id"] = provider_slot_id
                    if managed:
                        return manual_delivery.reserve(self, state, request, select, arguments, candidate, deadline, cutoffs.get(slot_ref))
                    select(arguments)
                    selected_date = self._delivery_slot_date(candidate)
                    fresh = [
                        slot for slot in self._normalized_provider_slots(
                            [selected_date], deadline=deadline, address_id=request.get("address_id"),
                            require_selected=True)
                        if slot["selected"]
                    ]
                    if (
                        len(fresh) != 1
                        or fresh[0]["slot_ref"] != slot_ref
                        or not self._same_delivery_identity(fresh[0], candidate)
                    ):
                        raise HouseholdError(f"{self.provider.upper()} delivery selection is uncertain; inspect the provider selection")
                    normalized = fresh[0]
                    self._record_scheduled_effect(request.get("_scheduler_context"), "resolved", normalized)
                    raw_cart = self.provider_client.call("get_cart", {}, deadline=deadline)
                    cart = self._delivery_cart_summary(raw_cart)
                    delivery = cart.get("delivery")
                    if (
                        not isinstance(delivery, Mapping)
                        or not self._cart_delivery_matches_slot(delivery, normalized, provider=self.provider)
                    ):
                        raise HouseholdError(f"{self.provider.upper()} delivery selection is uncertain; inspect the provider selection")
                    if change:
                        with self.store.locked() as locked:
                            if canonical(locked.get("order_change")) != canonical(change):
                                raise HouseholdError("order change state changed while selecting delivery")
                            manual_delivery.stage_change(self, locked["order_change"], normalized, raw_cart, maximum)
                    with self.store.locked() as current_state:
                        self._guard_scheduled_context(current_state, request.get("_scheduler_context"))
                    if request.get("_defer_record") is not True:
                        self._record_delivery_selection(
                            normalized,
                            origin=str(request.get("_origin") or "explicit"),
                            candidate_digest=request.get("_candidate_digest"),
                            baseline=self.store.read(),
                            cart=raw_cart,
                            occurrence=str(request.get("_occurrence") or "") or None,
                        )
                    response = {
                        "provider": self.provider,
                        "selected": normalized,
                        "price_display": delivery_price_display(normalized),
                    }
                    if change:
                        response.update({
                            "staged_for_order": change["order_id"],
                            "next": "Prepare a fresh review of the exact window and full original/new totals. An unchanged or lower total is authorized by the requested window; an increase needs a covering price limit or one approval.",
                        })
                    if not change and (context := self._menu_start_context(self.store.read(), normalized)):
                        response["menu_start"] = context
                    return response
                if self.provider == "meny":
                    self.browser.verify_order_change(
                        change.get("order_id") if change else None,
                        change.get("code") if change else None,
                        deadline=deadline,
                    )
                    if managed:
                        candidates = [row for row in self._normalized_provider_slots(deadline=deadline)
                                      if row["slot_ref"] == slot_ref]
                        if len(candidates) != 1:
                            raise HouseholdError("the requested MENY delivery slot is no longer available")
                        return manual_delivery.reserve(self, state, request, select, arguments, candidates[0], deadline)
                    result = select(arguments)
                    self.browser.verify_order_change(
                        change.get("order_id") if change else None,
                        change.get("code") if change else None,
                        deadline=deadline,
                    )
                    selected = result.get("selected") if isinstance(result, Mapping) else None
                    normalized = validate_delivery_slot(selected)
                    if normalized["slot_ref"] != slot_ref or normalized["selected"] is not True:
                        raise HouseholdError("MENY selected delivery does not match the requested slot")
                    if change:
                        with self.store.locked() as locked:
                            if canonical(locked.get("order_change")) != canonical(change):
                                raise HouseholdError("order change state changed while selecting delivery")
                            manual_delivery.stage_change(self, locked["order_change"], normalized, None, maximum)
                    self._record_scheduled_effect(request.get("_scheduler_context"), "resolved", normalized)
                    with self.store.locked() as current_state:
                        self._guard_scheduled_context(current_state, request.get("_scheduler_context"))
                    if request.get("_defer_record") is not True:
                        scope_cart = self.provider_client.call("get_cart", {}, deadline=deadline)
                        self._record_delivery_selection(
                            normalized,
                            origin=str(request.get("_origin") or "explicit"),
                            candidate_digest=request.get("_candidate_digest"),
                            baseline=self.store.read(),
                            cart=scope_cart,
                            occurrence=str(request.get("_occurrence") or "") or None,
                        )
                    if not change and (context := self._menu_start_context(self.store.read(), normalized)):
                        result = {**result, "menu_start": context}
                    return result
        raise HouseholdError("unknown delivery action")

    def _orders(self, request: Mapping[str, Any], *, checkout_state=None) -> dict[str, Any]:
        action = request.get("action", "list")
        if action in {"remove_prepare", "remove_confirm", "remove_reconcile"}:
            from order_reductions import orders_remove
            return orders_remove(self, request)
        if "delivery_only" in request and (type(request["delivery_only"]) is not bool or action != "change_begin"):
            raise HouseholdError("delivery_only is a boolean for beginning an exact delivery-only order change")
        if self.provider in {"oda", "mathem"} and action == "change_begin" and self.browser is None:
            raise HouseholdError(f"{self.provider.title()} order changes require the dedicated logged-in browser")
        if self.provider == "mathem" and action.startswith("cancel_") and self.browser is None:
            raise HouseholdError("Mathem cancellation requires the dedicated logged-in browser; use the store website when no browser is configured")
        cancellation_deadline = time.monotonic() + CANCELLATION_OPERATION_TIMEOUT if action in {"cancel_prepare", "cancel_confirm", "cancel_reconcile", "cancel_submit"} else None
        if cancellation_deadline is not None and request.get("_deadline") is not None:
            cancellation_deadline = min(cancellation_deadline, request["_deadline"])
        if action == "list":
            limit = bounded_limit(request.get("limit"), default=10)
            options = {"allow_recovery": request.get("_allow_browser_recovery") is True} if self.provider == "meny" else {}
            page = self.provider_client.call("get_orders", {"page": 1, "size": limit},
                                             deadline=request.get("_deadline"), **options)
            if checkout_state:
                unattributed_closure.observe_page(self, checkout_state, page)
            return page
        supplied_order_id = request.get("order_id")
        order_id = safe_order_id(supplied_order_id) if supplied_order_id is not None and supplied_order_id != "" else ""
        if action == "get":
            deadline = request.get("_deadline")
            if self.provider == "meny":
                order = self.provider_client.call("get_order", {"order_number": order_id}, deadline=deadline, allow_recovery=request.get("_allow_browser_recovery") is True)
                require_provider_identity(order, order_id)
                evidence = {key: order[key] for key in ("evidence_kind", "backend_freshness", "source_origin",
                            "source_path", "source_query_keys", "observed_at") if key in order}
                return {
                    **evidence,
                    "order": order,
                    "tracking": {**evidence, "order_id": order_id, "status": str(order.get("status") or "unknown")},
                }
            order, tracking = self._read_checkout_pair(
                (checkout_state or {}).get("pending_checkout"), order_id, deadline, checkout_state=checkout_state)
            require_provider_identity(order, order_id)
            require_provider_identity(tracking, order_id, tracking=True)
            return {"order": order, "tracking": tracking}
        if action == "change_begin":
            if not order_id:
                raise HouseholdError("order_id is required for an order change")
            deadline = time.monotonic() + MENY_ORDER_TIMEOUT if self.provider == "meny" else request.get("_deadline")
            if self.provider == "meny" and request.get("_deadline") is not None:
                deadline = min(deadline, request["_deadline"])
            reservation = {
                "provider": self.provider,
                "order_id": order_id,
                "status": "starting",
                "token": secrets.token_urlsafe(18),
                "started_at": self._now().isoformat(),
            }
            with self.store.locked() as state:
                if state.get("order_change"):
                    raise HouseholdError("another order change is active; abort it before changing a different order")
                if state.get("pending_checkout") or state.get("pending_cancellation"):
                    raise HouseholdError("finish the pending protected operation before changing an order")
            with self._browser_operation(deadline):
                with self.store.locked() as state:
                    active = deepcopy(state.get("order_change"))
                    if state.get("pending_cart_change"):
                        raise HouseholdError("reconcile_change before changing the order")
                    if active:
                        raise HouseholdError("another order change is active; abort it before changing a different order")
                    if state.get("pending_checkout") or state.get("pending_cancellation"):
                        raise HouseholdError("finish the pending protected operation before changing an order")
                    state["order_change"] = deepcopy(reservation)
            try:
                if self.provider == "meny":
                    with self._browser_operation(deadline):
                        started = self.browser.begin_order_change(order_id, deadline=deadline)
                    code = str(started.get("code") or "").strip()
                    if not code:
                        raise HouseholdError("MENY order change identity is unavailable")
                    order = started.get("order")
                    if not isinstance(order, Mapping):
                        raise HouseholdError("MENY order change did not return the verified order")
                    current = {
                        "order": dict(order),
                        "tracking": {"order_id": order_id, "status": str(order.get("status") or "unknown")},
                    }
                    quantities = None
                    if request.get("delivery_only"):
                        try:
                            quantities, _names = self._cart_lines(cart_summary(self.provider_client.call("get_cart", {}, deadline=deadline)))
                        except Exception as exc:
                            # The merchant has already reopened this exact order.
                            # Preserve its edit for recovery; never start it again.
                            raise MenyOrderChangeDispatchError(order_id, code, order,
                                "MENY order was reopened but its original cart could not be read; recover or abort the same change") from exc
                else:
                    current = self._orders({"action": "get", "order_id": order_id, "_deadline": deadline})
                    status = str((current.get("tracking") or {}).get("status") or "").casefold()
                    if status != "paid_and_modifiable":
                        raise HouseholdError(f"{self.provider.title()} order is not currently modifiable")
                    cart = cart_summary(self.provider_client.call("get_cart", {}, deadline=deadline))
                    quantities, _names = self._cart_lines(cart)
                    digest = self._cart_digest(quantities)
                    if cart["items"] and request.get("cart_digest") != digest:
                        with self.store.locked() as state:
                            if canonical(state.get("order_change")) == canonical(reservation):
                                state["order_change"] = None
                        return {"editing": False, "cart_confirmation_required": True,
                                "order_id": order_id, "cart": cart, "cart_digest": digest,
                                "next": "Preserve these goods. Pass this cart_digest only when the user has authorized all shown staged goods for this exact order; otherwise clarify their destination."}
                    started = {"provider": self.provider, "order_id": order_id, "editing": True}
                    if self.provider in {"oda", "mathem"}:
                        with self._browser_operation(deadline):
                            started["binding"] = self.browser.read_order_binding(order_id, current["order"], deadline=deadline)
                    code = ""
                change = {
                    "provider": self.provider,
                    "order_id": order_id,
                    "before": current,
                    "status": "editing",
                    "started_at": reservation["started_at"],
                    **({"code": code} if code else {}),
                    **({"binding": started["binding"]} if self.provider in {"oda", "mathem"} else {}),
                    **({"delivery_only": True} if request.get("delivery_only") else {}),
                    **({"starting_cart_quantities": quantities} if quantities is not None else {}),
                    **({"expected_cart_quantities": quantities} if self.provider in {"oda", "mathem"} else {}),
                }
                with self.store.locked() as state:
                    if canonical(state.get("order_change")) != canonical(reservation):
                        raise HouseholdError("order change state changed while starting")
                    state["order_change"] = change
            except MenyOrderChangeDispatchError as exc:
                with self.store.locked() as state:
                    if canonical(state.get("order_change")) == canonical(reservation):
                        state["order_change"] = {
                            "provider": "meny", "order_id": exc.order_id, "status": "uncertain",
                            "code": exc.code,
                            "before": {
                                "order": deepcopy(exc.order),
                                "tracking": {"order_id": exc.order_id, "status": str(exc.order.get("status") or "unknown")},
                            },
                            "started_at": reservation["started_at"],
                        }
                raise
            except Exception:
                with self.store.locked() as state:
                    if canonical(state.get("order_change")) == canonical(reservation):
                        state["order_change"] = None
                raise
            return {**started, **change, "next": "Select the exact requested delivery window, preserve the goods and prepare its full-total review." if request.get("delivery_only") else "Use cart ensure for minimum quantities (Oda and Mathem include goods already ordered), or change for explicit extra quantities. If no additions are needed, abort the empty edit. Otherwise prepare/submit checkout for this exact order; provider permission is rechecked, never infer a fixed cutoff."}
        if action == "change_abort":
            with self.store.locked() as state:
                change = deepcopy(state.get("order_change"))
                if state.get("pending_checkout"):
                    raise HouseholdError("finish or reconcile the prepared checkout before aborting the order change")
            if not change or (order_id and order_id != change.get("order_id")):
                raise HouseholdError("no matching order change is active")
            if change.get("kind") == "reduction" and change.get("status") not in {"preparing", "prepared"}:
                raise HouseholdError("reconcile the exact order removal before aborting; its outcome may be uncertain")
            if change.get("status") == "starting":
                try:
                    started_at = datetime.fromisoformat(str(change.get("started_at") or ""))
                except (TypeError, ValueError) as exc:
                    raise HouseholdError("the starting order change cannot be recovered safely") from exc
                try:
                    still_starting = self._now() < started_at + timedelta(minutes=5)
                except TypeError as exc:
                    raise HouseholdError("the starting order change cannot be recovered safely") from exc
                if still_starting:
                    raise HouseholdError("the order change is still starting")
            deadline = time.monotonic() + MENY_ORDER_TIMEOUT if self.provider == "meny" else request.get("_deadline")
            if self.provider == "meny" and request.get("_deadline") is not None:
                deadline = min(deadline, request["_deadline"])
            with self._browser_operation(deadline):
                with self.store.locked() as state:
                    if state.get("pending_cancellation"):
                        raise HouseholdError("finish the pending cancellation before aborting the order change")
                    if canonical(state.get("order_change")) != canonical(change):
                        raise HouseholdError("order change state changed before aborting")
                if self.provider == "meny":
                    code = str(change.get("code") or "")
                    if not code and change.get("status") == "starting":
                        current = self._orders({"action": "get", "order_id": change["order_id"], "_deadline": deadline})
                        code = str((current.get("order") or {}).get("code") or "")
                    if change.get("status") in {"starting", "uncertain", "abort_uncertain"}:
                        try:
                            self.browser.verify_order_change(change["order_id"], code, deadline=deadline)
                        except HouseholdError as active_error:
                            try:
                                self.browser.verify_order_change(None, None, deadline=deadline)
                            except HouseholdError as neutral_error:
                                raise HouseholdError("MENY order-change mode cannot be reconciled safely") from neutral_error
                            result = {"provider": "meny", "order_id": change["order_id"], "aborted": True, "recovered": True}
                        else:
                            try:
                                result = self.browser.abort_order_change(change["order_id"], code, deadline=deadline)
                            except HouseholdError:
                                with self.store.locked() as state:
                                    if canonical(state.get("order_change")) == canonical(change):
                                        state["order_change"]["status"] = "abort_uncertain"
                                raise
                    else:
                        try:
                            result = self.browser.abort_order_change(change["order_id"], code, deadline=deadline)
                        except HouseholdError:
                            with self.store.locked() as state:
                                if canonical(state.get("order_change")) == canonical(change):
                                    state["order_change"]["status"] = "abort_uncertain"
                            raise
                else:
                    if change.get("kind") == "reduction":
                        result = {"provider": self.provider, "order_id": change["order_id"], "aborted": True, "cart_retained": True}
                    elif change.get("status") == "starting":
                        result = {"provider": self.provider, "order_id": change["order_id"], "aborted": True, "recovered": True}
                    elif request.get("retain_cart") is True:
                        result = {"provider": self.provider, "order_id": change["order_id"], "aborted": True, "cart_retained": True}
                    elif self._cart_lines(cart_summary(self.provider_client.call("get_cart", {}, deadline=deadline)))[0] != change.get("starting_cart_quantities", {}):
                        raise HouseholdError("abort with retain_cart=true to preserve the staged additions, or remove them before aborting")
                    else:
                        result = {"provider": self.provider, "order_id": change["order_id"], "aborted": True}
                with self.store.locked() as state:
                    if canonical(state.get("order_change")) != canonical(change):
                        raise HouseholdError("order change state changed while aborting")
                    state["order_change"] = None
            return result
        if action == "cancel_prepare":
            if not order_id:
                raise HouseholdError("order_id is required for cancellation")
            with self.store.locked() as state:
                baseline = deepcopy(state.get("pending_cancellation"))
                if baseline and baseline.get("status") in {"clicking", "uncertain"}:
                    raise HouseholdError("reconcile the pending cancellation before preparing another")
                pending_checkout = deepcopy(state.get("pending_checkout"))
                active_change = deepcopy(state.get("order_change"))
                if active_change and not (self.provider == "oda" and pending_checkout
                        and pending_checkout.get("status") in UNRESOLVED_CHECKOUT_STATUSES
                        and pending_checkout.get("order_change")
                        and canonical(active_change) == canonical(pending_checkout["order_change"])
                        and active_change.get("order_id") == order_id
                        and active_change.get("kind") in {None, "addition"}
                        and not active_change.get("requested_delivery")
                        and not active_change.get("delivery_only")):
                    raise HouseholdError("finish or abort the active order change before cancellation")
            if (pending_checkout or {}).get("status") in UNRESOLVED_CHECKOUT_STATUSES:
                if (self.provider != "oda"
                        or pending_checkout.get("unpaid_order_id") not in
                           ({None, order_id} if pending_checkout.get("order_change") else {order_id})
                        or (pending_checkout.get("recovery") or {}).get("order_id", order_id) != order_id):
                    raise HouseholdError("reconcile the pending checkout before preparing cancellation")
                attempt = pending_checkout.get("recovery") or pending_checkout
                confirmation_id = attempt.get("confirmation_id")
                if not pending_checkout.get("order_change"):
                    abort = attempt.get("payment_abort") or {}
                    if (abort.get("closure") or {}).get("status") == "paid":
                        return {"available": False, "order_id": order_id, "retry_allowed": False,
                                "next_action": {"operation": "checkout", "action": "reconcile",
                                                "confirmation_id": confirmation_id},
                                "next": "The exact payment reports acceptance. Reconcile it before any order cancellation."}
                    if not checkout_payment_closed(pending_checkout):
                        method = ((attempt.get("browser_review") or {}).get("payment_choice") or {}).get("method") if attempt is not pending_checkout else (pending_checkout.get("checkout_payment") or {}).get("method")
                        context = attempt.get("authentication_context") if method == "saved_card" else attempt.get("vipps_request_context")
                        next_action = {"operation": "checkout", "action": "abort_payment" if isinstance(context, Mapping) else "reconcile",
                                       "confirmation_id": confirmation_id}
                        return {"available": False, "order_id": order_id, "retry_allowed": False,
                                "next_action": next_action,
                                "next": "Close or observe this exact pending payment before preparing cancellation; preserve its checkout journal. A missing bank approval is not proof of failure."}
            current = self._orders({"action": "get", "order_id": order_id, "_deadline": cancellation_deadline})
            with self._browser_operation(cancellation_deadline):
                state = self.store.read()
                active_checkout = deepcopy(state.get("pending_checkout"))
                if (active_checkout or {}).get("status") in UNRESOLVED_CHECKOUT_STATUSES:
                    if (canonical(active_checkout) != canonical(pending_checkout)
                            or (not active_checkout.get("order_change")
                                and not checkout_payment_closed(active_checkout))):
                        raise HouseholdError("the pending payment changed before cancellation review")
                    current = self._exact_checkout_order_for_cancellation(
                        active_checkout, order_id, cancellation_deadline)
                    if str((current.get("tracking") or {}).get("status") or "").casefold() in {"cancelled", "canceled"}:
                        with self.store.locked() as locked:
                            if canonical(locked.get("pending_checkout")) != canonical(active_checkout):
                                raise HouseholdError("the checkout changed before cancellation closure")
                            if canonical(locked.get("pending_cancellation")) != canonical(baseline):
                                raise HouseholdError("the cancellation changed before checkout closure")
                            if baseline is not None:
                                if baseline.get("order_id") != order_id:
                                    raise HouseholdError("reconcile the unrelated cancellation before checkout closure")
                                self._supersede_cancellation_review(locked, reconciling=True)
                            self._mark_order_cancelled(locked, order_id, provider=self.provider,
                                                       active_provider=self.provider)
                            self._archive_cancelled_checkout(locked, active_checkout, order_id)
                        return {"cancelled": True, "order_id": order_id, "retry_allowed": False,
                                "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"}}
                if canonical(state.get("order_change")) != canonical(active_change):
                    raise HouseholdError("the order change changed before cancellation review")
                if state.get("order_change") and not active_checkout.get("order_change"):
                    raise HouseholdError("finish or abort the active order change before cancellation")
                browser = self.browser.review_cancellation(order_id, current["order"], deadline=cancellation_deadline)
                if browser.get("available") is not True:
                    return browser
                confirmation_id = secrets.token_urlsafe(18)
                with self.store.locked() as state:
                    if canonical(state.get("pending_cancellation")) != canonical(baseline):
                        raise HouseholdError("cancellation state changed while preparing the summary")
                    if canonical(state.get("pending_checkout")) != canonical(active_checkout) or canonical(state.get("order_change")) != canonical(active_change):
                        raise HouseholdError("the payment or order change changed while preparing cancellation")
                    if baseline is not None and self.managed_recovery and self.provider in {"oda", "mathem"}:
                        if unbound_cancellation_review(state):
                            # A later checkout must still recognize this order if it drops out of history.
                            self._close_unused_cancellation(state, baseline, {})
                            state["protected_results"][baseline["confirmation_id"]]["replaced_preview"] = True
                        elif (active_checkout or {}).get("status") not in UNRESOLVED_CHECKOUT_STATUSES:
                            raise HouseholdError("reconcile the pending cancellation before replacing its review")
                        elif can_discard_expired_review(baseline, self._now()):
                            self._supersede_cancellation_review(state, reconciling=True)
                    state["pending_cancellation"] = {"order_id": order_id, "confirmation_id": confirmation_id, "before": current, "browser": browser, "expires_at": (self._now() + timedelta(minutes=30)).isoformat(), "status": "awaiting_confirmation",
                                                     **({"checkout_digest": self._checkout_cancellation_digest(active_checkout),
                                                         "checkout_confirmation_id": (active_checkout.get("recovery") or active_checkout)["confirmation_id"],
                                                         **({"order_change_digest": self._checkout_cancellation_digest(active_change)} if active_checkout.get("order_change") else {})}
                                                        if (active_checkout or {}).get("status") in UNRESOLVED_CHECKOUT_STATUSES else {})}
                return {
                    "available": True,
                    "confirmation_id": confirmation_id,
                    "confirmation_policy": self.confirmation_policy,
                    "confirmation_required": self.confirmation_policy == "fresh",
                    "order": current["order"],
                    "tracking": current["tracking"],
                    "consequence": browser.get("consequence"),
                    "next": (
                        "Ask once for explicit confirmation of this exact order, then call cancel_confirm with both the same order_id and this confirmation_id unchanged."
                        if self.confirmation_policy == "fresh"
                        else "Standing authorization is configured. If the current request explicitly asks to cancel this order, call cancel_confirm now with both the same order_id and this confirmation_id; do not ask again."
                    ),
                }
        if action == "cancel_confirm":
            return self._cancel(
                action,
                cancellation_deadline,
                order_id=order_id,
                confirmation_id=str(request.get("confirmation_id") or ""),
            )
        if action == "cancel_submit":
            if self.confirmation_policy != "standing":
                raise HouseholdError("standing authorization is not configured; prepare cancellation and ask for confirmation")
            idempotency_key = self._idempotency_key(request.get("idempotency_key"), "cancellation")
            with self.store.locked() as state:
                pending = deepcopy(state.get("pending_cancellation"))
                protected_request = deepcopy(self._protected_request(state, "cancellation", idempotency_key, target_id=order_id))
            if protected_request:
                if isinstance(protected_request.get("result"), Mapping):
                    return {**self._protected_result_view(protected_request["result"], "cancellation"), "idempotent": True}
                bound_confirmation = str(protected_request.get("confirmation_id") or "")
                if pending and pending.get("confirmation_id") == bound_confirmation and pending.get("status") == "awaiting_confirmation" and not expired_awaiting_confirmation(pending, self._now()):
                    prepared = {
                        "available": True, "confirmation_id": bound_confirmation,
                        "order": deepcopy((pending.get("before") or {}).get("order")),
                        "tracking": deepcopy((pending.get("before") or {}).get("tracking")),
                        "consequence": deepcopy((pending.get("browser") or {}).get("consequence")),
                    }
                else:
                    return self._cancel_reconcile(cancellation_deadline, bound_confirmation, order_id=order_id)
            else:
                prepared = self._orders({"action": "cancel_prepare", "order_id": order_id, "_deadline": cancellation_deadline})
            if prepared.get("available") is not True:
                return prepared
            with self.store.locked() as state:
                existing = self._protected_request(state, "cancellation", idempotency_key, target_id=order_id)
                if existing is None:
                    current_pending = state.get("pending_cancellation")
                    if not isinstance(current_pending, Mapping) or current_pending.get("confirmation_id") != prepared["confirmation_id"]:
                        raise HouseholdError("cancellation state changed before binding its idempotency key")
                    self._bind_protected_request(state, "cancellation", idempotency_key, prepared["confirmation_id"], target_id=order_id)
                elif existing.get("confirmation_id") != prepared["confirmation_id"]:
                    raise HouseholdError("cancellation idempotency_key is bound to another attempt")
            result = self._cancel(
                "cancel_confirm",
                cancellation_deadline,
                order_id=order_id,
                confirmation_id=str(prepared.get("confirmation_id") or ""),
            )
            return {**result, "confirmation_id": prepared.get("confirmation_id"), "authorized_summary": {"order": prepared.get("order"), "tracking": prepared.get("tracking"), "consequence": prepared.get("consequence")}}
        if action == "cancel_reconcile":
            return self._cancel(action, cancellation_deadline, order_id=order_id,
                                confirmation_id=str(request.get("confirmation_id") or ""))
        raise HouseholdError("unknown order action")

    def _cancellation_order_unchanged(self, current, before):
        native = getattr(self.browser, "cancellation_order_unchanged", None)
        return native(current, before) if callable(native) else canonical(current) == canonical(before)

    def _cancellation_completed(self, order_id, current):
        native = getattr(self.browser, "native_cancellation_completed", None)
        if getattr(self.browser, "native_receipt_reconciliation", False) and callable(native):
            return native(order_id, current)
        return str((current.get("tracking") or {}).get("status") or "").casefold() in {"cancelled", "canceled"}

    def _store_cancellation_terminal(self, state, pending, terminal):
        if getattr(self.browser, "atomic_cancellation_dispatch", False) is True:
            notice = self.browser.recorded_cancellation_confirmation(state, pending)
            if notice is not None:
                terminal["merchant_confirmation"] = notice
        self._store_protected_result(state, pending["confirmation_id"], "cancellation", terminal,
                                     target_id=pending["order_id"])

    def _cancellation_replay(self, state, confirmation_id, order_id):
        result = self._read_protected_result(state, confirmation_id, "cancellation")
        if result and state.get("pending_cancellation") and state["protected_results"][confirmation_id].get("replaced_preview"):
            raise HouseholdError("cancellation confirmation does not match the prepared order")
        if result and order_id:
            target = state["protected_results"][confirmation_id].get("target_id")
            # Older receipts can have the order only inside the result.
            if ((target or result.get("order_id")) != order_id
                    or result.get("order_id", order_id) != order_id):
                raise HouseholdError("cancellation confirmation does not match the prepared order")
        return result

    def _supersede_cancellation_review(self, state, *, reconciling=False):
        """Run under the browser and state locks for claim or reconciliation."""
        from service_common import expired_bound_cancellation_review
        review = state["pending_cancellation"]
        linked = {}
        if not independent_cancellation_review(state):
            if not (reconciling and self.managed_recovery and expired_bound_cancellation_review(state, self._now())):
                raise HouseholdError("Finish or reconcile the pending order cancellation before checkout")
            self._cancellation_checkout_guard(state, review)
            linked["checkout_confirmation_id"] = review["checkout_confirmation_id"]
            linked["original_confirmation_id"] = state["pending_checkout"]["confirmation_id"]
        self._close_unused_cancellation(state, review, linked)

    def _close_expired_unbound_cancellation(self, state):
        """Under the state lock, leave dispatched checkout cleanup to reconciliation."""
        review = state.get("pending_cancellation")
        if not can_discard_expired_review(review, self._now()):
            return
        if self.managed_recovery and self.provider in {"oda", "mathem"}:
            checkout = state.get("pending_checkout")
            if unbound_cancellation_review(state) and (checkout is None or checkout.get("status") == "awaiting_confirmation"):
                # This order may be absent from the next page of merchant history.
                self._close_unused_cancellation(state, review, {})
        else:
            state["pending_cancellation"] = None

    def _close_unused_cancellation(self, state, review, linked):
        self._store_protected_result(state, review["confirmation_id"], "cancellation", {
            "status": "not_dispatched", "confirmation_id": review["confirmation_id"],
            "order_id": review["order_id"], "cancelled": False, "retry_allowed": False,
            "next": "This cancellation review closed without dispatch. Check the order before requesting a fresh cancellation.",
            **linked,
        }, target_id=review["order_id"])
        state["pending_cancellation"] = None

    def _cancel(
        self,
        action: str,
        deadline: float | None = None,
        *,
        order_id: str = "",
        confirmation_id: str = "",
    ) -> dict[str, Any]:
        if action == "cancel_reconcile":
            return self._cancel_reconcile(deadline, confirmation_id, order_id=order_id)
        with self.store.locked() as state:
            pending = deepcopy(state.get("pending_cancellation"))
            recovered = self._cancellation_replay(state, confirmation_id, order_id)
        if recovered:
            return recovered
        if not pending:
            raise HouseholdError("no order cancellation is pending")
        if order_id != pending.get("order_id") or confirmation_id != pending.get("confirmation_id"):
            raise HouseholdError("cancellation confirmation does not match the prepared order")
        if confirmation_deadline_expired(pending, self._now()):
            raise HouseholdError("cancellation confirmation expired")
        current = self._orders({"action": "get", "order_id": order_id, "_deadline": deadline})
        if pending["status"] != "awaiting_confirmation" or not self._cancellation_order_unchanged(current, pending["before"]):
            raise HouseholdError("the order changed; ask for a new cancellation confirmation")
        if self.provider in {"oda", "mathem"}:
            require_order_binding(pending["browser"].get("binding"))
        atomic_dispatch = getattr(self.browser, "atomic_cancellation_dispatch", False) is True
        with self._browser_operation(deadline):
            with self.store.locked() as state:
                current_pending = state.get("pending_cancellation")
                if not current_pending or current_pending.get("status") != "awaiting_confirmation" or canonical(current_pending) != canonical(pending):
                    raise HouseholdError("no fresh cancellation confirmation is pending")
                self._cancellation_checkout_guard(state, pending)
                if not atomic_dispatch:
                    current_pending["status"] = pending["status"] = "clicking"

            def before_click(record_dispatch=None) -> None:
                if confirmation_deadline_expired(pending, self._now()):
                    raise CancellationPreconditionError("cancellation confirmation expired before the final click")
                if pending.get("order_change_digest"):
                    try:
                        fresh_order = self._orders({"action": "get", "order_id": order_id, "_deadline": deadline})
                    except HouseholdError as exc:
                        raise CancellationPreconditionError(str(exc)) from exc
                    if canonical(fresh_order) != canonical(pending["before"]):
                        raise CancellationPreconditionError("the merchant order changed before the final cancellation click")
                with self.store.locked() as state:
                    current_pending = state.get("pending_cancellation")
                    if canonical(current_pending) != canonical(pending):
                        raise CancellationPreconditionError("cancellation confirmation changed before the final click")
                    try:
                        self._cancellation_checkout_guard(state, pending)
                    except HouseholdError as exc:
                        raise CancellationPreconditionError(str(exc)) from exc
                    if atomic_dispatch:
                        # The native permit and its pending status must survive together.
                        record_dispatch(state)
                        current_pending["status"] = "clicking"
                if atomic_dispatch:
                    pending["status"] = "clicking"
            submit_returned = False
            try:
                self.browser.submit_cancellation(
                    order_id,
                    current["order"],
                    pending["browser"],
                    before_click,
                    deadline=deadline,
                )
                submit_returned = True
                if getattr(self.browser, "native_receipt_reconciliation", False):
                    current = self._orders({"action": "get", "order_id": order_id, "_deadline": deadline})
                    tracking = current["tracking"]
                else:
                    tracking = self.provider_client.call("order_tracking", {"order_number": order_id}, deadline=deadline)
                    require_provider_identity(tracking, order_id, tracking=True)
                    current = {"order": current["order"], "tracking": tracking}
                if self.provider in {"oda", "mathem"}:
                    self.browser.read_order_binding(order_id, current["order"], deadline=deadline,
                                                    expected_binding=require_order_binding(pending["browser"].get("binding")))
            except CancellationPreconditionError as exc:
                if submit_returned:
                    exc.outcome_unknown = True
                    raise
                with self.store.locked() as state:
                    if state.get("pending_cancellation") == pending:
                        self._store_protected_result(state, confirmation_id, "cancellation", {
                            "status": "not_dispatched", "confirmation_id": confirmation_id, "cancelled": False,
                            "order_id": order_id, "retry_allowed": False,
                            "next": "Prepare a fresh cancellation. For standing authorization, use a new intent key.",
                        }, target_id=order_id)
                        state["pending_cancellation"] = None
                raise
            except HouseholdError as exc:
                exc.outcome_unknown = True
                try:
                    with self.store.locked() as state:
                        if state.get("pending_cancellation") == pending:
                            state["pending_cancellation"]["status"] = "uncertain"
                finally:
                    raise exc
            cancelled = self._cancellation_completed(order_id, current)
            with self.store.locked() as state:
                if canonical(state.get("pending_cancellation")) != canonical(pending):
                    raise HouseholdError("cancellation state changed while reconciling the order")
                if cancelled:
                    bound_checkout = self._cancellation_checkout_guard(state, pending)
                    state["pending_cancellation"] = None
                    self._mark_order_cancelled(
                        state, order_id, provider=self.provider, active_provider=self.provider,
                    )
                    if bound_checkout is not None:
                        self._archive_cancelled_checkout(state, bound_checkout, order_id)
                    terminal = {
                        "cancelled": True, "order_id": order_id,
                        "tracking_status": None if getattr(self.browser, "native_receipt_reconciliation", False) else str(tracking.get("status") or "").casefold(),
                        **({"merchant_evidence": {"status": current["order"]["status"], "source": current["order"]["source"]}}
                           if getattr(self.browser, "native_receipt_reconciliation", False) else {}),
                        "retry_allowed": False, "confirmation_id": pending["confirmation_id"],
                        "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"},
                    }
                    self._store_cancellation_terminal(state, pending, terminal)
                else:
                    state["pending_cancellation"]["status"] = "uncertain"
        return {**(terminal if cancelled else {}), "cancelled": cancelled, "tracking": current["tracking"], "retry_allowed": False}

    @staticmethod
    def _prune_order_snapshots(state: dict[str, Any], *, keep_order_id: str | None = None) -> None:
        keep = {str(keep_order_id)} if keep_order_id else set()
        terminal = set()
        snapshots = state.setdefault("order_snapshots", {})
        snapshot_times = state.setdefault("order_snapshot_times", {})
        snapshot_providers = state.setdefault("order_snapshot_providers", {})
        active_provider = state.get("provider")
        current = state.get("menu")
        if isinstance(current, Mapping) and current.get("order_id"):
            current_order_id = str(current["order_id"])
            if snapshot_providers.get(current_order_id) == active_provider:
                keep.add(current_order_id)
        for job in state.get("email_jobs", []):
            if not isinstance(job, Mapping) or not job.get("order_id"):
                continue
            order_id = str(job["order_id"])
            if email_job_provider(job) != snapshot_providers.get(order_id):
                continue
            if job.get("status") in {"pending", "claimed", "sending"}:
                keep.add(order_id)
            elif job.get("status") in {"sent", "cancelled", "invalid"} and not (job.get("trigger") == "after_purchase" and job.get("status") == "sent"):
                terminal.add(order_id)
        unscheduled = [
            (str(snapshot_times.get(order_id) or ""), order_id)
            for order_id in snapshots
            if order_id not in keep and order_id not in terminal
        ]
        keep.update(order_id for _recorded_at, order_id in sorted(unscheduled)[-20:])
        for order_id in list(snapshots):
            if order_id not in keep:
                snapshots.pop(order_id, None)
                snapshot_times.pop(order_id, None)
                snapshot_providers.pop(order_id, None)

    def _mark_order_cancelled(self,
        state: dict[str, Any], order_id: str, *, provider: str | None = None,
        active_provider: str | None = None,
    ) -> None:
        for job in state["email_jobs"]:
            provider_matches = provider is None or email_job_provider(job) == provider
            if provider_matches and job.get("order_id") == order_id and job.get("status") in {"pending", "claimed"}:
                job["status"] = "cancelled"
                job.pop("claim_token", None)
                job.pop("claim_expires_at", None)
                job.pop("html", None)
                job.pop("menu_snapshot", None)
                job.pop("subject", None)
        if provider is not None and provider != active_provider:
            return
        removed_fulfillments = [value for value in state.get('recurring_fulfilled', {}).values()
            if value.get('order_id') == order_id and value.get('provider', active_provider) == active_provider]
        state['recurring_fulfilled'] = {key: value for key, value in state.get('recurring_fulfilled', {}).items()
            if not (value.get('order_id') == order_id and value.get('provider', active_provider) == active_provider)}
        for recurring in state.get('recurring_items', []):
            original_id = str(recurring.get('product_id'))
            schedule = recurring.get('schedule') or {}
            if schedule.get('unit') != 'days' or not any(
                    r.get('original_product_id') == original_id and r.get('schedule') == schedule for r in removed_fulfillments):
                continue
            remaining = [r['fulfilled_on'] for r in state['recurring_fulfilled'].values()
                if r.get('provider') == active_provider and r.get('original_product_id') == original_id
                and r.get('schedule') == schedule and r.get('fulfilled_on')]
            if remaining:
                recurring['last_fulfilled_on'] = max(remaining)
            else:
                recurring.pop('last_fulfilled_on', None)
        snapshot = state.get("order_snapshots", {}).get(order_id)
        snapshot_menu_id = snapshot.get("menu_id") if isinstance(snapshot, Mapping) else None
        for menu_id, usage in state.get("recipe_usage", {}).items():
            if isinstance(usage, dict) and usage.get("order_id") == order_id and usage.get("status") == "ordered":
                usage["previous_status"] = "ordered"
                usage["status"] = (
                    "cancelled" if menu_id == snapshot_menu_id
                    and not self._menu_usage_still_active(state, menu_id) else "planned"
                )
                usage["cancelled_order_id"] = order_id
                usage["order_id"] = None
                usage["updated_at"] = self._now().isoformat()
        current = state.get("menu")
        if isinstance(current, dict) and current.get("order_id") == order_id:
            current["phase"] = "draft"
            current.pop("order_id", None)
        if isinstance(snapshot, Mapping):
            self._release_detached_menu_usage(state, snapshot)
            snapshot["phase"] = "cancelled"
        OrderOperations._prune_order_snapshots(state)

    def _cancel_reconcile(self, deadline: float | None = None, confirmation_id: str = "", *,
                          order_id: str = "") -> dict[str, Any]:
        with self._browser_operation(deadline):
            with self.store.locked() as state:
                pending = deepcopy(state.get("pending_cancellation"))
                recovered = self._cancellation_replay(state, confirmation_id, order_id) if confirmation_id else None
            if recovered:
                return recovered
            if confirmation_id and isinstance(pending, Mapping) and pending.get("confirmation_id") != confirmation_id:
                raise HouseholdError("cancellation reconciliation does not match the pending attempt")
            if not pending:
                raise HouseholdError("no order cancellation is pending")
            if order_id and order_id != pending.get("order_id"):
                raise HouseholdError("cancellation reconciliation does not match the pending order")
            if pending.get("status") not in {"clicking", "uncertain"}:
                raise HouseholdError("cancellation has not reached reconciliation")
            order_id = pending["order_id"]
            current = self._orders({"action": "get", "order_id": order_id, "_deadline": deadline})
            cancelled = self._cancellation_completed(order_id, current)
            if self.provider in {"oda", "mathem"}:
                self.browser.read_order_binding(order_id, current["order"], deadline=deadline,
                                                expected_binding=require_order_binding(pending["browser"].get("binding")))
            with self.store.locked() as state:
                if canonical(state.get("pending_cancellation")) != canonical(pending):
                    raise HouseholdError("cancellation state changed while reconciling the order")
                if cancelled:
                    bound_checkout = self._cancellation_checkout_guard(state, pending)
                    state["pending_cancellation"] = None
                    self._mark_order_cancelled(
                        state, order_id, provider=self.provider, active_provider=self.provider,
                    )
                    if bound_checkout is not None:
                        self._archive_cancelled_checkout(state, bound_checkout, order_id)
                    terminal = {
                        "cancelled": True, "order_id": order_id,
                        "tracking_status": None if getattr(self.browser, "native_receipt_reconciliation", False) else str((current.get("tracking") or {}).get("status") or "").casefold(),
                        **({"merchant_evidence": {"status": current["order"]["status"], "source": current["order"]["source"]}}
                           if getattr(self.browser, "native_receipt_reconciliation", False) else {}),
                        "retry_allowed": False, "confirmation_id": pending["confirmation_id"],
                        "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"},
                    }
                    self._store_cancellation_terminal(state, pending, terminal)
                elif (str(current["tracking"].get("status") or "").casefold() == "delivered"
                      and (self.provider in {"oda", "mathem"}
                           or getattr(self.browser, "cancellation_checks_delivery", False) is True)):
                    terminal = {"cancelled": False, "status": "delivered", "retry_allowed": False,
                                "order_id": order_id, "confirmation_id": pending["confirmation_id"],
                                "tracking_status": "delivered",
                                "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"}}
                    self._store_cancellation_terminal(state, pending, terminal)
                    state["pending_cancellation"] = None
                    return terminal
                else:
                    state["pending_cancellation"]["status"] = "uncertain"
            return {**(terminal if cancelled else {}), "cancelled": cancelled, "tracking": current["tracking"], "retry_allowed": False}

    def _checkout_dietary(self, summary, deadline=None):
        from dietary_assessment import assess, digest, retail_evidence, rules
        from product_planner import nonfood_candidate
        from product_observations import IncompleteProductBatch
        profile = self.store.read()['profile']
        findings = []
        if rules(profile):
            items = [item for item in summary.get('items', []) if not nonfood_candidate(item)]
            search_results = {}
            batch = getattr(self.provider_client, 'product_search_batch', None)
            if self.provider == 'oda' and callable(batch):
                queries = list(dict.fromkeys(item.get('name') or str(item.get('product_id')) for item in items))
                for offset in range(0, len(queries), 8):
                    group = queries[offset:offset + 8]
                    try:
                        search_results.update(batch(group, size=20, deadline=deadline))
                    except IncompleteProductBatch as exc:
                        search_results.update(exc.observations)
                    except HouseholdError:
                        pass  # Fall back to exact single-query reads below.
            reader = getattr(self.provider_client, 'product_dietary_evidence', None)
            details = {}
            if self.provider == 'oda' and reader is not None and items:
                references = list(dict.fromkeys(item.get('product_id') for item in items))

                def read_detail(reference):
                    try:
                        return reader(reference, deadline=deadline)
                    except HouseholdError:
                        return None

                with ThreadPoolExecutor(max_workers=min(4, len(references))) as pool:
                    details = dict(zip(references, pool.map(read_detail, references)))
            for item in items:
                reference = item.get('product_id')
                product = {'product_ref': reference, 'name': item.get('name'), 'dietary_evidence': {}}
                query = item.get('name') or str(reference)
                try:
                    observed = search_results.get(query)
                    if observed is None:
                        observed = self.provider_client.call('product_search', {'queries': [query], 'page': 1, 'size': 20}, deadline=deadline)
                    matches = [p for p in observed.get('products', []) if str(p.get('product_ref')) == str(reference)]
                    if observed.get('provider') == self.provider and len(matches) == 1:
                        product = matches[0]
                except HouseholdError:
                    pass
                detail = details.get(reference)
                if reader is not None and self.provider != 'oda':
                    try:
                        detail = reader(reference, deadline=deadline)
                    except HouseholdError:
                        pass
                product = {**product, 'dietary_evidence': retail_evidence(
                    product, detail if isinstance(detail, Mapping) else {}, cart_name=item.get('name'))}
                # Unknown preferences are not actionable findings. In particular,
                # a tissue box need not certify that it contains no white rice.
                findings.extend(f for f in assess(profile, product)
                                if not (f['kind'] in {'preference', 'never_buy'} and f['condition'] == 'unknown'))
        value = {'findings': findings, 'profile_digest': digest({'diet': profile['diet'], 'equipment': profile['meals'].get('equipment', [])})}
        value['assessment_digest'] = digest(value)
        return value

    def _checkout_notice(self, confirmation_id, phase, payload):
        from dietary_assessment import digest
        descriptions = {'unknown': 'information unresolved', 'preference_deviation': 'preference deviation',
                        'sensitivity_conflict': 'contains a sensitivity-related ingredient', 'conflict': 'excluded ingredient'}
        lines = [f"{f['item']} (product {f['product_ref']}): {f['kind']} / {f['term']} — {descriptions.get(f['condition'], f['condition'])}."
                 + (f" Source: {f['evidence']['source_url']}" if f.get('evidence', {}).get('source_url') else ' Product information is incomplete.')
                 for f in payload.get('findings', [])]
        shortfall = payload.get('menu_shortfall', (payload.get('summary') or {}).get('menu_shortfall', []))
        lines.extend(f"Incomplete menu shopping: {row['name']} (product {row['product_id']}): "
                     f"{row['live_quantity']} of {row['required_quantity']} required packages; "
                     f"{row['missing_quantity']} missing." for row in shortfall)
        summary = payload.get('summary') or {}
        if 'merchant_summary_total' in summary:
            lines.append(f"Payment due now: {summary['total']:.2f} SEK. "
                         f"The merchant overview separately shows {summary['merchant_summary_total']:.2f} SEK; "
                         "the payment button uses the amount due now.")
        if phase == 'before_dispatch':
            message = f"Before checkout at {self.provider.upper()}:\n" + '\n'.join(lines) + "\nProceeding under your accepted rule after this notice; no reply is required."
        else:
            options = payload['correction_options']
            message = f"Order {payload['order_id']} accepted at {self.provider.upper()} (provider status: {payload.get('tracking_status') or 'confirmed'}).\n" + '\n'.join(lines)
            payment = payload['payment']
            message += f"\nBank payment authorization: {payment['authorization']}; charge: {payment['charge']}."
            availability = {'additions_and_reductions': 'additions and reductions currently supported', 'unavailable': 'currently unavailable',
                            'unknown': 'unknown', 'requires_current_provider_review': 'requires current provider review',
                            'manual_provider_review': 'manual provider review only'}
            message += '\nCurrent editing: ' + availability[options['edit_availability']] + '. ' + options['message']
            message += '\nModification deadline: ' + (options['deadline'] or options.get('deadline_text') or 'unknown') + '.'
            if options.get('cancellation_deadline_text'):
                message += '\nCancellation deadline: ' + options['cancellation_deadline_text']
        payload = {**deepcopy(payload), 'message': message}
        key = digest({'confirmation_id': confirmation_id, 'phase': phase, 'payload': payload})
        with self.store.locked() as state:
            notices = state.setdefault('checkout_notices', {})
            existing = notices.get(key)
            if existing:
                return {**deepcopy(existing), 'dispatch': False}
            if len(notices) >= 2000:
                raise HouseholdError('checkout notice journal is full')
            notice = {'notice_token': key, 'confirmation_id': confirmation_id, 'phase': phase,
                      'payload': deepcopy(payload), 'status': 'sending', 'delivered': False}
            notices[key] = notice
            return {**deepcopy(notice), 'dispatch': True,
                    'next': 'Send payload.message exactly once through the existing authorized native household messaging route. Record the actual sender outcome with notice_result, then resume checkout confirm with this confirmation_id (or the same submit idempotency key / auto occurrence). No user reply is required. An uncertain send must be reconciled, never resent blindly.'}

    def _checkout_notice_result(self, request):
        outcome = request.get('send_outcome')
        receipt = request.get('sender_receipt')
        if outcome not in {'sent', 'not_sent', 'unknown'} or not isinstance(receipt, str) or not 1 <= len(receipt.strip()) <= 1000:
            raise HouseholdError('notice_result requires actual native sender outcome and bounded sender receipt')
        with self.store.locked() as state:
            notice = state.get('checkout_notices', {}).get(request.get('notice_token'))
            if not notice:
                raise HouseholdError('notice token does not identify an existing dispatch')
            if notice['status'] == 'sent' and (outcome != 'sent' or notice.get('sender_receipt') != receipt):
                raise HouseholdError('a verified sent notice cannot be overwritten')
            notice.update(status=outcome, delivered=outcome == 'sent', sender_receipt=receipt)
            return {key: deepcopy(value) for key, value in notice.items() if key != "payload"}

    def _dietary_checkout_gate(self, pending, request=None):
        from dietary_assessment import covered
        request = request or {}
        findings = pending.get('dietary_assessment', {}).get('findings', [])
        material = [f for f in findings if f['condition'] != 'compatible_label']
        blocked = [f for f in material if f['blocked']]
        if blocked:
            return {'confirmed': False, 'dietary_review_required': True, 'findings': blocked,
                    'reason': 'Choose another item for each documented allergy or never-buy conflict; the order remains incomplete.'}
        reviewed = request.get('dietary_review') or []
        if not isinstance(reviewed, list) or any(not isinstance(v, str) for v in reviewed) or len(reviewed) != len(set(reviewed)) or not set(reviewed) <= {f['finding_id'] for f in findings}:
            raise HouseholdError('dietary_review must contain distinct current-summary finding IDs actually reviewed in the final confirmation')
        review_digest = request.get('dietary_review_digest')
        if review_digest is not None:
            if review_digest != pending.get('dietary_assessment', {}).get('assessment_digest'):
                raise HouseholdError('dietary review changed; review the current checkout summary')
            # The enclosing confirm binds the exact pending confirmation and
            # revalidates its cart/profile/evidence before reaching this gate.
            reviewed = [f['finding_id'] for f in material]
        manually_reviewed = bool(reviewed) and {f['finding_id'] for f in material} <= set(reviewed)
        automatic = pending.get('automatic_checkout') or (self.confirmation_policy == 'standing' and not manually_reviewed)
        profile = self.store.read()['profile']
        if automatic:
            uncovered = [f for f in material if not covered(profile, f)]
        else:
            uncovered = [f for f in material if f['kind'] in {'allergy', 'never_buy', 'allergy_or_sensitivity', 'preference'} and f['finding_id'] not in reviewed]
        if uncovered:
            return {'confirmed': False, 'dietary_review_required': True, 'findings': uncovered,
                    'reason': 'Affected-item review or an explicitly covering standing uncertainty rule is required; other work may continue.'}
        if automatic and material:
            notice = self._checkout_notice(pending['confirmation_id'], 'before_dispatch', {'provider': self.provider, 'summary': pending['summary'], 'findings': material})
            if notice['status'] != 'sent':
                return {'confirmed': False, 'notification_required': True, 'notice': notice,
                        'reason': 'The required pre-dispatch notice has no verified successful sender result.'}
        return None

    def _checkout_result_notice(self, result):
        confirmation_id = result.get('confirmation_id')
        if not result.get('confirmed') or not confirmation_id:
            return result
        state = self.store.read()
        before = next((n for n in state.get('checkout_notices', {}).values() if n['confirmation_id'] == confirmation_id and n['phase'] == 'before_dispatch'), None)
        if not before and result.get('original_confirmation_id'):
            confirmation_id = result['original_confirmation_id']
            before = next((n for n in state.get('checkout_notices', {}).values() if n['confirmation_id'] == confirmation_id and n['phase'] == 'before_dispatch'), None)
        if not before:
            return result
        existing = next((n for n in state.get('checkout_notices', {}).values() if n['confirmation_id'] == confirmation_id and n['phase'] == 'after_reconciliation'), None)
        if existing:
            return {**result, 'notice': {**deepcopy(existing), 'dispatch': False}}
        order_id = result.get('order_id')
        options = {'edit_availability': 'unknown', 'deadline': None, 'deadline_status': 'unknown',
                   'message': 'Edit availability and deadline are unknown; removal, replacement and refund are not guaranteed.'}
        try:
            current = self._orders({'action': 'get', 'order_id': order_id})
            status = str((current.get('tracking') or {}).get('status') or '').casefold()
            for source_name in ('tracking', 'order'):
                raw_deadline = (current.get(source_name) or {}).get('modificationDeadline')
                try:
                    parsed_deadline = datetime.fromisoformat(raw_deadline.replace('Z', '+00:00')) if isinstance(raw_deadline, str) else None
                except ValueError:
                    parsed_deadline = None
                if parsed_deadline is not None and parsed_deadline.tzinfo is not None:
                    options.update(deadline=parsed_deadline.isoformat(), deadline_status='provider_reported', deadline_source=source_name + '.modificationDeadline')
                    break
            if self.provider == 'oda':
                options.update(edit_availability='additions_and_reductions' if status == 'paid_and_modifiable' else 'unavailable' if status in {'paid_and_not_modifiable', 'picking', 'shipped', 'delivered', 'cancelled', 'canceled'} else 'unknown',
                               message='User-directed additions and guarded reductions are supported while this order remains modifiable. Cancellation and delivery changes use their separate protected reviews. Replacement and bank-refund settlement are not promised.')
            elif self.provider == 'meny':
                options.update(edit_availability='requires_current_provider_review', message='MENY full-order editing requires a current editable order, another checkout and Vipps approval; no removal/refund guarantee.')
            else:
                if status == 'paid_and_modifiable' and self.browser is not None:
                    options.update(edit_availability='additions_and_reductions',
                        message='User-directed additions use the original order and another protected checkout. Guarded reductions use Mathem\'s native removal page. Cancellation requires a fresh available cancellation review. Moving delivery preserves goods and requires a fresh original/new full-total review; a higher total requires approval unless covered by the authorized price limit. Replacement, bank-refund settlement and payment release are not promised.')
                    followup_deadline = time.monotonic() + 90
                    with self._browser_operation(followup_deadline):
                        # A terminal-result replay may run while a newer
                        # checkout owns the browser, including a bank challenge.
                        followup = ({} if self.store.read().get('pending_checkout') else
                                    self.browser.order_followup(order_id, current['order'], deadline=followup_deadline))
                    options.update(followup)
                    if followup.get('deadline_text'):
                        options.update(deadline_status='provider_reported_text', deadline_source='mathem_order_page')
                elif status in {'paid_and_not_modifiable', 'picking', 'shipped', 'delivered', 'cancelled', 'canceled'}:
                    options.update(edit_availability='unavailable', message='This order is no longer modifiable. Refund and payment release are not established.')
                else:
                    options.update(edit_availability='manual_provider_review', message='Review current changes with Mathem; no automatic edit or refund promise.')
        except HouseholdError:
            pass
        notice = self._checkout_notice(confirmation_id, 'after_reconciliation', {'provider': self.provider, 'confirmed': True,
            'order_id': order_id, 'tracking_status': result.get('tracking_status'),
            'payment': result.get('payment') or self._payment_evidence(result.get('tracking_status')),
            'menu_shortfall': deepcopy(result.get('menu_shortfall', [])),
            'findings': before['payload']['findings'], 'correction_options': options})
        return {**result, 'notice': notice}

    def _checkout(self, request):
        if "closure_review_digest" in request and request.get("action") != "close_unattributed":
            raise HouseholdError("Only close_unattributed accepts closure_review_digest")
        if request.get("action") == "review_findings":
            from agent_views import checkout_findings_page
            pending = (getattr(self, "_manual_review", None) if self.provider == "mathem" and self.browser is None
                       else self.store.read().get("pending_checkout"))
            return checkout_findings_page(pending, request)
        if request.get('action') == 'notice_result':
            return self._checkout_notice_result(request)
        return self._checkout_result_notice(self._checkout_operation(request))

    def _review_buys_menu(self, review):
        if review.get("cart_only") or review.get("order_change"):
            return False
        attribution = review["summary"].get("menu_attribution")
        if attribution is None:  # Reviews created before attribution was stored.
            attribution = self._checkout_menu_attribution(review.get("menu"), review.get("cart_plan"))
        return attribution == "menu_bound"

    @staticmethod
    def _guard_retired_menu(state, review=None):
        if review is not None:
            summary = review.get("summary") or {}
            checkout_retirement.guard_unattributed_basket(
                state, summary, review.get("cart_plan") or state.get("cart_plan"),
                order_change=review.get("order_change"))
            if review.get("order_change"):
                return
            repeats = checkout_retirement.matching_retired_orders(state, summary, review.get("cart_plan"))
            if repeats != summary.get("retired_order_ids", []):
                raise HouseholdError("The retired Oda orders changed. Prepare a new checkout review.")
            if review.get("cart_only"):
                return
        menu = state.get("menu") if review is None else review.get("menu_ref") or review.get("menu")
        if checkout_retirement.unattributed_menu(state, menu):
            raise HouseholdError("This menu has an unattributed Oda checkout. Do not purchase it again.")
        if checkout_retirement.retired_menu_order_id(state, menu):
            if state["provider"] == "meny":
                raise HouseholdError(
                    "The owner linked this menu to an existing MENY order. Payment remains unknown. "
                    "Review the order and use a new menu for a new purchase."
                )
            raise HouseholdError(
                "This menu has a locally retired Oda checkout. Check the delivered receipt before shopping again. "
                "Payment settlement remains unknown. Use a new menu for a new purchase."
            )

    def _weekly_checkout_problem(self, state=None, *, review=None):
        if state is None:
            state = self.store.read()
        pending = state.get('pending_checkout') or {}
        if review is None and (state.get('order_change') or (pending and pending.get('status') != 'awaiting_confirmation')):
            return None  # Existing dispatches must reconcile before any new planning.
        if review is None:
            self._guard_retired_menu(state)
        menu, plan = state.get('menu'), state.get('cart_plan') or {}
        if ((review is not None and not self._review_buys_menu(review))
                or self._checkout_menu_attribution(menu, plan) != 'menu_bound'
                or not plan.get('product_plan_digest')):
            return {'confirmed': False, 'status': 'needs_input', 'reason': 'weekly_menu_products_incomplete',
                    'next': 'Apply the saved menu product plan and synchronize weekly goods before ordering.'}
        equipment = [i for i in assess_menu(state).get('issues', []) if i.get('code') == 'equipment_unavailable']
        if equipment:
            return {'confirmed': False, 'status': 'needs_input', 'reason': 'equipment_unavailable', 'issues': equipment,
                    'next': 'Resolve the weekly menu equipment requirement before checkout.'}
        scope, rows = self._menu_recurring_scope(state)
        due = [r['item'] for r in rows if r['decision'] != 'skip'] if plan.get('include_recurring', True) else []
        if canonical(due) != canonical(plan.get('recurring_items', [])):
            return {'confirmed': False, 'status': 'needs_input', 'reason': 'weekly_goods_changed',
                    'next': 'Synchronize cart action=weekly for this menu before preparing checkout.'}
        return None

    def _checkout_operation_timeout(self):
        return MENY_CHECKOUT_OPERATION_TIMEOUT if self.provider == "meny" else 240

    @staticmethod
    def _check_checkout_occurrence(state, occurrence, token, result):
        if not occurrence:
            return
        if isinstance(result, Mapping):
            if not result.get("confirmed"):
                return
            # Completion binds the original confirmation even after recovery.
            record = state.get("occurrences", {}).get(occurrence) if isinstance(occurrence, str) else None
            if (isinstance(record, Mapping) and record.get("status") == "completed"
                    and record.get("confirmation_id") == (result.get("original_confirmation_id") or token)
                    and record.get("order_id") == result.get("order_id")):
                return
        else:
            pending = state.get("pending_checkout") or {}
            if token and token not in (pending.get("confirmation_id"), (pending.get("recovery") or {}).get("confirmation_id")):
                return  # The caller rejects stale confirmations separately.
            if occurrence == pending.get("occurrence"):
                return
        raise HouseholdError("checkout confirmation belongs to a different purchase occurrence")

    def _cart_only_checkout_problem(self, state):
        plan = state.get("cart_plan") or {}
        if state.get("managed_product_apply_fence") or (
                plan.get("provider") == self.provider and plan.get("partial_product_plan_digest")):
            return {
                "confirmed": False,
                "status": "needs_input",
                "reason": "managed_product_apply_incomplete",
                "next": "Reconcile the cart and complete or clear the interrupted saved-menu product apply before checkout.",
            }
        return None

    def _checkout_operation(self, request: Mapping[str, Any]) -> dict[str, Any]:
        action = request.get("action", "prepare")
        if action in {"review_unattributed_closure", "close_unattributed"}:
            return unattributed_closure.handle(self, time.monotonic() + self._checkout_operation_timeout(), request)
        if "repeat_purchase_approved" in request and (
                request["repeat_purchase_approved"] is not True or action != "confirm"
                or self.provider != "oda" or request.get("scheduler") or not request.get("confirmation_id")):
            raise HouseholdError("Repeat purchase approval requires the exact interactive Oda confirmation")
        if "meny_retry_authorized" in request and (
                type(request["meny_retry_authorized"]) is not bool or action not in {"reconcile", "confirm"}
                or self.provider != "meny" or not isinstance(request.get("confirmation_id"), str)
                or not request["confirmation_id"] or request.get("scheduler") or request.get("occurrence")
                or any(request.get(field) for field in ("vipps_approval_completed", "vipps_request_not_received", "owner_payment_completed"))):
            raise HouseholdError("MENY retry requires one exact interactive confirmation or reconciliation")
        if "meny_order_relation" in request and action != "resolve_meny_order":
            raise HouseholdError("MENY order relation requires resolve_meny_order")
        if (any(key in request for key in ("expected_checkout_digest", "retirement_review_digest", "owner_authorization"))
                and action not in {"retire_attempt", "resolve_meny_order"}):
            raise HouseholdError("Owner evidence is available only for a reviewed local resolution")
        if "first_meal_date" in request and action != "prepare":
            raise HouseholdError("first_meal_date is a checkout preparation choice")
        if request.get("weekly") is not None and type(request["weekly"]) is not bool:
            raise HouseholdError("checkout weekly must be true or false")
        cart_only = request.get("cart_only")
        if cart_only is not None:
            if type(cart_only) is not bool:
                raise HouseholdError("checkout cart_only must be true or false")
            if cart_only and action not in {"prepare", "submit", "confirm"}:
                raise HouseholdError("cart_only is a purchase choice for checkout prepare, submit or confirm")
            if cart_only and request.get("weekly"):
                raise HouseholdError("cart_only buys the current cart without the saved menu; weekly buys for that menu. Choose one")
            if cart_only and request.get("recovery"):
                raise HouseholdError("cart_only applies to a new order review, not payment recovery")
            if cart_only and (request.get("occurrence") or request.get("scheduler") or request.get("order_id")):
                raise HouseholdError("cart_only applies only to an interactive new order of the current cart")
            pending = self.store.read().get("pending_checkout") or {}
            # Only an unsubmitted review can be checked against a different
            # intent. Retries and dispatched attempts reconcile normally.
            if (action == "confirm" and cart_only and not pending.get("cart_only")
                    and pending.get("status") == "awaiting_confirmation"
                    and pending.get("confirmation_id") == request.get("confirmation_id")):
                raise HouseholdError("This unsubmitted review is linked to the saved menu, not cart_only; nothing was submitted. "
                                     "Prepare a cart_only review to buy only the cart")
        if "delivery_price_approved" in request and (type(request["delivery_price_approved"]) is not bool or action != "confirm"):
            raise HouseholdError("delivery_price_approved is a boolean for one freshly reviewed checkout confirmation only")
        if self.provider == "mathem" and self.browser is None and action not in {"prepare", "auto"}:
            raise HouseholdError("Mathem checkout is manual; use prepare for the cart summary and finish at https://www.mathem.se/se/cart/")
        deadline = time.monotonic() + self._checkout_operation_timeout()
        if "recovery" in request and (type(request["recovery"]) is not bool or action != "prepare"):
            raise HouseholdError("recovery is a boolean option for checkout prepare only")
        if "checkout_payment" in request and action not in {"prepare", "switch_payment"}:
            raise HouseholdError("checkout_payment override is available only during preparation or an explicit payment switch")
        if "identity_review" in request and (
                action != "prepare" or not isinstance(request["identity_review"], Mapping)
                or request.get("recovery") or request.get("occurrence") or request.get("scheduler")
                or self.provider not in {"oda", "mathem"}):
            raise HouseholdError("identity_review is available only for a manual Oda/Mathem new-checkout preparation")
        if "vipps_request_not_received" in request and not (
            request.get("vipps_request_not_received") is True
            and (
                (action == "prepare" and request.get("recovery")
                 and request.get("order_id") is not None)
                or action == "reconcile"
                or action == "abandon_unpaid"
            )
        ):
            raise HouseholdError(
                "vipps_request_not_received is true only for exact Oda recovery preparation, reconciliation or abandonment"
            )
        if "vipps_approval_completed" in request and not (
            action == "reconcile" and request.get("vipps_approval_completed") is True
        ):
            raise HouseholdError("vipps_approval_completed is true only for exact Oda recovery reconciliation")
        if "owner_payment_completed" in request and not (
            action == "reconcile" and request.get("owner_payment_completed") is True
            and not request.get("vipps_approval_completed")
            and not request.get("vipps_request_not_received")
        ):
            raise HouseholdError("owner_payment_completed is true only for exact externally completed payment reconciliation")
        if (request.get("vipps_request_not_received") is True
                and request.get("vipps_approval_completed") is True):
            raise HouseholdError("Vipps approval and no-request evidence cannot describe the same reconciliation")
        if (action == "prepare" and request.get("recovery") and request.get("order_id") is not None
                and (
                    request.get("vipps_request_not_received") is not True
                    or not isinstance(request.get("confirmation_id"), str)
                    or not request["confirmation_id"]
                )):
            raise HouseholdError("Exact Oda recovery requires the original or current confirmation and the owner's current no-request report")
        if action == "abandon_unpaid" and (
                request.get("vipps_request_not_received") is not True
                or not isinstance(request.get("confirmation_id"), str)
                or not request["confirmation_id"]
                or not isinstance(request.get("order_id"), str)
                or not request["order_id"]):
            raise HouseholdError(
                "Abandoning an unpaid Oda order requires its exact order_id, current recovery confirmation and the owner's no-request report"
            )
        if "order_id" in request and not (
                action == "prepare"
                or action in {"abandon_unpaid", "review_retirement", "retire_attempt", "review_meny_order", "resolve_meny_order"}):
            state = self.store.read()
            legacy_result = None
            if action == "confirm":
                legacy_result = self._read_protected_result(
                    state, str(request.get("confirmation_id") or ""), "checkout"
                )
            elif action == "submit":
                key = self._idempotency_key(request.get("idempotency_key"), "checkout")
                protected = self._protected_request(state, "checkout", key)
                legacy_result = protected.get("result") if isinstance(protected, Mapping) else None
            if (not isinstance(legacy_result, Mapping)
                    or str(legacy_result.get("order_id") or "") != str(request.get("order_id") or "")):
                raise HouseholdError("order_id is available only for exact-order recovery preparation")
        if action in {"review_retirement", "retire_attempt"}:
            return self._checkout_retire_attempt(deadline, request)
        if action in {"review_meny_order", "resolve_meny_order"}:
            return meny_order_review.handle(self, deadline, request)
        if action == "switch_payment":
            return self._checkout_switch_payment(deadline, request.get("confirmation_id"), request.get("checkout_payment"))
        if action == "discard_review":
            token = request.get("confirmation_id")
            with self._browser_operation(deadline), self.store.locked() as state:
                previous_result = self._read_protected_result(state, token, "checkout") if isinstance(token, str) else None
                if previous_result and previous_result.get("status") == "review_discarded":
                    return previous_result
                pending = state.get("pending_checkout") or {}
                child = pending.get("recovery")
                review = child or pending
                if (not token or review.get("status") != "awaiting_confirmation"
                        or token != review.get("confirmation_id") or state.get("pending_cancellation")):
                    raise HouseholdError("discard_review requires the current unsubmitted confirmation")
                receipt = {"status": "review_discarded", "confirmation_id": token, "confirmed": False,
                           "retry_allowed": False, "original_confirmation_id": pending["confirmation_id"]}
                if child:
                    if "restore_recovery" not in child:
                        raise HouseholdError("this older recovery review lacks the original attempt binding; reconcile its current confirmation")
                    prior = child["restore_recovery"]
                    if prior is None:
                        pending.pop("recovery")
                    else:
                        pending["recovery"] = deepcopy(prior)
                    receipt["active_confirmation_id"] = (prior or pending)["confirmation_id"]
                else:
                    state["pending_checkout"] = None
                self._store_protected_result(state, token, "checkout", receipt)
            return receipt
        if action == "abort_payment":
            return self._checkout_abort_payment(deadline, request.get("confirmation_id"))
        if action == "abandon_unpaid":
            return self._checkout_abandon_unpaid(
                deadline,
                str(request["confirmation_id"]),
                str(request["order_id"]),
            )
        if action == "renew_review":
            original = request.get("confirmation_id")
            if not isinstance(original, str) or not original:
                raise HouseholdError("review renewal requires the original checkout confirmation_id")
            if request.get("occurrence"):
                raise HouseholdError("renew_review is for interactive reviews; prepare checkout for the cart_ready occurrence")
            return self._checkout_prepare(deadline, renew_confirmation_id=original)
        if action == "prepare" and request.get("recovery"):
            return self._checkout_recovery_prepare(
                deadline,
                request.get("checkout_payment"),
                request.get("order_id"),
                request.get("confirmation_id"),
            )
        if action == "prepare":
            if request.get("weekly") and (problem := self._weekly_checkout_problem()):
                return problem
            occurrence = str(request.get("occurrence") or "") or None
            state = self.store.read()
            observation = state.get("delivery_selection")
            scope = observation.get("scope") if isinstance(observation, Mapping) else None
            scoped_occurrence = scope.get("occurrence") if isinstance(scope, Mapping) else None
            scoped_record = state.get("occurrences", {}).get(scoped_occurrence)
            if (
                occurrence is None
                and scoped_occurrence
                and isinstance(scoped_record, Mapping)
                and scoped_record.get("status") == "cart_ready"
            ):
                raise HouseholdError("carry the cart_ready occurrence into checkout prepare")
            if occurrence is not None:
                record = state.get("occurrences", {}).get(occurrence)
                if not isinstance(record, Mapping) or record.get("status") != "cart_ready":
                    raise HouseholdError("checkout occurrence is not a cart_ready scheduled run")
            return self._checkout_prepare(
                deadline,
                occurrence=occurrence,
                cart_ready_continuation=occurrence is not None,
                payment_override=request.get("checkout_payment"),
                requested_order_id=request.get("order_id"),
                identity_review=request.get("identity_review"),
                first_meal_date=request.get("first_meal_date"),
                cart_only=bool(cart_only),
                weekly=bool(request.get("weekly")),
            )
        if action == "confirm":
            return self._checkout_confirm(deadline, str(request.get("confirmation_id") or ""), request=request)
        if action == "submit":
            idempotency_key = self._idempotency_key(request.get("idempotency_key"), "checkout")
            occurrence = request.get("occurrence")
            with self.store.locked() as state:
                pending = deepcopy(state.get("pending_checkout"))
                protected_request = deepcopy(self._protected_request(state, "checkout", idempotency_key))
                if protected_request:
                    self._check_checkout_occurrence(state, occurrence, protected_request.get("confirmation_id"),
                                                    protected_request.get("result"))
            if self.confirmation_policy != "standing" and not ((pending or {}).get("order_change") or {}).get("requested_delivery"):
                if protected_request and isinstance(protected_request.get("result"), Mapping):
                    return {**self._protected_result_view(protected_request["result"], "checkout"), "idempotent": True}
                if protected_request and (not pending or pending.get("status") != "awaiting_confirmation"):
                    return self._checkout_reconcile(deadline, str(protected_request.get("confirmation_id") or ""))
                raise HouseholdError("standing authorization is not configured; prepare checkout and ask for confirmation")
            if protected_request:
                if isinstance(protected_request.get("result"), Mapping):
                    return {**self._protected_result_view(protected_request["result"], "checkout"), "idempotent": True}
                bound_confirmation = str(protected_request.get("confirmation_id") or "")
                if not bound_confirmation:
                    raise HouseholdError("checkout idempotency record is incomplete; reconcile before retrying")
                if pending and pending.get("confirmation_id") == bound_confirmation and pending.get("status") == "awaiting_confirmation" and not expired_awaiting_confirmation(pending, self._now()):
                    if cart_only and not pending.get("cart_only"):
                        raise HouseholdError("checkout idempotency_key is bound to a menu-linked review; nothing was submitted. "
                                             "Use a new key for a cart_only review")
                    if request.get("weekly") and not self._review_buys_menu(pending):
                        raise HouseholdError("checkout idempotency_key is bound to a cart_only review; nothing was submitted. "
                                             "Use a new key for a weekly review")
                    prepared = {
                        "confirmation_id": bound_confirmation,
                        "summary": deepcopy(pending["summary"]),
                        "order_change": deepcopy(pending.get("order_change")),
                    }
                else:
                    return self._checkout_reconcile(deadline, bound_confirmation)
            elif (occurrence and pending and pending.get("status") == "awaiting_confirmation"
                    and pending.get("occurrence") and pending["occurrence"] != occurrence):
                raise HouseholdError("checkout review belongs to a different scheduled occurrence")
            elif (pending and pending.get("status") == "awaiting_confirmation" and not expired_awaiting_confirmation(pending, self._now())
                    and (not occurrence or pending.get("occurrence") == occurrence)
                    and (not cart_only or pending.get("cart_only"))
                    and (not request.get("weekly") or self._review_buys_menu(pending))):
                prepared = {
                    "confirmation_id": pending["confirmation_id"],
                    "summary": deepcopy(pending["summary"]),
                    "order_change": deepcopy(pending.get("order_change")),
                }
            else:
                # Preserve the shown intent when renewing an expired review of this purchase.
                prior = pending or {}
                continuing = (prior.get("status") == "awaiting_confirmation"
                              and (not occurrence or prior.get("occurrence") == occurrence))
                inherited_cart = continuing and not request.get("weekly") and prior.get("cart_only")
                inherited_weekly = continuing and not cart_only and prior.get("weekly")
                prepared = self._checkout({"action": "prepare", "occurrence": occurrence,
                                           "weekly": bool(request.get("weekly") or inherited_weekly),
                                           "cart_only": bool(cart_only or inherited_cart)})
            if "summary" not in prepared or "confirmation_id" not in prepared or prepared.get("cart_reconciliation_required") is True:
                return {"confirmed": False, **prepared}
            with self.store.locked() as state:
                existing = self._protected_request(state, "checkout", idempotency_key)
                current_pending = state.get("pending_checkout")
                if existing is None:
                    if not isinstance(current_pending, Mapping) or current_pending.get("confirmation_id") != prepared["confirmation_id"]:
                        raise HouseholdError("checkout state changed before binding its idempotency key")
                    self._guard_retired_menu(state, current_pending)
                    self._bind_protected_request(state, "checkout", idempotency_key, prepared["confirmation_id"])
                elif existing.get("confirmation_id") != prepared["confirmation_id"]:
                    raise HouseholdError("checkout idempotency_key is bound to another attempt")
                if (request.get("weekly") and current_pending and current_pending.get("status") == "awaiting_confirmation"
                        and current_pending.get("confirmation_id") == prepared["confirmation_id"]
                        and self._review_buys_menu(current_pending)):
                    # A retry of this key keeps the same intent even if the weekly gate stops it.
                    current_pending["weekly"] = True
            result = self._checkout_confirm(deadline, prepared["confirmation_id"], request=request)
            if result.get("reprepared") is True:
                if result.get("status") == "needs_input" or result.get("cart_reconciliation_required"):
                    return result
                replacement_id = str(result.get("confirmation_id") or "")
                if not replacement_id:
                    raise HouseholdError("reprepared checkout has no confirmation identity")
                with self.store.locked() as state:
                    existing = self._protected_request(state, "checkout", idempotency_key)
                    if (
                        not isinstance(existing, dict)
                        or existing.get("confirmation_id") != prepared["confirmation_id"]
                    ):
                        raise HouseholdError("checkout idempotency binding changed during reprepare")
                    current_pending = state.get("pending_checkout")
                    if (
                        not isinstance(current_pending, Mapping)
                        or current_pending.get("confirmation_id") != replacement_id
                    ):
                        raise HouseholdError("reprepared checkout state changed")
                    existing["confirmation_id"] = replacement_id
                    existing["rebound_at"] = self._now().isoformat()
                return {
                    **result,
                    "confirmation_id": replacement_id,
                    "authorized_summary": result["summary"],
                    "order_change": result.get("order_change"),
                }
            return {**result, "confirmation_id": prepared["confirmation_id"], "authorized_summary": prepared["summary"], "order_change": prepared.get("order_change")}
        if action == "reconcile":
            return self._checkout_reconcile(
                deadline,
                str(request.get("confirmation_id") or ""),
                explicit_reconcile=True,
                occurrence=request.get("occurrence"),
                vipps_approval_completed=request.get("vipps_approval_completed") is True,
                vipps_request_not_received=request.get("vipps_request_not_received") is True,
                owner_payment_completed=request.get("owner_payment_completed") is True,
                meny_retry_authorized=request.get("meny_retry_authorized") is True,
            )
        if action == "authenticate":
            return self._checkout_authenticate(deadline, str(request.get("confirmation_id") or ""))
        if action == "auto":
            occurrence = str(request.get("occurrence") or "")
            state = self.store.read()
            pending = state.get('pending_checkout')
            if self.confirmation_policy == 'standing' and pending and pending.get('occurrence') == occurrence and pending.get('status') == 'awaiting_confirmation' and pending.get('automatic_checkout'):
                self._require_weekly_scheduler(state, request.get('scheduler'))
                self._pending_scheduler_guard(state, pending)
                result = self._checkout_confirm(deadline, pending['confirmation_id'])
                return {**result, 'completed': result.get('confirmed') is True, 'confirmation_id': result.get('confirmation_id', pending['confirmation_id'])}
            with self.store.locked() as state:
                scheduler_identity = self._require_weekly_scheduler(state, request.get("scheduler"))
                if self._unresolved_scheduled_effects(state):
                    raise HouseholdError("reconcile the original scheduled delivery effect before retry")
                schedule = deepcopy(state["schedule"])
                validate_schedule(schedule, self.provider)
                if not schedule.get("enabled"):
                    raise HouseholdError("scheduled run is off")
                if not schedule.get("auto_checkout") and schedule.get("mode") != "cart_ready":
                    raise HouseholdError("scheduled delivery choice requires cart_ready or auto_checkout mode")
                if scheduler_identity is None and (not isinstance(schedule.get("cron_job_id"), str) or not schedule["cron_job_id"].strip()):
                    raise HouseholdError("auto-checkout is not linked to its configured cron job")
                expected_occurrence = scheduled_occurrence(schedule, self._now())
                if state.get("order_change"):
                    raise HouseholdError("scheduled checkout cannot submit an interactive order change")
                if occurrence != expected_occurrence:
                    raise HouseholdError("scheduled occurrence does not match the currently due local week")
                existing = state["occurrences"].get(occurrence)
                if isinstance(existing, Mapping) and existing.get("status") == "completed":
                    order_id = str(existing.get("order_id") or "")
                    if not order_id:
                        raise HouseholdError("the completed scheduled occurrence has no bound order")
                    recovered = self._read_protected_result(state, existing.get('confirmation_id'), 'checkout') if existing.get('confirmation_id') else None
                    if recovered and recovered.get('order_id') != order_id:
                        raise HouseholdError('completed scheduled occurrence differs from its checkout result')
                    return {
                        'payment': self._payment_evidence(), **(recovered or {}),
                        "completed": True, "confirmed": True, "order_id": order_id,
                        "confirmation_id": existing.get("confirmation_id"),
                        "idempotent": True, "retry_allowed": False,
                    }
                if isinstance(existing, Mapping) and existing.get("status") == "started":
                    try:
                        started_at = datetime.fromisoformat(str(existing.get("at") or ""))
                    except ValueError:
                        started_at = None
                    if started_at is not None and started_at.tzinfo is not None and self._now() < started_at + SCHEDULE_OCCURRENCE_LEASE:
                        raise HouseholdError("this scheduled occurrence is already running")
                self._require_menu_provider(state.get("menu"))
                self._guard_retired_menu(state)
                pending = state.get("pending_checkout")
                # Only an interactive prepare can replace a manual review with an unknown deadline.
                if pending and pending.get("status") == "awaiting_confirmation" and (
                    pending.get("occurrence") or can_discard_expired_review(pending, self._now())
                ):
                    self._abandon_predispatch(state, reason="expired review or scheduled run retried")
                elif pending:
                    raise HouseholdError("finish the pending interactive or dispatched checkout before the scheduled run")
                attempts = int(existing.get("attempts", 0)) + 1 if isinstance(existing, Mapping) else 1
                context = {"occurrence": occurrence, "attempt_id": secrets.token_urlsafe(18),
                           "scheduler": scheduler_identity, "settings_digest": scheduler_settings_digest(schedule)}
                state["occurrences"][occurrence] = {"status": "started", "at": self._now().isoformat(),
                                                    "attempts": attempts, "attempt_id": context["attempt_id"],
                                                    "scheduler_context": deepcopy(context)}
                if schedule.get("auto_checkout") and mp.relative(state.get("menu") or {}):
                    # Leave the manual continuation available without reserving a slot.
                    state["occurrences"][occurrence]["status"] = "cart_ready"
                    return {**self._first_meal_input(state), "mode": "cart_ready", "occurrence": occurrence,
                            "completed": False, "confirmed": False}
            try:
                self._meny_preserve_before_navigation(state, deadline)
                delivery_choice = self._scheduled_delivery_choice(
                    schedule, occurrence=occurrence, deadline=deadline, scheduler_context=context,
                )
                if delivery_choice.get("ready") is not True:
                    with self.store.locked() as state:
                        self._weekly_attempt_status(state, context, "needs_input")
                    return {
                        "completed": False,
                        "confirmed": False,
                        "mode": "cart_ready",
                        **delivery_choice,
                    }
                if not schedule.get("auto_checkout"):
                    if not delivery_matches(
                        schedule["delivery"],
                        delivery_choice.get("selected"),
                        timezone_name=str(schedule["timezone"]),
                    ):
                        with self.store.locked() as state:
                            self._weekly_attempt_status(state, context, "needs_input")
                        return {
                            "completed": False,
                            "confirmed": False,
                            "mode": "cart_ready",
                            "reason": "delivery does not match preference",
                            **delivery_choice,
                        }
                    cart = (
                        self.provider_client.call("get_cart", {}, deadline=deadline)
                        if self.provider == "meny"
                        else self.provider_client.call("get_cart", {}, deadline=deadline)
                    )
                    summary = self._bind_delivery_summary(cart_summary(cart), delivery_choice, provider=self.provider)
                    with self.store.locked() as state:
                        self._guard_scheduled_context(state, context)
                        self._weekly_attempt_status(state, context, "cart_ready")
                    return {
                        "completed": False,
                        "confirmed": False,
                        "mode": "cart_ready",
                        "occurrence": occurrence,
                        "summary": summary,
                        **delivery_choice,
                    }
                prepared = self._checkout_prepare(
                    deadline, occurrence=occurrence, delivery_binding=delivery_choice, automatic_checkout=True, scheduler_context=context,
                )
            except HouseholdError:
                with self.store.locked() as state:
                    self._weekly_attempt_status(state, context, "needs_input")
                raise
            if "summary" not in prepared or "confirmation_id" not in prepared or prepared.get("cart_reconciliation_required") is True:
                with self.store.locked() as state:
                    self._weekly_attempt_status(state, context, "needs_input")
                return {**prepared, "completed": False, "confirmed": False, "mode": "cart_ready"}
            problem = self._scheduled_checkout_problem(prepared["summary"], occurrence)
            if problem is not None:
                with self.store.locked() as state:
                    pending = state.get("pending_checkout")
                    if pending and pending.get("confirmation_id") == prepared["confirmation_id"] and pending.get("status") == "awaiting_confirmation":
                        state["pending_checkout"] = None
                    self._weekly_attempt_status(state, context, "needs_input")
                return {"completed": False, "reason": problem, "summary": prepared["summary"]}
            if self.confirmation_policy == "standing":
                try:
                    result = self._checkout_confirm(deadline, prepared["confirmation_id"])
                except HouseholdError:
                    with self.store.locked() as state:
                        self._weekly_attempt_status(state, context, "needs_input")
                    raise
                with self.store.locked() as state:
                    self._weekly_attempt_status(state, context, "completed" if result.get("confirmed") is True else "needs_input")
                return {**result, "completed": result.get("confirmed") is True, "authorized_summary": prepared["summary"]}
            with self.store.locked() as state:
                self._weekly_attempt_status(state, context, "awaiting_confirmation")
            return {
                "completed": False,
                "confirmed": False,
                "awaiting_confirmation": True,
                "confirmation_id": prepared["confirmation_id"],
                "summary": prepared["summary"],
                "next": "Show this exact guarded scheduled summary and require a fresh explicit user confirmation before checkout confirm.",
            }
        raise HouseholdError("unknown checkout action")

    def _first_meal_input(self, state):
        return {"status": "needs_input", "reason": "first_meal_date_required",
                "menu_start": self._menu_start_context(state, (state.get("delivery_selection") or {}).get("slot") or {}),
                "next": "Reuse the requested first meal date or authorized discretion. Otherwise ask alongside delivery. Prepare with first_meal_date and any returned occurrence. A date alone does not authorize purchase."}

    def _checkout_prepare(
        self,
        deadline: float | None = None,
        *,
        occurrence: str | None = None,
        delivery_binding: Mapping[str, Any] | None = None,
        delivery_reselections: int = 0,
        cart_ready_continuation: bool = False,
        automatic_checkout: bool = False,
        scheduler_context: Mapping[str, Any] | None = None,
        payment_override: Mapping[str, Any] | None = None,
        requested_order_id: str | None = None,
        _switch_confirmation_id: str | None = None,
        renew_confirmation_id: str | None = None,
        identity_review: Mapping[str, Any] | None = None,
        first_meal_date: str | None = None,
        cart_only: bool | None = None,
        weekly: bool = False,
    ) -> dict[str, Any]:
        if identity_review is not None and (
                self.provider not in {"oda", "mathem"} or self.browser is None
                or not isinstance(identity_review, Mapping) or occurrence or automatic_checkout
                or scheduler_context or cart_ready_continuation):
            raise HouseholdError("identity_review requires a manual Oda/Mathem new checkout with its configured browser")
        if payment_override is not None and self.provider != "oda":
            raise HouseholdError("Per-checkout payment selection requires a manual Oda checkout")
        if requested_order_id is not None and self.provider != "oda":
            raise HouseholdError("An explicit checkout order_id requires an active Oda order change")
        if self.provider == "mathem" and self.browser is None:
            if automatic_checkout:
                raise HouseholdError("Mathem supports manual checkout only")
            with self._browser_operation(deadline):
                state = self.store.read()
                if state.get("pending_checkout") or state.get("pending_cancellation") or state.get("order_change"):
                    raise HouseholdError("finish the pending provider operation before manual checkout")
                if cart_only and (occurrence or scheduler_context or cart_ready_continuation):
                    raise HouseholdError("cart_only applies only to an interactive new order of the current cart")
                if cart_only and (problem := self._cart_only_checkout_problem(state)):
                    return problem
                if not cart_only:
                    self._require_menu_provider(state.get("menu"))
                summary = cart_summary(self.provider_client.call("get_cart", {}, deadline=deadline))
                plan = state.get("cart_plan")
                if not cart_only and isinstance(plan, Mapping) and plan.get("provider") == self.provider and plan.get("menu_ref") == self._cart_menu_ref(state.get("menu")):
                    summary["menu_shortfall"] = self._menu_shortfall(plan, summary)
                summary["dietary_assessment"] = self._checkout_dietary(summary, deadline)
                # Manual Mathem has no confirmation journal. Keep one read-only
                # snapshot in memory so a large review can still be paged.
                manual_id = "manual-" + secrets.token_urlsafe(24)
                self._manual_review = {"confirmation_id": manual_id, "dietary_assessment": summary["dietary_assessment"]}
                return {
                    "manual_review_id": manual_id, "provider": "mathem", "currency": "SEK", "confirmed": False,
                    "manual_checkout_required": True,
                    "checkout_url": "https://www.mathem.se/se/cart/",
                    "summary": summary,
                    "occurrence": occurrence,
                    "message": "Review delivery, final total and payment in Mathem and complete the order there.",
                }
        with self.store.locked() as state:
            if identity_review is not None and (
                    state.get("order_change") or (state.get("pending_checkout") or {}).get("occurrence")
                    or (state.get("pending_checkout") or {}).get("automatic_checkout")
                    or (state.get("pending_checkout") or {}).get("scheduler_context")):
                raise HouseholdError("identity_review cannot resolve an addition or scheduled checkout")
            if state.get("pending_cart_change"):
                raise HouseholdError("reconcile_change before checkout")
            if renew_confirmation_id is not None or _switch_confirmation_id is not None:
                # Renewal and payment switching re-prepare the same intent.
                prior = state.get("pending_checkout") or {}
                cart_only = bool(prior.get("cart_only"))
                weekly = bool(prior.get("weekly"))
            if not state.get("order_change") and not cart_only:
                self._require_menu_provider(state.get("menu"))
            if cart_ready_continuation:
                record = state.get("occurrences", {}).get(occurrence)
                if not isinstance(record, Mapping) or record.get("status") != "cart_ready":
                    raise HouseholdError("checkout occurrence is no longer cart_ready")
                if record.get("scheduler_context"):
                    scheduler_context = {**deepcopy(record["scheduler_context"]), "manual": True}
            payment_preference = deepcopy(state["checkout_payment"])
            checkout_payment = deepcopy(payment_preference)
            current_pending = state.get("pending_checkout")
            if renew_confirmation_id is not None and (
                    not isinstance(current_pending, Mapping)
                    or current_pending.get("confirmation_id") != renew_confirmation_id
                    or current_pending.get("status") != "awaiting_confirmation"
                    or current_pending.get("recovery") or current_pending.get("occurrence")
                    or current_pending.get("scheduler_context") or current_pending.get("automatic_checkout")
                    or current_pending.get("order_change") != state.get("order_change")):
                raise HouseholdError("renew only the exact original manual, undispatched checkout review")
            inherited_occurrence = (
                current_pending.get("occurrence")
                if occurrence is None
                and isinstance(current_pending, Mapping)
                and current_pending.get("status") == "awaiting_confirmation"
                else None
            )
            if inherited_occurrence:
                automatic_checkout = current_pending.get("automatic_checkout", True)
                scheduler_context = current_pending.get("scheduler_context")
                self._pending_scheduler_guard(state, current_pending)
                occurrence = inherited_occurrence
                occurrence_record = state.get("occurrences", {}).get(occurrence)
                if isinstance(occurrence_record, dict):
                    occurrence_record["status"] = "started"
                    occurrence_record["at"] = self._now().isoformat()
            if renew_confirmation_id is None and can_discard_expired_review(current_pending, self._now()):
                state["pending_checkout"] = None
            if self._unresolved_scheduled_effects(state):
                raise HouseholdError("reconcile the original scheduled delivery effect before preparing checkout")
            self._guard_scheduled_context(state, scheduler_context)
            baseline = deepcopy(state.get("pending_checkout"))
            if (_switch_confirmation_id is not None
                    and (not baseline or baseline.get("confirmation_id") != _switch_confirmation_id
                         or baseline.get("status") != "awaiting_confirmation" or baseline.get("recovery"))):
                raise HouseholdError("The checkout review changed before switching payment")
            if baseline and baseline.get("status") in UNRESOLVED_CHECKOUT_STATUSES:
                raise HouseholdError("reconcile the pending checkout before preparing another")
            order_change = deepcopy(state.get("order_change"))
            if not order_change and not cart_only:
                self._guard_retired_menu(state)
            if cart_only and (order_change or occurrence or automatic_checkout or scheduler_context or cart_ready_continuation):
                raise HouseholdError("cart_only applies only to an interactive new order of the current cart")
            if cart_only and (problem := self._cart_only_checkout_problem(state)):
                return problem
            if weekly and (problem := self._weekly_checkout_problem(state)):
                return problem
            if requested_order_id is not None and (
                    self.provider != "oda" or not order_change
                    or order_change.get("status") != "editing"
                    or safe_order_id(requested_order_id) != order_change.get("order_id")):
                raise HouseholdError("order_id must match the active Oda order change; begin that exact change first")
            menu_baseline = deepcopy(state.get("menu"))
            menu_ref = None if cart_only else self._cart_menu_ref(menu_baseline)
            if payment_override is not None:
                if (self.provider != "oda"
                        or order_change and order_change.get("status") != "editing"
                        or occurrence or automatic_checkout or scheduler_context or cart_ready_continuation):
                    raise HouseholdError("Per-checkout payment selection requires a manual Oda checkout")
                checkout_payment = checkout_payment_settings(payment_override, self.provider)
            elif (baseline and baseline.get("status") == "awaiting_confirmation"
                    and baseline.get("payment_preference") == payment_preference
                    and baseline.get("order_change") == order_change
                    and baseline.get("occurrence") == occurrence
                    and bool(baseline.get("cart_only")) == bool(cart_only)
                    and baseline.get("menu_ref") == menu_ref):
                checkout_payment = deepcopy(baseline["checkout_payment"])
            current_usage = (
                state.get("recipe_usage", {}).get(menu_baseline.get("menu_id"))
                if isinstance(menu_baseline, Mapping)
                else None
            )
            menu_already_ordered = isinstance(menu_baseline, Mapping) and (
                menu_baseline.get("phase") == "ordered"
                or menu_baseline.get("order_id")
                or (isinstance(current_usage, Mapping) and current_usage.get("status") == "ordered")
            )
            # A completed menu remains available for recipes and its receipt.
            # A separately reviewed manual cart containing only extra goods
            # does not buy that menu again or replace its order snapshot.
            independent_cart_plan = deepcopy(state.get("cart_plan"))
            extras_only = (
                not independent_cart_plan
                or isinstance(independent_cart_plan, Mapping)
                and independent_cart_plan.get("provider") == self.provider
                and independent_cart_plan.get("menu_ref") == self._cart_menu_ref(menu_baseline)
                and not independent_cart_plan.get("required_quantities")
                and not independent_cart_plan.get("menu_required_quantities")
                and not independent_cart_plan.get("recurring_items")
            )
            independent_cart = bool(
                menu_already_ordered and extras_only
                and not order_change and not occurrence and not automatic_checkout
                and not scheduler_context and not cart_ready_continuation
            )
            if not order_change and menu_already_ordered and not independent_cart and not cart_only:
                raise HouseholdError("the current menu already belongs to an order; save or select a new menu before a new checkout")
            self._close_expired_unbound_cancellation(state)
            pending_cancellation = deepcopy(state.get("pending_cancellation"))
        inherited_start = first_meal_date is None
        relative_menu = bool(mp.relative(menu_baseline or {}) and not order_change and not independent_cart and not cart_only)
        if first_meal_date is not None:
            mp.checked_day(first_meal_date)
            if not relative_menu:
                raise HouseholdError("first_meal_date applies only to an unbound relative menu")
        if relative_menu and first_meal_date is None:
            prior_schedule = (baseline or {}).get("summary", {}).get("menu_schedule") or {}
            if prior_schedule and (baseline or {}).get("menu_ref") == mp.menu_ref(menu_baseline):
                first_meal_date = prior_schedule["first_meal_date"]
            else:
                return self._first_meal_input(self.store.read())
        allow_recovery = self.provider == "meny" and not order_change and not pending_cancellation
        if order_change:
            if self.provider == "oda" and checkout_payment["method"] == "vipps" and (order_change.get("requested_delivery") or order_change.get("delivery_only")):
                raise HouseholdError("Oda/Vipps delivery-only changes are not supported; use an existing saved card")
            if order_change.get("provider") != self.provider or order_change.get("status") != "editing":
                raise HouseholdError("the order change is not ready for checkout; abort or recover it first")
            if order_change.get("delivery_only") and not order_change.get("requested_delivery"):
                raise HouseholdError("Select the exact requested window before preparing a delivery-only change")
        self._meny_preserve_before_navigation(state, deadline)
        if order_change and (self.provider in {"oda", "mathem"} or order_change.get("requested_delivery")):
            fresh_target = self._orders({"action": "get", "order_id": order_change["order_id"], "_deadline": deadline})
            if canonical(fresh_target) != canonical(order_change["before"]):
                raise HouseholdError("the target order changed; begin the order change again")
        cart = self.provider_client.call("get_cart", {}, deadline=deadline, allow_recovery=allow_recovery) if self.provider == "meny" else self.provider_client.call("get_cart", {}, deadline=deadline)
        summary = cart_summary(cart)
        if order_change and self.provider in {"oda", "mathem"} and self._cart_lines(summary)[0] != order_change.get("expected_cart_quantities", {}):
            raise HouseholdError(f"{self.provider.title()} addition cart changed outside this edit; abort with retain_cart=true and review the goods before checkout")
        if (payment_override is None and checkout_payment != payment_preference
                and not order_change and renew_confirmation_id is None
                and canonical(summary) != canonical(cart_summary(baseline["cart"]))):
            # A fresh manual prepare for a different basket starts a new purchase.
            checkout_payment = deepcopy(payment_preference)
        cart_plan_baseline = independent_cart_plan if independent_cart else None
        if not order_change and isinstance(menu_baseline, Mapping) and not independent_cart and not cart_only:
            cart_gate = self._cart_checkout_gate(summary, menu_baseline)
            if cart_gate is not None:
                if (cart_ready_continuation and baseline and baseline.get("status") == "awaiting_confirmation"
                        and not baseline.get("occurrence") and not baseline.get("recovery") and not baseline.get("order_change")):
                    # The occurrence replaces this unsubmitted interactive review. Retire its
                    # exact token so the owner can resolve the cart question we are returning.
                    self._checkout_operation({"action": "discard_review", "confirmation_id": baseline["confirmation_id"]})
                    cart_gate["discarded_confirmation_id"] = baseline["confirmation_id"]
                return cart_gate
            cart_plan_baseline = deepcopy(self.store.read().get("cart_plan"))
        delivery_change = bool(order_change and order_change.get("requested_delivery"))
        checkout_retirement.guard_unattributed_basket(
            state, summary, cart_plan_baseline or state.get("cart_plan"), order_change=order_change)
        if delivery_change and self.provider == "meny" and self._cart_lines(summary)[0] != order_change.get("starting_cart_quantities"):
            raise HouseholdError("A delivery-only change must preserve the original MENY cart products and quantities")
        retail_addition = self.provider in {"oda", "mathem"} and bool(order_change) and not delivery_change
        if retail_addition and checkout_payment["method"] == "vipps" and (money_cents(summary.get("total")) or 0) <= 0:
            raise HouseholdError("Oda/Vipps additions require a positive reviewed amount")
        if retail_addition:
            summary["delivery"] = {
                "display": order_change["before"]["order"]["deliverySlotDisplay"],
                "address": require_order_binding(order_change.get("binding"))["receipt_address"],
                "order_id": order_change["order_id"], "selection_origin": "existing_order",
            }
        if self.provider in {"oda", "mathem"} and not delivery_change and not retail_addition:
            delivery = summary.get("delivery")
            if not isinstance(delivery, Mapping) or not delivery.get("display"):
                raise HouseholdError("select a delivery slot before checkout")
            address = delivery.get("address")
            if not isinstance(address, str) or not address.strip():
                raise HouseholdError("select a delivery address before checkout")
            summary["delivery"]["address"] = unicodedata.normalize("NFC", " ".join(address.split()))
        before = self.provider_client.call("get_orders", {"page": 1, "size": 20}, deadline=deadline, allow_recovery=allow_recovery) if self.provider == "meny" else self.provider_client.call("get_orders", {"page": 1, "size": 20}, deadline=deadline)
        if (self.managed_recovery and self.provider in {"oda", "mathem"} and not order_change
                and not getattr(self.browser, "native_receipt_reconciliation", False)):
            cart_contents(cart, require_quantities=True)
            before = complete_history(self.provider_client, before, deadline, baseline=True)
        if self.browser is None:
            provider_label = self.provider.title()
            raise HouseholdError(f"{provider_label} checkout browser is not configured; configure the dedicated browser and sign into the same intended {provider_label} account as OAuth before requesting checkout again")
        with self._browser_operation(deadline):
            state = self.store.read()
            if (state.get("pending_cancellation") or {}).get("status") in {"clicking", "uncertain"}:
                raise HouseholdError("reconcile the pending cancellation before checkout")
            if delivery_change and self.provider in {"oda", "mathem"}:
                review = self.browser.review_delivery_change(
                    order_change["order_id"],
                    order_change["before"]["order"],
                    order_change["requested_delivery"],
                    deadline=deadline,
                    **({"expected_binding": require_order_binding(order_change.get("binding"))} if self.provider in {"oda", "mathem"} else {}),
                )
                reviewed_summary = review.get("summary")
                if not isinstance(reviewed_summary, Mapping):
                    raise HouseholdError(f"{self.provider.title()} delivery change returned no verified summary")
                summary = deepcopy(dict(reviewed_summary))
            elif order_change and self.provider in {"oda", "mathem"}:
                review = self.browser.review_order_change(
                    cart,
                    order_change["order_id"],
                    order_change["before"]["order"],
                    deadline=deadline,
                    **({"expected_binding": require_order_binding(order_change.get("binding"))} if self.provider in {"oda", "mathem"} else {}),
                    **({"payment": checkout_payment, "select_payment": True} if self.provider == "oda" else {}),
                )
            else:
                if self.provider == "meny":
                    review = self.browser.review_checkout(
                        cart,
                        order_change=order_change,
                        deadline=deadline,
                        allow_recovery=allow_recovery,
                    )
                else:
                    # Oda can retain an old Delsum while prices/packaging update.
                    # Only preparation may rebuild a quote, always rechecking the
                    # complete browser surface and preserving the original basket.
                    def quote_contents(value):
                        return canonical({
                            "items": [{key: item[key] for key in ("product_id", "name", "quantity")}
                                      for item in value["items"]],
                            "count": value.get("count"), "delivery": value.get("delivery"),
                        })
                    original_contents = quote_contents(summary)
                    for quote_attempt in range(3):
                        try:
                            review = self.browser.review_checkout(cart, deadline=deadline,
                                **({"payment": checkout_payment} if self.provider == "oda" else {}),
                                **({"identity_review": deepcopy(identity_review)} if identity_review is not None else {}))
                            break
                        except OdaCheckoutQuoteMismatchError:
                            if self.provider != "oda" or quote_attempt == 2:
                                raise
                            refreshed_cart = self.provider_client.call("get_cart", {}, deadline=deadline)
                            refreshed_summary = cart_summary(refreshed_cart)
                            if quote_contents(refreshed_summary) != original_contents:
                                raise HouseholdError("Oda cart or delivery changed while refreshing checkout; prepare a new summary")
                            if isinstance(menu_baseline, Mapping) and not independent_cart and not cart_only:
                                if canonical(self.store.read().get("cart_plan")) != canonical(cart_plan_baseline):
                                    raise HouseholdError("cart plan changed while preparing checkout; prepare a new summary")
                                cart_gate = self._cart_checkout_gate(refreshed_summary, menu_baseline)
                                if cart_gate is not None:
                                    return cart_gate
                                cart_plan_baseline = deepcopy(self.store.read().get("cart_plan"))
                            cart, summary = refreshed_cart, refreshed_summary
                        except OdaCheckoutMismatchError:
                            refreshed_cart = self.provider_client.call("get_cart", {}, deadline=deadline)
                            refreshed_summary = cart_summary(refreshed_cart)
                            if canonical(refreshed_summary) == canonical(summary):
                                raise
                            if isinstance(menu_baseline, Mapping) and not independent_cart and not cart_only:
                                cart_gate = self._cart_checkout_gate(refreshed_summary, menu_baseline)
                                if cart_gate is not None:
                                    return cart_gate
                            raise HouseholdError(f"{self.provider.title()} cart or delivery changed while preparing checkout; prepare a new summary")
            if self.provider == "meny":
                reviewed_summary = review.get("summary")
                if not isinstance(reviewed_summary, Mapping):
                    raise HouseholdError("MENY checkout returned no verified summary")
                summary = deepcopy(dict(reviewed_summary))
                refreshed_cart = self.provider_client.call(
                    "get_cart",
                    {},
                    deadline=deadline,
                    allow_recovery=allow_recovery,
                )
                refreshed_summary = cart_summary(refreshed_cart)
                reviewed_lines = sorted(
                    (str(item["product_id"]), int(item["quantity"]))
                    for item in summary["items"]
                )
                refreshed_lines = sorted(
                    (str(item["product_id"]), int(item["quantity"]))
                    for item in refreshed_summary["items"]
                )
                if refreshed_summary["count"] != summary["count"] or refreshed_lines != reviewed_lines:
                    raise HouseholdError("MENY cart items changed after the delivery reservation")
                cart = refreshed_cart
                reviewed_delivery = summary.get("delivery")
                if not isinstance(reviewed_delivery, Mapping):
                    raise HouseholdError("MENY checkout returned no verified delivery")
                review_cart = dict(cart)
                review_cart["delivery"] = deepcopy(dict(reviewed_delivery))
                for _ in range(3):
                    stable_review = self.browser.review_checkout(
                        review_cart,
                        order_change=order_change,
                        deadline=deadline,
                        allow_recovery=allow_recovery,
                    )
                    stable_summary = stable_review.get("summary")
                    if not isinstance(stable_summary, Mapping):
                        raise HouseholdError("MENY checkout returned no verified summary")
                    if meny_checkout_reviews_match(review, stable_review):
                        review = stable_review
                        summary = deepcopy(dict(stable_summary))
                        break
                    review = stable_review
                    summary = deepcopy(dict(stable_summary))
                else:
                    raise HouseholdError("MENY checkout summary did not settle")
                if not order_change:
                    # Keep the cart comparison separate from verified checkout rows.
                    cart_total_ore = money_cents(refreshed_summary["total"])
                    checkout_total_ore = money_cents(summary["total"])
                    summary["price_breakdown"] = {
                        **summary.get("price_breakdown", {"status": "unitemized"}),
                        "cart_total_ore": cart_total_ore,
                        "cart_to_checkout_difference_ore": (
                            checkout_total_ore - cart_total_ore
                            if checkout_total_ore is not None and cart_total_ore is not None else None
                        ),
                    }
            elif retail_addition:
                # Native checkout can populate the original order's delivery
                # in a previously slotless addition cart. Freeze that result,
                # while keeping the reviewed goods and inherited delivery fixed.
                refreshed_cart = self.provider_client.call("get_cart", {}, deadline=deadline)
                original_cart_summary = cart_summary(cart)
                refreshed_summary = cart_summary(refreshed_cart)
                before_delivery = original_cart_summary.pop("delivery")
                after_delivery = refreshed_summary.pop("delivery")
                if canonical(original_cart_summary) != canonical(refreshed_summary):
                    raise HouseholdError("Addition cart changed while preparing checkout; prepare a new summary")
                binding = require_order_binding(order_change.get("binding"))
                normalize_address = lambda value: unicodedata.normalize("NFC", " ".join(value.split())) if isinstance(value, str) else None
                expected_address = normalize_address(binding["receipt_address"])
                for source in (cart, refreshed_cart):
                    address = source.get("deliveryAddress")
                    if address is not None and normalize_address(address) != expected_address:
                        raise HouseholdError("Addition cart address differs from the original order")
                if before_delivery is not None and canonical(before_delivery) != canonical(after_delivery):
                    raise HouseholdError("Addition delivery changed while preparing checkout")
                if after_delivery is not None:
                    expected_window = oda_delivery_signature(order_change["before"]["order"]["deliverySlotDisplay"], provider=self.provider)
                    observed_window = oda_delivery_signature(after_delivery.get("display"), provider=self.provider)
                    if self.provider == "oda" and observed_window is None:
                        # Oda's cart uses "Hjemlevering mellom kl 13 og 18, i morgen".
                        # Its existing exact parser binds relative labels to Oslo's date.
                        window = self._cart_delivery_window(after_delivery, today=self._now().astimezone(ZoneInfo("Europe/Oslo")).date())
                        if window["date"] == order_change["before"]["order"].get("deliveryDate"):
                            observed_date = date.fromisoformat(window["date"])
                            months = ("jan", "feb", "mar", "apr", "mai", "jun", "jul", "aug", "sep", "okt", "nov", "des")
                            observed_window = (*map(int, window["start"].split(":")), *map(int, window["end"].split(":")), observed_date.day, months[observed_date.month - 1])
                    if (expected_window is None
                            or observed_window != expected_window
                            or normalize_address(after_delivery.get("address")) != expected_address):
                        raise HouseholdError("Addition delivery differs from the original order")
                cart = refreshed_cart
            elif not order_change:
                refreshed_cart = self.provider_client.call("get_cart", {}, deadline=deadline)
                refreshed_summary = cart_summary(refreshed_cart)
                if canonical(refreshed_summary) != canonical(summary):
                    if isinstance(menu_baseline, Mapping) and not independent_cart and not cart_only:
                        cart_gate = self._cart_checkout_gate(refreshed_summary, menu_baseline)
                        if cart_gate is not None:
                            return cart_gate
                    raise HouseholdError(f"{self.provider.title()} cart or delivery changed while preparing checkout; prepare a new summary")
                cart = refreshed_cart
                summary = refreshed_summary
            if self.provider in {"oda", "mathem"} and isinstance(review.get("amounts"), Mapping):
                if delivery_change:
                    summary["amounts"] = deepcopy(dict(review["amounts"]))
                else:
                    amount_cart = dict(cart)
                    amount_cart["amounts"] = deepcopy(dict(review["amounts"]))
                    reviewed_amounts = cart_summary(amount_cart).get("amounts")
                    if not isinstance(reviewed_amounts, Mapping):
                        raise HouseholdError(f"{self.provider.title()} checkout returned no verified amounts")
                    summary["amounts"] = deepcopy(dict(reviewed_amounts))
            payment_display = None
            if self.provider in {"oda", "mathem"}:
                payment_display = str((review.get("summary") or {}).get("payment") or review.get("payment_display") or "")
                vipps = self.provider == "oda" and not delivery_change and checkout_payment["method"] == "vipps"
                if (vipps and payment_display != "Vipps") or (not vipps and re.fullmatch(r"•••• \d{4}", payment_display) is None):
                    raise HouseholdError("checkout returned no verified configured payment identity")
                if (self.provider == "oda" and delivery_change and checkout_payment.get("card_last4")
                        and payment_display != f"•••• {checkout_payment['card_last4']}"):
                    raise HouseholdError("Oda delivery change displayed a different saved card")
                summary["payment"] = payment_display
                if self.provider == "oda":
                    summary["payment_method"] = checkout_payment["method"]
            if retail_addition:
                if self.provider == "mathem" or isinstance(review.get("order_amounts"), Mapping):
                    summary["order_amounts"] = deepcopy(review["order_amounts"])
            elif delivery_binding is None:
                delivery_binding = self._current_delivery_choice(
                    occurrence=occurrence, deadline=deadline, allow_recovery=allow_recovery,
                    scope_cart=cart,
                )
            else:
                delivery_binding = self._unchanged_delivery_binding(
                    delivery_binding,
                    occurrence=occurrence,
                    deadline=deadline,
                    allow_recovery=allow_recovery,
                    scope_cart=cart,
                )
            price_review = self._delivery_price_review(summary, order_change)
            if price_review is not None:
                summary["delivery_change"] = price_review
            if not retail_addition:
                summary = self._bind_delivery_summary(summary, delivery_binding, provider=self.provider,
                                                      discount_breakdown=review.get("discount_breakdown"))
            summary["menu_shortfall"] = self._menu_shortfall(cart_plan_baseline, summary)
            if not order_change:
                summary["menu_attribution"] = (
                    "cart_only" if cart_only else self._checkout_menu_attribution(menu_baseline, cart_plan_baseline))
                if menu_baseline and summary["menu_attribution"] == "cart_only":
                    summary["menu_coverage"] = "not_assessed"
                elif summary["menu_attribution"] == "menu_bound":
                    product_summary = cart_plan_baseline.get("product_plan_summary", {})
                    if product_summary.get("coverage_status") == "practical_estimate":
                        summary["menu_coverage"] = "practical_estimate"
                        summary["quantity_estimates"] = deepcopy(product_summary.get("quantity_estimates", []))
            if relative_menu and summary.get("menu_attribution") == "menu_bound":
                context = self._menu_start_context(self.store.read(), summary.get("delivery") or {})
                if not context or not context.get("delivery_end"):
                    return {"status": "needs_input", "reason": "menu_delivery_date_unknown",
                        "next": "Read and verify the selected delivery window before dating this relative menu."}
                if first_meal_date < datetime.fromisoformat(context["delivery_end"]).date().isoformat():
                    raise HouseholdError("first meal cannot precede the selected delivery window's end date")
                prior_schedule = (baseline or {}).get("summary", {}).get("menu_schedule") or {}
                if inherited_start and prior_schedule and canonical(prior_schedule.get("delivery")) != canonical(summary["delivery"]):
                    return {"status": "needs_input", "reason": "menu_delivery_changed",
                        "menu_start": context, "next": "The delivery changed. Review the first-meal date again and prepare a fresh checkout."}
                mp.require_calendar_eligible(self.store.read(), menu_baseline)
                bound = mp.bind_calendar(menu_baseline, first_meal_date, summary["delivery"], timezone_name=context["timezone"])
                summary["menu_schedule"] = {"first_meal_date": first_meal_date,
                    "last_meal_date": max(s["date"] for s in bound["slots"]), "timezone": context["timezone"],
                    "source_menu_ref": mp.menu_ref(menu_baseline), "delivery": deepcopy(summary["delivery"]),
                    "bound_menu_ref": mp.menu_ref(bound), "schedule": deepcopy(bound["schedule"])}
            if self.provider == "meny":
                review = deepcopy(dict(review))
                review["delivery_guard"] = deepcopy(dict(delivery_binding))
            dietary_assessment = self._checkout_dietary(summary, deadline)
            summary["dietary_assessment"] = dietary_assessment
            confirmation_id = secrets.token_urlsafe(18)
            with self.store.locked() as state:
                if cart_only and (problem := self._cart_only_checkout_problem(state)):
                    return problem
                if canonical(state.get("pending_checkout")) != canonical(baseline):
                    raise HouseholdError("checkout state changed while preparing the summary")
                if canonical(state.get("order_change")) != canonical(order_change):
                    raise HouseholdError("order change state changed while preparing the summary")
                if canonical(state.get("menu")) != canonical(menu_baseline):
                    raise HouseholdError("menu changed while preparing checkout; prepare a new summary")
                if (cart_plan_baseline is not None or independent_cart) and canonical(state.get("cart_plan")) != canonical(cart_plan_baseline):
                    raise HouseholdError("cart plan changed while preparing checkout; prepare a new summary")
                self._guard_scheduled_context(state, scheduler_context)
                if state["checkout_payment"] != payment_preference:
                    raise HouseholdError("payment preference changed while preparing checkout; prepare a new summary")
                checkout_retirement.guard_unattributed_basket(
                    state, summary, cart_plan_baseline or state.get("cart_plan"), order_change=order_change)
                repeats = (checkout_retirement.matching_retired_orders(state, summary, cart_plan_baseline)
                           if not order_change else [])
                if repeats:
                    summary["retired_order_ids"] = repeats
                state["pending_checkout"] = {
                    **({"renewed_from": renew_confirmation_id} if renew_confirmation_id else {}),
                    **({"independent_cart": True} if independent_cart else {}),
                    # An explicit cart-only order never binds the saved menu or
                    # reconciles its plan; only an already-ordered menu's
                    # extras-only plan is consumed, as without the flag.
                    **({"cart_only": True} if cart_only else {}),
                    **({"weekly": True} if weekly else {}),
                    "checkout_payment": checkout_payment,
                    **({"payment_preference": payment_preference} if checkout_payment != payment_preference else {}),
                    "scheduler_context": deepcopy(scheduler_context),
                    "status": "awaiting_confirmation",
                    "confirmation_id": confirmation_id,
                    "cart": cart,
                    "summary": summary,
                    "orders_before": before,
                    "browser_review": review,
                    "expires_at": (self._now() + CHECKOUT_REVIEW_TTL).isoformat(),
                    "menu": None if cart_only else menu_baseline,
                    "cart_plan": cart_plan_baseline,
                    "menu_ref": menu_ref,
                    "occurrence": occurrence,
                    "automatic_checkout": automatic_checkout,
                    "dietary_assessment": dietary_assessment,
                    "order_change": order_change,
                    "delivery_reselections": delivery_reselections,
                }
                if occurrence:
                    occurrence_record = state.get("occurrences", {}).get(occurrence)
                    if isinstance(occurrence_record, dict):
                        occurrence_record["status"] = "awaiting_confirmation"
        return {
            "confirmation_id": confirmation_id,
            "confirmation_policy": self.confirmation_policy,
            "confirmation_required": (price_review["confirmation_required"] if price_review else
                                      bool(repeats) or self.confirmation_policy == "fresh"),
            "summary": {
                **deepcopy(summary),
                **({"payment": payment_display} if self.provider in {"oda", "mathem"} else {}),
            },
            "order_change": {"order_id": order_change["order_id"], "kind": order_change.get("kind")} if order_change else None,
            "next": (
                checkout_retirement.REPEAT_REVIEW if repeats else
                "Show the exact window, original/new full totals, difference and payable amount. Ask once to approve this higher total, then confirm this exact confirmation_id with delivery_price_approved=true."
                if price_review and price_review["confirmation_required"] else
                "The requested window and applicable price limit authorize this unchanged-goods delivery change. Show the fresh original/new totals and payable amount, then confirm this confirmation_id without another price question. Provider/device approval still applies."
                if price_review else
                "Ask once for an explicit final confirmation of this unchanged cart, total, delivery and target order, then pass this confirmation_id unchanged."
                if self.confirmation_policy == "fresh"
                else "Standing authorization is configured. If the current request explicitly asks to order, pay or check out, call checkout confirm now with this confirmation_id; do not ask again."
            ),
        }

    def _checkout_retire_attempt(self, deadline, request):
        """Inspect a delivered receipt or archive an explicit, revalidated local disposition."""
        checkout_retirement.validate_request(request)
        reviewing = request["action"] == "review_retirement"
        confirmation_id = request["confirmation_id"]
        order_id = None if reviewing and "order_id" not in request else safe_order_id(request.get("order_id"))
        authorization = request.get("owner_authorization")
        reviewed = request.get("retirement_review_digest")
        with self._browser_operation(deadline):
            state = self.store.read()
            recovered = self._read_protected_result(state, confirmation_id, "checkout")
            if recovered and recovered.get("retired_locally") is True:
                if (not reviewing
                        and recovered.get("order_id") == order_id
                        and recovered.get("retired_checkout_digest") == request["expected_checkout_digest"]
                        and recovered.get("retirement_review_digest") == reviewed
                        and recovered.get("owner_authorization") == authorization):
                    return recovered
                raise HouseholdError("The confirmation belongs to another checkout disposition")
            if not reviewing and not reviewed:
                raise HouseholdError("Use review_retirement and include its retirement_review_digest")
            pending = state.get("pending_checkout")
            if (self.provider != "oda" or not self.managed_recovery or self.browser is None
                    or not isinstance(pending, Mapping)
                    or pending.get("status") not in {"clicking", "uncertain", "awaiting_user_payment"}
                    or any(pending.get(key) for key in ("order_change", "occurrence", "automatic_checkout", "scheduler_context"))
                    or (pending.get("recovery") or pending).get("confirmation_id") != confirmation_id):
                raise HouseholdError("Local retirement requires the unchanged current interactive Oda new-order attempt")
            digest = self._checkout_cancellation_digest(pending)
            if not reviewing and request["expected_checkout_digest"] != digest:
                raise HouseholdError("The checkout changed since retirement review")
            attempts = [pending] + ([pending["recovery"]] if pending.get("recovery") else [])
            receipts = checkout_retirement.prior_receipts(state, pending)
            if recovered and not checkout_retirement.restored_dispatch(pending, confirmation_id, receipts):
                raise HouseholdError("The confirmation belongs to another checkout disposition")

            def check_current(snapshot):
                if (canonical(snapshot.get("pending_checkout")) != canonical(pending)
                        or checkout_retirement.prior_receipts(snapshot, pending) != receipts
                        or any(snapshot.get(key) for key in (
                            "order_change", "pending_cancellation", "pending_cart_change", "pending_delivery_selection"))
                        or any(self._read_protected_result(snapshot, item["confirmation_id"], "checkout")
                               for item in attempts if item is pending or not recovered)):
                    raise HouseholdError("The checkout changed during local retirement inspection")

            check_current(state)
            order_id = checkout_retirement.retained_order(pending, order_id, receipts)
            review = {
                "confirmed": False, "retry_allowed": False, "retirement_available": False,
                "confirmation_id": confirmation_id, "original_confirmation_id": pending["confirmation_id"],
                "checkout_status": pending["status"], "expected_checkout_digest": digest,
            }

            def blocked(reason, message):
                if not reviewing:
                    raise HouseholdError(message)
                return {**review, "reason": reason, "next": message + ". Preserve this checkout and reconcile it without submitting again."}

            if pending.get("candidate_binding_ambiguous"):
                return blocked("ambiguous_history", "An earlier observation found several possible orders")
            captured = retail_evidence.pay_order_id(pending)
            if retail_evidence.incomplete_baseline(pending, self.provider):
                return blocked("incomplete_baseline", "The original order list cannot distinguish an older receipt")
            before = retail_evidence.listed_ids(pending.get("orders_before"), require_complete=not captured)
            observed_orders = self.provider_client.call("get_orders", {"page": 1, "size": 20}, deadline=deadline)
            if pending.get("closure_history") and not captured and not pending.get("unpaid_order_id"):
                excluded = before | retail_evidence.prior_ids(state, pending) | set(pending["closure_history"]["seen"])
                observed_orders = self._checkout_candidate_history(pending, observed_orders, excluded, deadline)
                digest = self._checkout_cancellation_digest(pending)
                if not reviewing and request["expected_checkout_digest"] != digest:
                    raise HouseholdError("The checkout changed since retirement review")
                review["expected_checkout_digest"] = digest
            else:
                observed_orders = complete_history(self.provider_client, observed_orders, deadline)
            candidates = retail_evidence.listed_ids(observed_orders) - before
            if captured:
                candidates &= {captured}
            if not candidates:
                return blocked("order_missing", "No new order is visible in the latest merchant order list")
            if len(candidates) != 1 or order_id is not None and order_id not in candidates:
                return blocked("order_mismatch", "Retirement requires one new merchant order matching the exact requested identity")
            order_id = candidates.pop()
            if retail_evidence.conflicts(pending, order_id):
                return blocked("ambiguous_history", "Another possible order remains unresolved")
            if order_id in retail_evidence.prior_ids(state, pending) or checkout_retirement.disposed(state, order_id):
                return blocked("already_closed", "The order already has a local disposition")
            order, tracking = self._read_checkout_pair(pending, order_id, deadline)
            retail_evidence.verify_pair(order, tracking, order_id, pending,
                                        retail_evidence.listed_order(observed_orders, order_id))
            if str(tracking.get("status") or "").casefold() != "delivered":
                return blocked("delivery_unverified", "Local retirement requires the bound merchant order to be delivered")
            summary = pending["summary"]
            binding = require_order_binding({
                "account_reference_digest": pending["browser_review"].get("account_reference_digest"),
                "receipt_address": summary["delivery"].get("address"),
            })
            comparison = checkout_retirement.compare(summary, order, binding)
            bound = (retail_evidence.pay_order_id(pending) == order_id
                     or pending.get("unpaid_order_id") == order_id
                     and pending.get("unpaid_order_binding_source") in {"oda_checkout_pay_response", "oda_reconciled_exact_order"})
            if comparison["goods_changes"] and not bound:
                return blocked("changed_goods_unbound", "Changed goods require a previously verified merchant order identity")
            observed_binding = self.browser.read_order_binding(
                order_id, order, deadline=deadline, expected_binding=binding)
            if canonical(require_order_binding(observed_binding)) != canonical(binding):
                raise HouseholdError("The retirement order account differs from the checkout")
            fingerprint = checkout_retirement.review_digest(digest, order, binding, comparison, receipts)
            if reviewing:
                check_current(self.store.read())
                return {**review, **comparison, "order_id": order_id, "tracking_status": "delivered",
                        "identity_evidence": "previously_bound" if bound else "unique_matching_candidate",
                        "retirement_available": True, "retirement_review_digest": fingerprint,
                        "next": "Show the owner the identity evidence and all differences. A unique matching candidate alone cannot prove which attempt paid. Only an explicit instruction to retire this attempt permits retire_attempt with both digests. Payment settlement remains unknown."}
            if reviewed != fingerprint:
                raise HouseholdError("Review the current delivered goods and total before retiring this checkout")
            evidence = {
                "orders": deepcopy(observed_orders), "order": deepcopy(order), "tracking": deepcopy(tracking),
                "binding": deepcopy(observed_binding), "observed_at": self._now().isoformat(), **comparison,
            }
            terminal = {
                "confirmed": False, "retired_locally": True, "order_id": order_id,
                "confirmation_id": confirmation_id, "original_confirmation_id": pending["confirmation_id"],
                "retired_checkout_digest": digest, "owner_authorization": deepcopy(dict(authorization)),
                "tracking_status": "delivered", "retry_allowed": False, "recovery_preparation_available": False,
                **comparison, "retirement_review_digest": reviewed,
                "payment": self._payment_evidence("delivered"),
                "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"},
                "next": "The owner retired this local checkout attempt. The merchant reports delivery. Payment settlement remains unknown. Do not confirm, retry or recover this attempt or order.",
            }
            with self.store.locked() as state:
                check_current(state)
                if self._order_was_abandoned(state, order_id) or checkout_retirement.disposed(state, order_id):
                    raise HouseholdError("The order was closed during local retirement inspection")
                require_managed_recovery_reader(state)
                for attempt in attempts:
                    self._store_protected_result(state, attempt["confirmation_id"], "checkout", terminal,
                                                 target_id=order_id, intent_signature=checkout_intent_signature(summary))
                    record = state["protected_results"][attempt["confirmation_id"]]
                    if attempt["confirmation_id"] in receipts:
                        record["superseded_receipt"] = receipts[attempt["confirmation_id"]]
                    record["retired_attempt"] = deepcopy(attempt)
                    record["retirement_evidence"] = deepcopy(evidence)
                self._release_detached_checkout_usage(state, pending)
                state["pending_checkout"] = None
            return terminal

    def _checkout_abandon_unpaid(self, deadline, confirmation_id, requested_order_id):
        """Release one exact Oda/Vipps journal only after proven non-dispatch."""

        order_id = safe_order_id(requested_order_id)
        with self._browser_operation(deadline):
            with self.store.locked() as state:
                pending = deepcopy(state.get("pending_checkout"))
                recovered = self._read_protected_result(
                    state, confirmation_id, "checkout"
                )
            if recovered:
                if (recovered.get("abandoned_unpaid") is True
                        and recovered.get("order_id") == order_id):
                    return recovered
                raise HouseholdError("The confirmation belongs to another checkout result")
            if (
                self.provider != "oda"
                or self.browser is None
                or not isinstance(pending, Mapping)
                or pending.get("order_change")
                or pending.get("occurrence")
                or pending.get("automatic_checkout")
                or (pending.get("checkout_payment") or {}).get("method") != "vipps"
                or pending.get("unpaid_order_binding_source") != "oda_retry_available_page"
            ):
                raise HouseholdError(
                    "Only an interactive exact Oda/Vipps unpaid order can be abandoned"
                )
            if payment_approval_recorded(pending):
                raise HouseholdError("Payment approval recorded. Reconcile this order before abandonment.")
            child = pending.get("recovery")
            original_request_status = pending.get("vipps_request_status")
            original_request_context = pending.get("vipps_request_context")
            original_not_dispatched = (
                original_request_status in {None, "expired", "verifying", "not_sent"}
                and pending.get("vipps_request_attempted_at") is None
                and pending.get("payment_requested_at") is None
                and pending.get("owner_vipps_approval_completed_at") is None
                and (
                    original_request_context is None
                    or (
                        original_request_status == "verifying"
                        and isinstance(original_request_context, Mapping)
                        and original_request_context.get("order_id") == order_id
                    )
                )
            )
            exact_not_sent = (
                isinstance(child, Mapping)
                and confirmation_id == child.get("confirmation_id")
                and child.get("order_id") == pending.get("unpaid_order_id") == order_id
                and child.get("status") in {"clicking", "uncertain", "awaiting_user_payment"}
                and (child.get("browser_review") or {}).get("payment_choice", {}).get("method") == "vipps"
                and child.get("vipps_request_status") == "not_sent"
                and child.get("vipps_request_context") is None
                and child.get("vipps_request_attempted_at") is None
                and child.get("payment_requested_at") is None
                and child.get("owner_vipps_approval_completed_at") is None
                and isinstance(child.get("owner_reported_no_vipps_request_after_attempt_at"), str)
                and bool(child["owner_reported_no_vipps_request_after_attempt_at"])
                and child.get("payment_failure") == {
                    "payment_failed": True,
                    "order_id": order_id,
                    "reason": "owner_reported_no_vipps_request_before_dispatch_fence",
                }
                and original_not_dispatched
            )
            if not exact_not_sent:
                raise HouseholdError(
                    "The current Oda/Vipps recovery is not positively proven unsent"
                )
            self._checkout_recovery_target(pending, deadline, order_id)
            tracking = self.provider_client.call(
                "order_tracking", {"order_number": order_id}, deadline=deadline
            )
            tracking_id = str(
                tracking.get("orderNumber") or tracking.get("order_number")
                or tracking.get("order_id") or tracking.get("id") or ""
            )
            tracking_status = str(tracking.get("status") or "").casefold()
            if tracking_id != order_id or tracking_status not in {
                    "unpaid_order", "paid_and_modifiable", "paid_and_not_modifiable"}:
                raise HouseholdError(
                    "The exact merchant order is no longer payment-started"
                )
            page = self.browser.order_payment_state(order_id, deadline=deadline)
            page_state = str(page.get("status") or "unknown")
            if page_state != "payment_started" or page.get("payment_started_page") is not True:
                raise HouseholdError(
                    "The exact unpaid order does not show the non-actionable payment-started page"
                )
            terminal = {
                "confirmed": False,
                "abandoned_unpaid": True,
                "order_id": order_id,
                "tracking_status": tracking_status,
                "order_page_status": "payment_started",
                **({"tracking_conflict": {
                    "provider_tracking_status": tracking_status,
                    "order_page_status": "payment_started",
                }} if tracking_status != "unpaid_order" else {}),
                "payment_request_state": "not_sent",
                "payment_dispatched": False,
                "retry_allowed": False,
                "new_checkout_allowed": True,
                "confirmation_id": confirmation_id,
                "original_confirmation_id": pending["confirmation_id"],
                "next": (
                    "This exact merchant entry remains payment-started and must not be retried. "
                    "Review the current cart, then prepare one fresh checkout if the owner still wants a new order."
                ),
            }
            with self.store.locked() as state:
                if canonical(state.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError(
                        "The pending checkout changed while abandoning the unpaid order"
                    )
                self._release_detached_checkout_usage(state, pending)
                state["pending_checkout"] = None
                intent_signature = checkout_intent_signature(pending["summary"])
                self._store_protected_result(
                    state, pending["confirmation_id"], "checkout", terminal,
                    target_id=order_id, intent_signature=intent_signature,
                )
                self._store_protected_result(
                    state, confirmation_id, "checkout", terminal,
                    target_id=order_id, intent_signature=intent_signature,
                )
            return terminal

    @staticmethod
    def _vipps_reported_unsent(attempt, order_id):
        # A subsequently discovered gateway does not mean Next was clicked.
        # The current attempt's own durable dispatch fence and owner report
        # determine whether its independently checked unsent proof still holds.
        return bool(
            attempt.get("vipps_request_status") == "not_sent"
            and all(attempt.get(key) is None for key in (
                "vipps_request_attempted_at", "payment_requested_at", "owner_vipps_approval_completed_at"))
            and isinstance(attempt.get("owner_reported_no_vipps_request_after_attempt_at"), str)
            and attempt["owner_reported_no_vipps_request_after_attempt_at"]
            and attempt.get("payment_failure") == {
                "payment_failed": True, "order_id": order_id,
                "reason": "owner_reported_no_vipps_request_before_dispatch_fence",
            }
        )

    @staticmethod
    def _closed_payment_switch(pending):
        for attempt in (pending.get("recovery") or {}, pending):
            switch = attempt.get("payment_switch") or {}
            if (switch.get("closure") or {}).get("status") == "closed":
                return switch
        return None

    def _same_order_payment_probe(self, pending):
        """Identify a recorded attempt whose local outcome cannot decide merchant actions."""
        if pending.get("order_change") or not pending.get("unpaid_order_id"):
            return False
        if not (pending.get("browser_review") or {}).get("account_reference_digest"):
            return False
        # The exact retained order ID is a candidate, never payment authority.
        # Recovery verifies its fresh merchant state, account, goods and amount.
        if self.provider == "oda" and (pending.get("checkout_payment") or {}).get("method") == "vipps":
            child = pending.get("recovery")
            return (pending.get("unpaid_order_binding_source") in ODA_VIPPS_ORDER_BINDING_SOURCES
                    or isinstance(child, Mapping) and child.get("order_id") == pending["unpaid_order_id"])
        return self.provider in {"oda", "mathem"}

    def _retain_payment_report(self, pending, attempt, field):
        # The payment tab can disappear before Oda updates the order.
        # Persist the observation before any navigation or error return.
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("Checkout changed while recording payment evidence")
            state["pending_checkout"][field] = attempt["confirmation_id"]
        pending[field] = attempt["confirmation_id"]

    def _observe_vipps_request(self, pending, attempt, deadline):
        observed = self.browser.checkout_vipps_request_state(
            attempt.get("vipps_request_context"), deadline=deadline)
        if observed.get("terminal_status") == "ACCEPTED" and not pending.get("vipps_accepted_confirmation_id"):
            self._retain_payment_report(pending, attempt, "vipps_accepted_confirmation_id")
        return observed

    def _observe_archived_expiry(self, pending, records, attempt, observed, *, reconcile):
        """A stopped card switch can leave the prior request only in a protected receipt."""
        terminal = observed.get("terminal_status")
        token = attempt.get("confirmation_id")
        reactivated = attempt.get("vipps_request_status") == "expired" and observed.get("status") == "sent"
        if reactivated or archived_expiry_matches(pending, attempt, records):
            if observed.get("status") != "sent" and terminal not in {"SUBMITTED", "ACCEPTED"}:
                return
            proof = None  # A fresh active observation invalidates the earlier closure.
        else:
            if (not reconcile or pending.get("recovery") or pending.get("order_change")
                    or pending.get("automatic_checkout") or payment_approval_recorded(pending)
                    or observed.get("status") != "expired" or terminal not in VIPPS_REJECTIONS
                    or not token or records.get(token, {}).get("failed_attempt") is not attempt):
                return
            order = pending.get("unpaid_order_id")
            context = attempt.get("vipps_request_context")
            if (not order or not self._vipps_context_matches(context, pending, order, child=True)
                    or not re.fullmatch(r"[0-9a-f]{64}", str(context.get("gateway_url_digest") or ""))
                    or not (attempt.get("vipps_request_attempted_at") or attempt.get("payment_requested_at"))
                    or attempt.get("status") not in UNRESOLVED_CHECKOUT_STATUSES):
                return
            proof = {"confirmation_id": token, "order_id": order, "terminal_status": terminal,
                     "context_digest": vipps_context_digest(context)}
        with self.store.locked() as state:
            if (canonical(state.get("pending_checkout")) != canonical(pending)
                    or canonical(state["protected_results"].get(token)) != canonical(records[token])):
                raise HouseholdError("Checkout changed while observing the prior mobile request")
            if proof is None:
                state["pending_checkout"].pop("archived_vipps_expiry", None)
                if reactivated:
                    require_checkout_evidence_reader(state)
                    reopened = set(pending.get("reopened_vipps_requests", []))
                    state["pending_checkout"]["reopened_vipps_requests"] = sorted(reopened | {token})
            else:
                # Never let one archived expiry stand in for a later, uncertain card dispatch.
                receipts = checkout_retirement.prior_receipts(state, pending)
                if any(key != token and not (checkout_retirement.discarded_preview(key, receipt)
                       and receipt["result"].get("active_confirmation_id") in (pending["confirmation_id"], token))
                       for key, receipt in receipts.items()):
                    return
                checkout_retirement.retained_order(pending, order, receipts)
                require_checkout_evidence_reader(state)
                state["pending_checkout"]["archived_vipps_expiry"] = proof
                if pending.get("reopened_vipps_requests") == [token]:
                    state["pending_checkout"].pop("reopened_vipps_requests")
        for key in ("archived_vipps_expiry", "reopened_vipps_requests"):
            if key in state["pending_checkout"]:
                pending[key] = state["pending_checkout"][key]
            else:
                pending.pop(key, None)

    def _recheck_vipps_expiry(self, attempt):
        return (self.managed_recovery and attempt.get("vipps_request_context")
                and (attempt.get("vipps_request_attempted_at") or attempt.get("payment_requested_at")))

    def _restore_active_request(self, pending, attempt):
        """Supersede an expiry only on a newer active observation of this request."""
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("Checkout changed while rechecking an expired mobile request")
            for checkout in (state["pending_checkout"], pending):
                child = checkout.get("recovery") or {}
                target = checkout if attempt is pending else (
                    child if attempt is pending["recovery"] else child["restore_recovery"])
                target["vipps_request_status"] = "sent"
                target.pop("vipps_expiry_gateway_digest", None)
                if (target.get("payment_failure") or {}).get("reason") == "vipps_request_expired":
                    target.pop("payment_failure", None)
                if (child.get("closed_source") or {}).get("confirmation_id") == attempt["confirmation_id"]:
                    child.pop("closed_source", None)

    def _retained_vipps_active(self, pending, deadline, *, exclude=None, records=None, reconcile=False):
        """Check prior dispatches even after an intervening review or failed submission."""
        active = False
        if records is None:
            records = self.store.read().get("protected_results", {}) if pending.get("unpaid_order_id") else {}
        for attempt in retained_payment_attempts(pending, records):
            if attempt is exclude:
                continue
            # Older builds could archive completion evidence before the
            # merchant updated its order. Losing the tab cannot erase it.
            if attempt_approved(attempt) and not payment_approval_recorded(pending):
                self._retain_payment_report(pending, attempt, "prior_payment_approval_id")
            if review_method(pending, attempt) != "vipps":
                continue
            if not attempt.get("vipps_request_context"):
                continue
            expired = attempt.get("vipps_request_status") == "expired" and vipps_expiry_proven(attempt)
            if expired and (pending.get("order_change") or not self._recheck_vipps_expiry(attempt)):
                continue
            observed = self._observe_vipps_request(pending, attempt, deadline)
            archived = (records.get(attempt.get("confirmation_id")) or {}).get("failed_attempt") is attempt
            if self.managed_recovery and archived:
                self._observe_archived_expiry(pending, records, attempt, observed, reconcile=reconcile)
            elif expired and observed.get("status") == "sent":
                self._restore_active_request(pending, attempt)
            active = active or observed.get("status") == "sent"
        return active

    def _guard_same_order_payment(self, pending, deadline, *, explicit_switch=False):
        """Read under the browser lock, outside the state lock and click callback."""
        if self.provider != "oda" or pending.get("order_change"):
            return
        if payment_approval_recorded(pending):
            raise HouseholdError("Payment approval recorded. Reconcile this order before any new payment.")
        records = self.store.read().get("protected_results", {}) if pending.get("unpaid_order_id") else {}
        if self._retained_vipps_active(pending, deadline, records=records) or payment_approval_recorded(pending):
            raise HouseholdError("Vipps request active or approved. Reconcile this order before any new payment.")
        if unclosed_vipps_dispatch(pending, records) and not explicit_switch:
            raise HouseholdError("The dispatched Vipps request is not positively closed. Reconcile before any retry.")
        if self.managed_recovery and unobserved_card_recovery(pending):
            raise HouseholdError("The dispatched card recovery is unresolved. Reconcile before any retry.")

    def _recovery_old_request_allows_dispatch(self, pending, child):
        if self.provider != "oda":
            return True
        if not pending.get("order_change") and payment_approval_recorded(pending):
            return False
        if child.get("payment_action") == "same_order_payment":
            # A new-order retry pays the merchant's *same* identified order.
            # Its current payable page, exact order/account/amount review and
            # the durable dispatch claim own this decision. An old Vipps poll
            # may remain unknown after the owner closes the phone request;
            # that journal observation is not merchant payment authority.
            return (child.get("order_id") == pending.get("unpaid_order_id")
                    and (child.get("browser_review") or {}).get("order_id") == child.get("order_id"))
        if (child.get("prior_vipps_request_status") == "expired"
                and not vipps_expiry_proven(child.get("closed_source") or {})):
            return False
        if (pending.get("checkout_payment") or {}).get("method") != "vipps":
            return True
        original_status = pending.get("vipps_request_status")
        prior_recovery_closed = (
            original_status is None
            and child.get("prior_vipps_request_status") in {"verifying", "not_sent"}
        )
        legacy_offer = (
            original_status is None
            and pending.get("vipps_request_context") is None
            and pending.get("vipps_request_attempted_at") is None
            and pending.get("payment_requested_at") is None
            and pending.get("unpaid_order_binding_source") == "oda_retry_available_page"
            and child.get("owner_reported_no_vipps_request") is True
            and child.get("original_confirmation_id") == pending.get("confirmation_id")
        )
        return (
            original_status in {"verifying", "not_sent"}
            or (original_status == "expired" and vipps_expiry_proven(pending))
            or self._closed_payment_switch(pending) is not None
            or checkout_payment_closed(pending)
            or prior_recovery_closed
            or legacy_offer
        )

    @staticmethod
    def _recovery_dietary_request_digest(request):
        from dietary_assessment import digest
        request = request or {}
        return digest({
            "dietary_review": request.get("dietary_review"),
            "dietary_review_digest": request.get("dietary_review_digest"),
        })

    def _recovery_dispatch_state_guard(
        self, state, pending, child, request, request_digest, deadline, *, claim,
    ):
        """Validate only local state before the exact recovery click."""
        from dietary_assessment import digest

        try:
            mp.require_calendar_eligible(state, pending.get("menu") or {})
        except HouseholdError as exc:
            raise CheckoutPreconditionError(str(exc)) from exc
        confirmation_id = child["confirmation_id"]
        if self._read_protected_result(state, confirmation_id, "checkout"):
            raise CheckoutPreconditionError("Recovery confirmation already has a protected result")
        if state.get("pending_cancellation"):
            raise CheckoutPreconditionError("The exact order has a pending cancellation; do not send another payment")
        current = state.get("pending_checkout")
        current_child = (current or {}).get("recovery")
        if (not isinstance(current, Mapping)
                or current.get("status") != pending.get("status")
                or not isinstance(current_child, Mapping)
                or current_child.get("status") != "awaiting_confirmation"
                or current_child.get("confirmation_id") != confirmation_id
                or canonical(current) != canonical(pending)):
            raise CheckoutPreconditionError("Recovery state changed before payment")
        if state.get("checkout_payment") != pending.get(
            "payment_preference", pending.get("checkout_payment")
        ):
            raise CheckoutPreconditionError("Payment preference changed during recovery")
        if canonical(current_child.get("browser_review", {}).get("payment_choice")) != canonical(
            child.get("browser_review", {}).get("payment_choice")
        ):
            raise CheckoutPreconditionError("Recovery payment choice changed before payment")
        profile = state.get("profile") or {}
        current_profile_digest = digest({
            "diet": profile.get("diet"),
            "equipment": (profile.get("meals") or {}).get("equipment", []),
        })
        if current_profile_digest != child.get("dietary_assessment", {}).get("profile_digest"):
            raise CheckoutPreconditionError(
                "Recovery dietary profile changed before payment; prepare a new review"
            )
        if self._recovery_dietary_request_digest(request) != request_digest:
            raise CheckoutPreconditionError("Recovery dietary review changed before payment")
        if deadline is not None and time.monotonic() >= deadline:
            raise CheckoutPreconditionError("Recovery request expired before payment")
        if confirmation_deadline_expired(child, self._now()):
            raise CheckoutPreconditionError("Recovery confirmation expired before payment")
        try:
            self._pending_scheduler_guard(state, pending)
        except HouseholdError as exc:
            raise CheckoutPreconditionError(str(exc)) from exc
        if not self._recovery_old_request_allows_dispatch(current, current_child):
            raise CheckoutPreconditionError(
                "The original Oda/Vipps request is not positively closed; do not retry payment"
            )
        if claim:
            current_child["status"] = "clicking"
            if child["browser_review"]["payment_choice"]["method"] == "saved_card":
                current_child["authentication_unresolved"] = True
            return deepcopy(current)
        return None

    def _recovery_prepared_view(self, pending):
        child = pending["recovery"]
        return {"confirmed": False, "recovery": True, "order_id": child["order_id"],
                "confirmation_id": child["confirmation_id"], "original_confirmation_id": pending["confirmation_id"],
                "confirmation_policy": self.confirmation_policy, "confirmation_required": True,
                "summary": self._recovery_summary(pending, child["browser_review"], child["dietary_assessment"]),
                "next": "Review this same merchant payment. Confirm only this fresh recovery confirmation after authorization; no replacement payment has been sent."}

    def _adopt_checkout_vipps_request(self, pending, order_id, deadline):
        """Retain a native gateway only after the caller binds its exact order."""
        child = pending.get("recovery")
        attempt = checkout_review(pending)
        if not hasattr(self.browser, "adopt_vipps_request"):
            return pending, None
        change = pending.get("order_change") or {}
        if change:
            if change.get("requested_delivery") or change.get("order_id") != order_id:
                return pending, None
            current = self.provider_client.call("get_order", {"order_number": order_id}, deadline=deadline)
            require_provider_identity(current, order_id)
            if not oda_order_matches_addition(change["before"]["order"], current,
                    {"items": [], "total": 0}, provider="oda"):
                return pending, None
            self.browser.read_order_binding(order_id, current, deadline=deadline,
                                            expected_binding=change["binding"])
        context = self.browser.adopt_vipps_request(
            pending["cart"], attempt["browser_review"], deadline=deadline, order_id=order_id,
            **({"addition": True} if change else {}))
        if not self._vipps_context_matches(context, pending, order_id, child=bool(child)):
            return pending, None
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("The payment changed during gateway adoption")
            target = state["pending_checkout"]["recovery"] if child else state["pending_checkout"]
            target["vipps_request_context"] = deepcopy(context)
            # Finding the hosted request does not prove whether Next ran or
            # the provider closed it. Earlier phone reports or page timeouts
            # must not authorize another payment while we observe this one.
            target["vipps_request_status"] = "unknown"
            target.pop("vipps_expiry_gateway_digest", None)
            if (target.get("payment_failure") or {}).get("reason") in {
                    "owner_reported_no_vipps_request_before_dispatch_fence", "vipps_request_expired"}:
                target.pop("payment_failure", None)
            state["pending_checkout"]["unpaid_order_id"] = order_id
            state["pending_checkout"]["unpaid_order_binding_source"] = "oda_reconciled_exact_order"
            pending = deepcopy(state["pending_checkout"])
        return pending, context

    def _checkout_abort_payment(self, deadline, confirmation_id):
        """Close only the exact active provider payment, retaining its checkout."""
        if self.provider != "oda" or self.browser is None or not confirmation_id:
            raise HouseholdError("Payment abort requires the exact active Oda confirmation")
        with self._browser_operation(deadline):
            snapshot = self.store.read()
            if snapshot.get("pending_cancellation"):
                raise HouseholdError("Finish the pending order cancellation before changing its payment")
            pending = deepcopy(snapshot.get("pending_checkout"))
            if not isinstance(pending, Mapping) or pending.get("order_change"):
                raise HouseholdError("No exact new-order Oda payment is pending abort")
            attempt = self._checkout_attempt_for_abort(pending, confirmation_id)
            order_id = safe_order_id(attempt.get("order_id") if attempt is not pending else pending.get("unpaid_order_id"))
            current = self._exact_checkout_order_for_cancellation(pending, order_id, deadline)
            tracking = str(current["tracking"].get("status") or "").casefold()
            if tracking in {"cancelled", "canceled"}:
                return {"confirmed": False, "payment_abort_status": "closed", "order_id": order_id,
                        "confirmation_id": confirmation_id, "retry_allowed": False,
                        "next": "The merchant order is already cancelled. Reconcile that exact cancellation; do not repeat payment."}
            method = review_method(pending, attempt)
            if method not in {"saved_card", "vipps"}:
                raise HouseholdError("The active Oda payment method is unavailable")
            context = attempt.get("authentication_context") if method == "saved_card" else attempt.get("vipps_request_context")
            failure = attempt.get("payment_failure") or {}
            known_card_failure = (method == "saved_card" and failure.get("payment_failed") is True
                                  and checkout_payment_closed(pending))
            if method == "saved_card" and not isinstance(context, Mapping) and not (
                    known_card_failure):
                raise HouseholdError("The exact card payment context is unavailable; reconcile it before aborting")
            if method == "vipps" and not isinstance(context, Mapping):
                pending, context = self._adopt_checkout_vipps_request(pending, order_id, deadline)
                attempt = pending.get("recovery") or pending
                if not isinstance(context, Mapping):
                    raise HouseholdError("The exact Vipps request is unavailable; reconcile it before aborting")
            prior = deepcopy(attempt.get("payment_abort") or {})
            if prior and (prior.get("confirmation_id") != confirmation_id
                          or prior.get("order_id") != order_id or prior.get("method") != method):
                raise HouseholdError("The retained payment abort belongs to another attempt")
            source_switch = attempt.get("payment_switch") or {}
            if (method == "vipps" and not prior
                    and source_switch.get("source_confirmation_id") == confirmation_id
                    and (source_switch.get("cancel_attempted") or (source_switch.get("closure") or {}).get("status") in {"closed", "paid"})):
                inherited_closure = source_switch.get("closure") or {}
                prior = {"confirmation_id": confirmation_id, "order_id": order_id,
                         "method": method, "status": inherited_closure.get("status") if inherited_closure.get("status") in {"closed", "paid"} else "observing",
                         "cancel_attempted": bool(source_switch.get("cancel_attempted")),
                         **({"cancel_evidence": deepcopy(source_switch["cancel_evidence"])}
                            if source_switch.get("cancel_evidence") else {}),
                         **({"closure": deepcopy(source_switch["closure"])}
                            if isinstance(source_switch.get("closure"), Mapping) else {})}

            def update_abort(changes):
                nonlocal pending, attempt, prior
                with self.store.locked() as state:
                    if canonical(state.get("pending_checkout")) != canonical(pending):
                        raise HouseholdError("The payment changed during abort")
                    target = state["pending_checkout"]["recovery"] if attempt is not pending else state["pending_checkout"]
                    target["payment_abort"] = {**prior, **deepcopy(changes)}
                    pending = deepcopy(state["pending_checkout"])
                    attempt = pending["recovery"] if "recovery" in pending else pending
                    prior = deepcopy(attempt["payment_abort"])

            if not attempt.get("payment_abort"):
                update_abort({"confirmation_id": confirmation_id, "order_id": order_id,
                              "method": method, "status": prior.get("status", "observing"),
                              "cancel_attempted": bool(prior.get("cancel_attempted")),
                              **({"cancel_evidence": deepcopy(prior["cancel_evidence"])}
                                 if prior.get("cancel_evidence") else {}),
                              **({"closure": deepcopy(prior["closure"])}
                                 if isinstance(prior.get("closure"), Mapping) else {})})

            def before_abort(evidence):
                if prior.get("cancel_attempted"):
                    raise HouseholdError("The payment cancellation was already attempted; observe it without repeating")
                update_abort({"cancel_attempted": True, "cancel_evidence": deepcopy(evidence),
                              "status": "closing"})

            closure = prior.get("closure")
            if not isinstance(closure, Mapping) or closure.get("status") not in {"closed", "paid"}:
                if method == "saved_card":
                    if known_card_failure:
                        closure = {"status": "closed", "order_id": order_id,
                                   "payment_id": (context or {}).get("payment_id"),
                                   "terminal_status": "FAILED", "source": "native_payment_failure",
                                   "cancel_attempted": False}
                    else:
                        closure = self.browser.abort_card_payment(
                            context, before_abort, order_id=order_id, deadline=deadline,
                            prior=deepcopy(prior))
                else:
                    closure = self.browser.close_vipps_request(
                        context, before_abort, deadline=deadline, prior=deepcopy(prior))
                if not isinstance(closure, Mapping):
                    closure = {"status": "unknown"}
                card_proofs = ({("oda_three_ds", "checkout-payment-retry"),
                                ("native_payment_failure", "FAILED")}
                               if closure.get("status") == "closed" else
                               {("oda_three_ds", "checkout-payment-success")})
                if closure.get("status") in {"closed", "paid"} and (
                        method == "saved_card" and (
                            closure.get("order_id") != order_id
                            or closure.get("payment_id") != (context or {}).get("payment_id")
                            or (closure.get("source"), closure.get("terminal_status")) not in card_proofs)
                        or method == "vipps" and (
                            closure.get("gateway_url_digest") != context.get("gateway_url_digest")
                            or closure.get("payment_id") != (prior.get("cancel_evidence") or {}).get("payment_id", closure.get("payment_id")))):
                    closure = {"status": "unknown"}
                update_abort({"closure": deepcopy(dict(closure)),
                              "status": closure.get("status") if closure.get("status") in {"closed", "paid"} else "unknown"})
            status = closure.get("status")
            result = {"confirmed": False, "confirmation_id": confirmation_id,
                      "order_id": order_id, "payment_abort_status": status,
                      "retry_allowed": False}
            if status == "paid":
                reconciled = self._checkout_reconcile_unlocked(deadline, confirmation_id)
                return {**reconciled, "payment_abort_status": "paid", "retry_allowed": False,
                        "next": "The payment may have been accepted. Reconcile this exact purchase before any order cancellation."}
            if status == "closed":
                return {**result, "payment_closed": True,
                        "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"},
                        "next": "The exact payment is closed. For an explicit same-order cancellation, use orders cancel_prepare; a different payment method requires a separately reviewed switch."}
            return {**result, "payment_closed": False,
                    "next": "The old payment closure is unknown. Resume abort_payment to observe that exact request. For payment of this same unpaid order, checkout prepare recovery=true may inspect the merchant's current payment page; a fresh review is required before any new payment. Do not create another order or repeat this abort click."}

    def _checkout_switch_payment(self, deadline, confirmation_id, checkout_payment):
        if self.provider != "oda" or self.browser is None:
            raise HouseholdError("Payment switching requires the dedicated Oda browser")
        if not isinstance(confirmation_id, str) or not confirmation_id:
            raise HouseholdError("Payment switching requires the exact current confirmation_id")
        if not isinstance(checkout_payment, Mapping):
            raise HouseholdError("Payment switching requires the requested checkout_payment")
        payment = checkout_payment_settings(checkout_payment, self.provider)
        preview = self.store.read().get("pending_checkout") or {}
        if preview.get("status") == "awaiting_confirmation" and not preview.get("recovery"):
            if confirmation_id != preview.get("confirmation_id"):
                raise HouseholdError("Payment switching must identify the current checkout review")
            # Preparation owns its browser lock; its journal comparison keeps
            # this pre-dispatch selection tied to the supplied current review.
            return self._checkout_prepare(deadline, payment_override=payment,
                                          _switch_confirmation_id=confirmation_id)
        with self._browser_operation(deadline):
            state = self.store.read()
            if state.get("pending_cancellation"):
                raise HouseholdError("Finish the pending order cancellation before changing its payment")
            completed = self._read_protected_result(state, confirmation_id, "checkout")
            if completed:
                return completed
            pending = deepcopy(state.get("pending_checkout"))
            if not pending:
                raise HouseholdError("No Oda checkout is pending")
            child = pending.get("recovery")
            if child and child.get("status") == "awaiting_confirmation":
                switch = child.get("payment_switch") or {}
                current_review = confirmation_id == child.get("confirmation_id")
                replay = (confirmation_id == switch.get("source_confirmation_id")
                          and switch.get("checkout_payment") == payment
                          and child.get("browser_review", {}).get("payment_choice") == payment)
                if not (current_review or replay):
                    raise HouseholdError("Payment switching must identify the current recovery review")
                source = child.get("restore_recovery") or {}
                if (child.get("explicit_switch") and source.get("explicit_switch")
                        and source.get("payment_failure") and payment != child["browser_review"]["payment_choice"]):
                    raise HouseholdError("A declined switch can only review the same saved card")
                if (child.get("browser_review", {}).get("payment_choice") == payment
                        and not confirmation_deadline_expired(child, self._now())):
                    self._guard_same_order_payment(pending, deadline, explicit_switch=child.get("explicit_switch") is True)
                    return self._recovery_prepared_view(pending)
                return self._checkout_recovery_prepare_unlocked(deadline, payment, _switch_payment=current_review)
            if pending.get("status") not in UNRESOLVED_CHECKOUT_STATUSES:
                raise HouseholdError("No dispatched Oda payment is pending")
            source_child = bool(child)
            attempt = child if source_child else pending
            method = ((attempt.get("browser_review") or {}).get("payment_choice")
                      if source_child else pending.get("checkout_payment")) or {}
            if confirmation_id != attempt.get("confirmation_id"):
                raise HouseholdError("Payment switching must identify the current payment attempt")
            same_method = method.get("method") == payment["method"]
            if same_method and not (self.managed_recovery and self._same_order_payment_probe(pending)
                                    and declined_card_switch(pending, payment, state["protected_results"])):
                raise HouseholdError("The requested payment method is already in use; reconcile this attempt")
            result = self._checkout_reconcile_unlocked(deadline, confirmation_id)
            if result.get("confirmed") or result.get("cancelled"):
                return result
            state = self.store.read()
            pending = deepcopy(state.get("pending_checkout"))
            if same_method and (result.get("payment_replacement_blocked") or not pending
                                or checkout_review(pending).get("confirmation_id") != confirmation_id
                                or not declined_card_switch(pending, payment, state["protected_results"])):
                return result
            attempt = pending["recovery"] if source_child else pending
            change = pending.get("order_change") or {}
            if not change and self._same_order_payment_probe(pending):
                if result.get("payment_replacement_blocked"):
                    return result
                # Switching the method on an existing new order uses its
                # current merchant payment review. The old request remains in
                # the journal; its locally unknown outcome cannot suppress a
                # different supported method offered for this same order.
                return self._checkout_recovery_prepare_unlocked(deadline, payment, _switch_payment=True)
            abort = attempt.get("payment_abort") or {}
            abort_closure = abort.get("closure") or {}
            closed_abort = abort_closure.get("status") == "closed" and checkout_payment_closed(pending)
            if abort.get("cancel_attempted") and not closed_abort:
                return {**result, "payment_switch_pending": True, "retry_allowed": False,
                        "next": "The prior payment abort is unresolved. Resume abort_payment with this confirmation to observe it; do not cancel or pay again."}
            if change.get("requested_delivery"):
                raise HouseholdError("Payment switching is unavailable for this delivery change")
            context = None
            if method.get("method") == "vipps":
                context = attempt.get("vipps_request_context")
                if not isinstance(context, Mapping):
                    # Legacy failures may predate gateway journalling. Bind one
                    # exact unpaid merchant order first, then adopt only native
                    # evidence for its original hosted payment. No notification
                    # report or missing journal entry establishes terminality.
                    candidate = (change.get("order_id") if change else
                                 attempt.get("order_id") if source_child else
                                 (pending.get("unpaid_order_id") or result.get("unpaid_order_id")))
                    if candidate and hasattr(self.browser, "adopt_vipps_request"):
                        order_id = candidate if change else self._checkout_recovery_target(pending, deadline,
                            candidate if not source_child and pending.get("unpaid_order_binding_source") not in ODA_VIPPS_ORDER_BINDING_SOURCES else None)
                        pending, context = self._adopt_checkout_vipps_request(pending, order_id, deadline)
                        attempt = pending["recovery"] if source_child else pending
                if not self._vipps_context_matches(context, pending,
                        change.get("order_id") or attempt.get("order_id"), child=source_child):
                    raise HouseholdError("The exact Vipps request is not retained; reconcile its original payment without another dispatch")
            else:
                failure = attempt.get("payment_failure") or {}
                if failure.get("payment_failed") is not True and not closed_abort:
                    return {**result, "payment_switch_pending": True,
                            "next": "The original card payment has no verified terminal failure. Complete or resolve that same bank payment, then reconcile; no replacement payment has been sent."}
            inherited = attempt.get("payment_switch") or {}
            switch = inherited if inherited.get("source_confirmation_id") == confirmation_id else None
            if switch and switch.get("checkout_payment") != payment:
                raise HouseholdError("A different payment switch is already in progress")

            def update_switch(changes):
                nonlocal pending, switch
                with self.store.locked() as locked:
                    if canonical(locked.get("pending_checkout")) != canonical(pending):
                        raise HouseholdError("The payment attempt changed during switching")
                    target = locked["pending_checkout"]["recovery"] if source_child else locked["pending_checkout"]
                    target["payment_switch"] = {**(switch or {}), **deepcopy(changes)}
                    pending = deepcopy(locked["pending_checkout"])
                    switch = deepcopy((pending["recovery"] if source_child else pending)["payment_switch"])

            if not switch:
                update_switch({"source_confirmation_id": confirmation_id, "checkout_payment": payment,
                               "status": "closing", "started_at": self._now().isoformat()})

            def before_cancel(evidence):
                if switch.get("cancel_attempted"):
                    raise HouseholdError("The Vipps cancellation was already attempted; observe it without repeating")
                update_switch({"cancel_attempted": True, "cancel_evidence": evidence, "status": "closing"})

            if (switch.get("closure") or {}).get("status") != "closed":
                if closed_abort:
                    closure = deepcopy(abort_closure)
                elif method.get("method") == "vipps":
                    closure = self.browser.close_vipps_request(context, before_cancel, deadline=deadline, prior=deepcopy(switch))
                else:
                    card_context = attempt.get("authentication_context") or {}
                    closure = {"status": "closed", "terminal_status": "FAILED", "source": "native_payment_failure",
                               "payment_id": card_context.get("payment_id"), "order_id": failure["order_id"]}
                    if card_context.get("checkout_request_id"):
                        closure.update(card_failure_context=deepcopy(card_context),
                                       order_id=failure["order_id"], order_change_id=failure.get("order_change_id"))
                update_switch({"closure": closure, "status": "closed" if closure.get("status") == "closed" else "unresolved"})
                if closure.get("status") == "paid":
                    result = self._checkout_reconcile_unlocked(deadline, confirmation_id)
                    return {**result, "payment_switch_pending": not result.get("confirmed"),
                            "next": "The original payment reports acceptance. Reconcile it; do not send a replacement payment."}
                if closure.get("status") != "closed":
                    return {"confirmed": False, "confirmation_id": confirmation_id, "payment_switch_pending": True,
                            "retry_allowed": False, "recovery_preparation_available": False,
                            "next": "The original payment is not proven closed. Resume switch_payment with this same confirmation to observe it; no replacement payment has been sent."}
            if change:
                target = self.browser.prepare_oda_addition_retry(change["order_id"], pending["cart"], change["before"]["order"],
                    change["binding"], deadline=deadline, closure=deepcopy(switch["closure"]),
                    retained_target=deepcopy(switch.get("target")))
                if (not isinstance(target, Mapping) or target.get("order_id") != change["order_id"]
                        or not isinstance(target.get("order_change_id"), str) or not target["order_change_id"]):
                    return {"confirmed": False, "confirmation_id": confirmation_id, "payment_switch_pending": True,
                            "retry_allowed": False, "recovery_preparation_available": False,
                            "next": "The original addition retry target is not verified. Resume this same switch without restaging goods or sending payment."}
                if (isinstance(context, Mapping) and context.get("provider_charge_minor") is not None
                        and (target.get("payment_id") != context.get("payment_id")
                             or target["order_change_id"] != context.get("order_change_id"))):
                    raise HouseholdError("The closed Oda addition payment target changed")
                update_switch({"target": target, "status": "ready"})
            return self._checkout_recovery_prepare_unlocked(deadline, payment)

    def _checkout_recovery_target(self, pending, deadline, requested_order_id=None):
        if self.provider not in {"oda", "mathem"} or self.browser is None:
            raise HouseholdError("Merchant payment recovery is unavailable for this installation")
        requested = safe_order_id(requested_order_id) if requested_order_id is not None else None
        if requested is not None and (
            self.provider != "oda"
            or pending.get("order_change")
            or (pending.get("checkout_payment") or {}).get("method") != "vipps"
        ):
            raise HouseholdError("An exact recovery order_id is supported only for an Oda/Vipps new order")
        if pending.get("order_change"):
            change = pending["order_change"]
            failure = pending.get("payment_failure") or {}
            switch = self._closed_payment_switch(pending) if self.provider == "oda" else None
            target = (switch or {}).get("target") or {}
            oda_target = bool(switch and target.get("order_id") == change["order_id"] and target.get("order_change_id"))
            if (change.get("requested_delivery") or not (oda_target or (
                    self.provider in {"oda", "mathem"} and failure.get("payment_failed") is True
                    and failure.get("order_id") == change["order_id"] and failure.get("order_change_id")))):
                raise HouseholdError("The original merchant change and its goods must be bound before addition recovery")
            order_id = change["order_id"]
            order = self.provider_client.call("get_order", {"order_number": order_id}, deadline=deadline)
            tracking = self.provider_client.call("order_tracking", {"order_number": order_id}, deadline=deadline)
            if (str(order.get("orderNumber") or order.get("order_number") or "") != order_id
                    or str(tracking.get("orderNumber") or tracking.get("order_id") or "") != order_id
                    or tracking.get("status") != "unpaid_order_change"):
                raise HouseholdError("The original addition is no longer unpaid; reconcile it before recovery")
            # The paid base must still be unchanged. Added goods are bound by
            # the retry target captured during the original validated submit.
            if not oda_order_matches_addition(change["before"]["order"], order,
                    {"items": [], "total": 0}, provider=self.provider):
                raise HouseholdError("The original paid order changed before addition recovery")
            if oda_target:
                if hasattr(self.browser, "_invoke"):
                    # Reconstruct this read-only review from the retained
                    # payment ID even after a browser restart or stale tab.
                    self.browser.prepare_oda_addition_retry(order_id, pending["cart"], change["before"]["order"],
                        change["binding"], deadline=deadline, closure=deepcopy(switch["closure"]),
                        retained_target=deepcopy(target))
                else:
                    self.browser.verify_oda_addition_retry(order_id, pending["cart"], change["before"]["order"],
                        change["binding"], target, deadline=deadline)
            return order_id
        retained_order_id = pending.get("unpaid_order_id")
        failed_order_id = (pending.get("payment_failure") or {}).get("order_id")
        if self.managed_recovery and retail_evidence.incomplete_baseline(pending, self.provider):
            raise HouseholdError("Incomplete merchant history cannot prove a unique new order")
        binding_source = pending.get("unpaid_order_binding_source")
        abandoned_order_ids = self._abandoned_order_ids(self.store.read())
        if requested in abandoned_order_ids:
            raise HouseholdError(
                "This merchant order was explicitly abandoned and must never be recovered"
            )
        if (self.provider == "oda"
                and (pending.get("checkout_payment") or {}).get("method") == "vipps"
                and (retained_order_id is None
                     or binding_source not in ODA_VIPPS_ORDER_BINDING_SOURCES)
                and requested is None):
            raise HouseholdError(
                "Recovery has no exact Oda order identity; supply the order_id only after "
                "the owner identifies that order as Betaling påbegynt"
            )
        if pending.get("candidate_binding_ambiguous"):
            raise HouseholdError("Recovery cannot resolve an earlier ambiguous merchant-order set")
        infer = requested is not None or (failed_order_id is None and (
            retained_order_id is None or retail_evidence.inferred_identity(pending)))
        before = retail_evidence.listed_ids(pending["orders_before"], require_complete=infer)
        if self.managed_recovery:
            before |= retail_evidence.prior_ids(self.store.read(), pending)
        if infer:
            orders = self.provider_client.call("get_orders", {"page": 1, "size": 20}, deadline=deadline)
            if self.managed_recovery:
                orders = self._checkout_candidate_history(pending, orders, before | abandoned_order_ids, deadline)
            candidates = self._remaining_checkout_orders(pending, orders, before | abandoned_order_ids, deadline)
            if self.managed_recovery and len(candidates) > 1:
                self._remember_checkout_candidates(pending, retail_evidence.outstanding(pending) | candidates)
                raise HouseholdError("Recovery requires exactly one new merchant order. Reconcile the possible orders first")
            if requested is not None:
                if candidates != {requested} or retained_order_id not in (None, requested):
                    raise HouseholdError("Recovery requires exactly one new merchant order matching the supplied order")
            elif len(candidates) != 1 or retained_order_id and retained_order_id not in candidates:
                raise HouseholdError("Recovery cannot identify one original merchant order; reconcile this attempt")
            order_id = candidates.pop()
        else:
            order_id = safe_order_id(failed_order_id if failed_order_id is not None else retained_order_id)
        if order_id in before or retail_evidence.conflicts(pending, order_id):
            raise HouseholdError("Recovery conflicts with previously observed merchant orders")
        if pending.get("payment_failure") and pending["payment_failure"]["order_id"] != order_id:
            raise HouseholdError("The unpaid order differs from the original payment failure")
        if self._order_was_abandoned(self.store.read(), order_id):
            raise HouseholdError(
                "This merchant order was explicitly abandoned and must never be recovered"
            )
        order, tracking = self._read_checkout_pair(pending, order_id, deadline)
        try:
            retail_evidence.verify_pair(order, tracking, order_id, pending,
                                        retail_evidence.listed_order(orders, order_id) if infer else None)
        except HouseholdError as exc:
            raise HouseholdError("Recovery order and tracking IDs differ or merchant evidence conflicts") from exc
        tracking_status = str(tracking.get("status") or "")
        active_recovery = pending.get("recovery")
        owner_reported_no_request = bool(
            requested is not None
            or (
                pending.get("vipps_request_status") == "not_sent"
                and pending.get("owner_reported_no_vipps_request_after_attempt_at")
                and pending.get("payment_failure") == {
                    "payment_failed": True, "order_id": order_id,
                    "reason": "owner_reported_no_vipps_request_before_dispatch_fence",
                }
            )
            or (
                isinstance(active_recovery, Mapping)
                and active_recovery.get("order_id") == order_id
                and (
                    (
                        active_recovery.get("owner_reported_no_vipps_request") is True
                        and active_recovery.get("original_confirmation_id") == pending.get("confirmation_id")
                    )
                    or (
                        active_recovery.get("vipps_request_status") == "not_sent"
                        and isinstance(active_recovery.get("owner_reported_no_vipps_request_after_attempt_at"), str)
                        and bool(active_recovery["owner_reported_no_vipps_request_after_attempt_at"])
                        and active_recovery.get("payment_failure") == {
                            "payment_failed": True,
                            "order_id": order_id,
                            "reason": "owner_reported_no_vipps_request_before_dispatch_fence",
                        }
                    )
                )
            )
        )
        payment_page = {}
        payment_closed = checkout_payment_closed(pending)
        same_order_probe = self._same_order_payment_probe(pending)
        needs_page_binding = (
            self.provider == "oda"
            and (pending.get("checkout_payment") or {}).get("method") == "vipps"
            and binding_source not in ODA_VIPPS_ORDER_BINDING_SOURCES
        )
        requires_retry_page = (requested is not None or needs_page_binding and not payment_closed)
        current_attempt = (active_recovery if active_recovery
                           and active_recovery.get("status") != "awaiting_confirmation" else pending)
        current_payment = ((current_attempt.get("browser_review") or {}).get("payment_choice")
                           if current_attempt is not pending else pending.get("checkout_payment")) or {}
        contextless_legacy = (
            self.provider == "oda" and current_payment.get("method") == "vipps"
            and current_attempt.get("vipps_request_status") in {None, "not_sent"}
            and current_attempt.get("vipps_request_context") is None
            and current_attempt.get("vipps_request_attempted_at") is None
            and current_attempt.get("payment_requested_at") is None
            and not payment_closed and self._closed_payment_switch(pending) is None
        )
        if self.provider == "oda" and (requires_retry_page or contextless_legacy
                                        or owner_reported_no_request and not payment_closed
                                        or tracking_status in {"paid_and_modifiable", "paid_and_not_modifiable"}
                                        and (owner_reported_no_request or same_order_probe)):
            payment_page = self.browser.order_payment_state(order_id, deadline=deadline)
        verified_retry_control = payment_page.get("status") in {"retry_available", "payment_started"}
        verified_payment_started = payment_page.get("payment_started_page") is True
        misleading_paid_status = (
            self.provider == "oda"
            and (owner_reported_no_request or same_order_probe)
            and tracking_status in {"paid_and_modifiable", "paid_and_not_modifiable"}
            and verified_retry_control
        )
        if tracking_status != "unpaid_order" and not misleading_paid_status:
            raise HouseholdError("Oda reports the original order is no longer unpaid; reconcile it before recovery")
        if requires_retry_page and not verified_retry_control:
            raise HouseholdError("Oda did not expose a payable retry control for this exact order")
        if ((requested is not None or contextless_legacy
                or owner_reported_no_request and not payment_closed)
                and not verified_payment_started):
            raise HouseholdError("Oda did not show the exact order's payment-started page required for this legacy attempt")
        # MCP omits an unpaid order's address. The native retry review below
        # independently verifies it and the original account reference.
        addressed = order if "deliveryAddress" in order or "delivery_address" in order else {
            **order, "deliveryAddress": pending["summary"]["delivery"]["address"]}
        if not order_matches_checkout(addressed, pending["summary"], provider=self.provider):
            raise HouseholdError("The unpaid order goods, amount or delivery differ from the original checkout")
        return order_id

    def _checkout_recovery_prepare(self, deadline, checkout_payment=None, requested_order_id=None,
                                   original_confirmation_id=None):
        with self._browser_operation(deadline):
            return self._checkout_recovery_prepare_unlocked(
                deadline, checkout_payment, requested_order_id, original_confirmation_id
            )

    @staticmethod
    def _recovery_browser_options(pending):
        if not pending.get("order_change"):
            return {}
        switch = OrderOperations._closed_payment_switch(pending)
        target = (switch or {}).get("target")
        original_context = pending.get("vipps_request_context") or {}
        charge = original_context.get("provider_charge_minor")
        added = ((pending.get("browser_review") or {}).get("order_amounts") or {}).get("added_minor")
        return {"addition": {**pending["order_change"],
                             "order_change_id": target["order_change_id"] if target else pending["payment_failure"]["order_change_id"],
                             **({"added_goods_minor": added} if added is not None else {}),
                             **({"provider_charge_minor": charge} if charge is not None else {}),
                             **({"payment_switch_target": deepcopy(target)} if target else {})}}

    def _recovery_summary(self, pending, review, assessment):
        summary = {**deepcopy(pending["summary"]), "dietary_assessment": assessment,
                   "payment": review["payment_display"],
                   "payment_method": review["payment_choice"]["method"]}
        if self.provider == "mathem" and not pending.get("order_change"):
            # Show the retry's actual rows, including absent delivery/credit
            # rows, while preserving the original review in the journal.
            summary["amounts"] = {
                key: ({label: amount / 100 for label, amount in value.items()} if isinstance(value, Mapping)
                      else value / 100 if value is not None else None)
                for key, value in review["amounts_minor"].items() if key != "discount_breakdown"
            }
            summary["discount_breakdown"] = {
                key: value / 100 if value is not None else None
                for key, value in review["amounts_minor"]["discount_breakdown"].items()
            }
        overview = review["amounts_minor"]["provider_total"]
        if pending.get("order_change") and review.get("provider_charge_minor") is not None:
            summary["provider_charge_total"] = review["provider_charge_minor"] / 100
        if pending.get("order_change") and overview != money_cents(summary["total"]):
            summary["merchant_summary_total"] = overview / 100
        if (not pending.get("order_change")
                and ((pending.get("recovery") or {}).get("explicit_switch") or unclosed_vipps_dispatch(pending))
                and review["payment_choice"]["method"] == "saved_card"):
            summary["payment_warning"] = "The first Vipps request may still be open. Do not approve both payments."
        return summary

    def _checkout_recovery_prepare_unlocked(self, deadline, checkout_payment=None,
                                            requested_order_id=None,
                                            original_confirmation_id=None, *, _switch_payment=False):
        state = self.store.read()
        if state.get("pending_cancellation"):
            raise HouseholdError("Finish the pending order cancellation before changing its payment")
        pending = deepcopy(state.get("pending_checkout"))
        if not pending or pending.get("status") not in {"clicking", "uncertain", "awaiting_user_payment"}:
            raise HouseholdError("No original dispatched checkout is pending recovery")
        if self.managed_recovery and retail_evidence.incomplete_baseline(pending, self.provider):
            raise HouseholdError("Incomplete merchant history requires reconciliation with independent order evidence")
        current_child = pending.get("recovery") or {}
        if (requested_order_id is not None
                and original_confirmation_id != pending.get("confirmation_id")
                and not (original_confirmation_id == current_child.get("confirmation_id")
                         and requested_order_id == current_child.get("order_id") == pending.get("unpaid_order_id"))):
            raise HouseholdError("Exact Oda recovery does not match the original or current checkout confirmation")
        active_attempt = pending.get("recovery") or pending
        if (active_attempt.get("vipps_request_status") == "expired"
                and not vipps_expiry_proven(active_attempt)):
            result = self._checkout_reconcile_unlocked(deadline, active_attempt["confirmation_id"])
            pending = deepcopy(self.store.read().get("pending_checkout"))
            if not pending or result.get("confirmed"):
                return result
            active_attempt = pending.get("recovery") or pending
        legacy_retry_offer = (
            requested_order_id is not None
            and active_attempt is pending
            and active_attempt.get("vipps_request_status") is None
            and active_attempt.get("vipps_request_context") is None
            and active_attempt.get("vipps_request_attempted_at") is None
            and active_attempt.get("payment_requested_at") is None
        )
        same_order_probe = self._same_order_payment_probe(pending)
        explicit_switch = (_switch_payment and (checkout_payment or {}).get("method") == "saved_card"
                           and (unclosed_vipps_dispatch(pending)
                                or declined_card_switch(pending, checkout_payment, state["protected_results"])
                                or current_child.get("status") == "awaiting_confirmation"
                                and current_child.get("explicit_switch") is True
                                and current_child["browser_review"]["payment_choice"] == checkout_payment))
        if same_order_probe or payment_approval_recorded(pending):
            self._guard_same_order_payment(pending, deadline, explicit_switch=explicit_switch)
        if (self.provider == "oda" and (pending.get("checkout_payment") or {}).get("method") == "vipps"
                and (active_attempt is pending or active_attempt.get("status") != "awaiting_confirmation")
                and active_attempt.get("vipps_request_status") not in {"expired", "verifying", "not_sent"}
                and not active_attempt.get("payment_failure")
                and not switch_closes_active_attempt(pending)
                and not legacy_retry_offer and not same_order_probe):
            return self._checkout_reconcile_unlocked(deadline, pending["confirmation_id"])
        child = pending.get("recovery")
        if (child and child.get("status") != "awaiting_confirmation"
                and not same_order_probe
                and not switch_closes_active_attempt(pending)):
            result = self._checkout_reconcile_unlocked(deadline, pending["confirmation_id"])
            pending = deepcopy(self.store.read().get("pending_checkout"))
            child = (pending or {}).get("recovery")
            if (not result.get("recovery_preparation_available") or not child
                    or not child.get("payment_failure")):
                return result
        authentication = self._checkout_authentication_wait(pending, deadline)
        if authentication and not same_order_probe:
            return authentication
        order_id = self._checkout_recovery_target(pending, deadline, requested_order_id)
        stored_pending = deepcopy(pending)
        defer_order_binding = False
        if (self.provider == "oda"
                and (pending.get("checkout_payment") or {}).get("method") == "vipps"
                and not pending.get("order_change")
                and pending.get("unpaid_order_binding_source") not in ODA_VIPPS_ORDER_BINDING_SOURCES):
            # The supplied order has been independently resolved, but do not
            # persist its binding until the complete read-only review passes.
            pending["unpaid_order_id"] = order_id
            pending["unpaid_order_binding_source"] = "oda_retry_available_page"
            defer_order_binding = True
        binding = require_order_binding(pending["order_change"]["binding"] if pending.get("order_change") else {
            "account_reference_digest": pending["browser_review"].get("account_reference_digest"),
            "receipt_address": pending["summary"]["delivery"]["address"],
        })
        switch = self._closed_payment_switch(pending)
        if (switch and child and child.get("status") != "awaiting_confirmation"
                and switch.get("source_confirmation_id") != child.get("confirmation_id")):
            # The earlier switch selected this attempt's method. Once this
            # attempt itself has failed, that selection does not constrain
            # recovery of its independently verified outcome.
            switch = None
        payment = checkout_payment_settings(checkout_payment, self.provider) if checkout_payment is not None else (switch["checkout_payment"] if switch else pending["checkout_payment"])
        if switch and payment != switch["checkout_payment"] and not _switch_payment:
            raise HouseholdError("This completed payment switch can prepare only its requested method; use switch_payment on the current review to change it")
        review = self.browser.review_payment_recovery(pending["cart"], order_id,
            payment=payment, expected_binding=binding, deadline=deadline,
            **self._recovery_browser_options(pending))
        if explicit_switch and review.get("payment_choice") != payment:
            raise HouseholdError("The selected card differs from the explicit payment switch")
        previous_review = current_child.get("browser_review") or {}
        if (explicit_switch and current_child.get("explicit_switch")
                and previous_review.get("payment_choice") == payment
                and (not previous_review.get("payment_display")
                     or review.get("payment_display") != previous_review["payment_display"])):
            # With no preferred suffix the merchant may select a different
            # default card while echoing exactly the same requested choice.
            raise HouseholdError("The displayed card changed since the previous switch review")
        if (review.get("order_id") != order_id
                or canonical(review.get("binding")) != canonical(binding)):
            raise HouseholdError("Recovery review differs from the exact order binding")
        if checkout_payment is None and not switch and review["payment_display"] != pending["browser_review"]["payment_display"]:
            raise HouseholdError("Recovery payment differs from the original reviewed method")
        expected_amounts = _oda_checkout_amounts_minor(pending["browser_review"]["amounts"], provider=self.provider)
        expected_breakdown = None
        if self.provider == "mathem" and not pending.get("order_change"):
            breakdown = pending["browser_review"].get("discount_breakdown")
            if not isinstance(breakdown, Mapping):
                raise HouseholdError("Recovery discount rows differ from the original review")
            expected_breakdown = {key: round(value * 100) if value is not None else None for key, value in breakdown.items()}
            delivery = expected_amounts["delivery_price"]
            current = review["amounts_minor"]
            slot = (pending["summary"].get("delivery") or {}).get("slot") or {}
            # Mathem's retry omits the gross delivery row and its full credit
            # for an explicitly free slot. No payable component changes.
            if (delivery is not None and delivery > 0
                    and expected_amounts["discounts"] == -delivery
                    and expected_breakdown == {"product_discount": None, "delivery_discount": -delivery}
                    and slot.get("price_kind") == "exact" and slot.get("price_ore") == 0
                    and current["delivery_price"] is None and current["discounts"] is None
                    and current.get("discount_breakdown") == {"product_discount": None, "delivery_discount": None}):
                expected_amounts.update(delivery_price=None, discounts=None)
                expected_breakdown = {"product_discount": None, "delivery_discount": None}
        if pending.get("order_change"):
            # The retry overview total is not the calculated payable shown by
            # the final button. Freeze it separately without inventing a fee.
            expected_amounts.pop("provider_total")
        review_amounts = review.get("amounts_minor")
        if self.provider == "oda":
            if (not isinstance(review_amounts, Mapping)
                    or set(review_amounts) != set(ODA_CHECKOUT_AMOUNT_KEYS)):
                raise HouseholdError("Recovery fees differ from the original reviewed amounts")
            for key, value in review_amounts.items():
                if key == "other_fees" and value is not None:
                    if (not isinstance(value, Mapping) or len(value) != 1
                            or any(not isinstance(label, str) or type(amount) is not int or amount < 0
                                   for label, amount in value.items())):
                        raise HouseholdError("Recovery fees differ from the original reviewed amounts")
                elif value is not None and type(value) is not int:
                    raise HouseholdError("Recovery fees differ from the original reviewed amounts")
                elif type(value) is int and ((key == "discounts" and value > 0)
                                             or (key != "discounts" and value < 0)):
                    raise HouseholdError("Recovery fees differ from the original reviewed amounts")
        if not isinstance(review_amounts, Mapping):
            raise HouseholdError("Recovery fees differ from the original reviewed amounts")
        observed_amounts = {key: review_amounts.get(key) for key in expected_amounts}
        if self.provider == "oda":
            # Oda can omit a free fee in the original review and show it as
            # zero on retry, or the inverse. Keep the actual review intact for
            # final dispatch.
            for key in ("delivery_price", "deposits", "bags"):
                values = (expected_amounts.get(key), observed_amounts.get(key))
                if any(value is not None and type(value) is not int for value in values):
                    raise HouseholdError("Recovery fees differ from the original reviewed amounts")
                if all(value is None or value == 0 for value in values):
                    expected_amounts[key] = observed_amounts[key] = None
        native_addition_charge = ((pending.get("vipps_request_context") or {}).get("provider_charge_minor")
                                  if pending.get("order_change") else None)
        if self.provider == "oda" and pending.get("order_change") and native_addition_charge is not None:
            # The original addition review omits fee rows. The exact retry
            # target can show them; freeze those native rows at final click.
            observed_amounts = {key: value for key, value in observed_amounts.items()
                                if expected_amounts.get(key) is not None}
            expected_amounts = {key: value for key, value in expected_amounts.items()
                                if value is not None}
        if observed_amounts != expected_amounts:
            raise HouseholdError("Recovery fees differ from the original reviewed amounts")
        if self.provider == "mathem" and not pending.get("order_change"):
            if expected_breakdown != review["amounts_minor"].get("discount_breakdown"):
                raise HouseholdError("Recovery discount rows differ from the original review")
        assessment = self._checkout_dietary(pending["summary"], deadline)
        previous = pending.get("recovery")
        carried_owner_no_request = bool(
            self.provider == "oda"
            and pending.get("unpaid_order_binding_source") in ODA_VIPPS_ORDER_BINDING_SOURCES
            and isinstance(previous, Mapping) and previous.get("order_id") == order_id
            and self._vipps_reported_unsent(previous, order_id)
        )
        child = {"confirmation_id": secrets.token_urlsafe(24),
                 "expires_at": (self._now() + timedelta(minutes=20)).isoformat(),
                 "status": "awaiting_confirmation", "order_id": order_id,
                 "browser_review": review, "dietary_assessment": assessment}
        if explicit_switch:
            child["explicit_switch"] = True
        if previous is None:
            child["restore_recovery"] = None
        elif previous.get("status") == "awaiting_confirmation":
            if "restore_recovery" in previous:
                child["restore_recovery"] = deepcopy(previous["restore_recovery"])
        else:
            # Keep one exact dispatched child. Older dispatches have their
            # own protected receipts; avoid recursively copying review chains.
            child["restore_recovery"] = {k:deepcopy(v) for k,v in previous.items() if k != "restore_recovery"}
        if same_order_probe:
            child["payment_action"] = "same_order_payment"
        source_attempt = previous if isinstance(previous, Mapping) else pending
        if (self.provider == "oda" and not pending.get("order_change")
                and checkout_payment_closed(pending)):
            inherited_source = (source_attempt.get("closed_source")
                                if source_attempt.get("status") == "awaiting_confirmation" else None)
            child["closed_source"] = deepcopy(inherited_source or {
                "confirmation_id": source_attempt["confirmation_id"],
                "status": source_attempt.get("status"), "order_id": order_id,
                "browser_review": {"payment_choice": deepcopy(
                    (source_attempt.get("browser_review") or {}).get("payment_choice")
                    or pending.get("checkout_payment"))},
                "authentication_context": deepcopy(source_attempt.get("authentication_context")),
                "vipps_request_context": deepcopy(source_attempt.get("vipps_request_context")),
                "vipps_expiry_gateway_digest": source_attempt.get("vipps_expiry_gateway_digest"),
                "payment_failure": deepcopy(source_attempt.get("payment_failure")),
                "payment_abort": deepcopy(source_attempt.get("payment_abort")),
            })
        if switch:
            child["payment_switch"] = {**deepcopy(switch), "checkout_payment": deepcopy(payment)}
        prior_vipps_request_status = previous.get("vipps_request_status") if isinstance(previous, Mapping) else None
        if (
            prior_vipps_request_status not in {"expired", "verifying", "not_sent"}
            and isinstance(previous, Mapping)
            and previous.get("status") == "awaiting_confirmation"
            and previous.get("order_id") == order_id
            and previous.get("prior_vipps_request_status") in {"expired", "verifying", "not_sent"}
            and previous.get("vipps_request_context") is None
            and previous.get("vipps_request_attempted_at") is None
            and previous.get("payment_requested_at") is None
            and previous.get("owner_vipps_approval_completed_at") is None
            and previous.get("payment_failure") is None
        ):
            prior_vipps_request_status = previous["prior_vipps_request_status"]
        if prior_vipps_request_status in {"expired", "verifying", "not_sent"}:
            child["prior_vipps_request_status"] = prior_vipps_request_status
        if (requested_order_id is not None or carried_owner_no_request
                or pending.get("vipps_request_status") == "not_sent"
                and pending.get("owner_reported_no_vipps_request_after_attempt_at")):
            child["owner_reported_no_vipps_request"] = True
            child["original_confirmation_id"] = pending["confirmation_id"]
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(stored_pending):
                raise HouseholdError("The pending checkout changed during recovery preparation")
            previous_switch = (previous or {}).get("payment_switch") or {}
            switched_previous = bool(previous and previous_switch.get("source_confirmation_id") == previous.get("confirmation_id")
                                     and (previous_switch.get("closure") or {}).get("status") == "closed")
            if previous and previous.get("status") != "awaiting_confirmation":
                # Preserve every dispatched attempt, including an unknown
                # result, before replacing the active same-order review.
                self._store_protected_result(state, previous["confirmation_id"], "checkout", {
                    "confirmed": False, "payment_failed": bool(previous.get("payment_failure")),
                    **({"payment_closed": True} if switched_previous else {}), "retry_allowed": False,
                    "confirmation_id": previous["confirmation_id"],
                    "original_confirmation_id": pending["confirmation_id"], "order_id": previous["order_id"],
                    "next": "This same-order payment attempt was superseded by a fresh merchant review. Its outcome remains recorded; use only the current confirmation.",
                }, target_id=previous["order_id"])
                state["protected_results"][previous["confirmation_id"]]["failed_attempt"] = deepcopy(previous)
            if defer_order_binding:
                state["pending_checkout"]["unpaid_order_id"] = order_id
                state["pending_checkout"]["unpaid_order_binding_source"] = "oda_retry_available_page"
            state["pending_checkout"]["recovery"] = child
        return self._recovery_prepared_view({**pending, "recovery": child})

    def _checkout_recovery_confirm(self, pending, deadline, request):
        confirmation_id = pending["recovery"]["confirmation_id"]
        with self._browser_operation(deadline):
            state = self.store.read()
            recovered = self._read_protected_result(state, confirmation_id, "checkout")
            if recovered:
                return recovered
            pending = deepcopy(state.get("pending_checkout"))
            if not pending or (pending.get("recovery") or {}).get("confirmation_id") != confirmation_id:
                raise HouseholdError("Recovery confirmation is no longer current")
            child = pending["recovery"]
            if child["status"] != "awaiting_confirmation":
                return self._checkout_reconcile_unlocked(deadline, child["confirmation_id"])
            authentication = self._checkout_authentication_wait(pending, deadline)
            if authentication and child.get("payment_action") != "same_order_payment":
                return authentication
            if confirmation_deadline_expired(child, self._now()):
                raise HouseholdError("Recovery confirmation expired; prepare recovery again for the original order")
            if self.store.read()["checkout_payment"] != pending.get("payment_preference", pending["checkout_payment"]):
                raise HouseholdError("Payment preference changed during recovery")
            assessment = self._checkout_dietary(pending["summary"], deadline)
            if assessment != child["dietary_assessment"]:
                if child.get("owner_reported_no_vipps_request") is True:
                    raise HouseholdError(
                        "Recovery dietary findings changed; prepare exact recovery again "
                        "with the owner's current no-request report"
                    )
                return {"confirmed": False, "reprepared": True, **self._checkout_recovery_prepare_unlocked(deadline, child["browser_review"]["payment_choice"])}
            recovery_summary = self._recovery_summary(pending, child["browser_review"], assessment)
            gate_pending = {**pending, "confirmation_id": child["confirmation_id"],
                            "dietary_assessment": assessment, "summary": recovery_summary}
            gate = self._dietary_checkout_gate(gate_pending, request)
            if gate:
                return {**gate, "confirmation_id": child["confirmation_id"],
                        "summary": recovery_summary}

            request_digest = self._recovery_dietary_request_digest(request)
            dispatch_claimed = False
            dispatched = None
            vipps_dispatched = None
            vipps_prepared = None

            def before_click():
                nonlocal dispatch_claimed, dispatched
                with self.store.locked() as state:
                    dispatched = self._recovery_dispatch_state_guard(
                        state, pending, child, request, request_digest, deadline, claim=True,
                    )
                dispatch_claimed = True

            def on_vipps_gateway(context):
                nonlocal vipps_prepared
                if not self._vipps_context_matches(context, pending, child["order_id"], child=True):
                    raise HouseholdError("Recovery Vipps gateway belongs to another reviewed payment")
                with self.store.locked() as state:
                    if (not dispatch_claimed or vipps_prepared is not None
                            or canonical(state.get("pending_checkout")) != canonical(dispatched)):
                        raise HouseholdError("Recovery changed before retaining its Vipps gateway")
                    current = state["pending_checkout"]["recovery"]
                    current["vipps_request_status"] = "prepared"
                    current["vipps_request_context"] = deepcopy(context)
                    vipps_prepared = deepcopy(state["pending_checkout"])

            def before_vipps_request(context):
                nonlocal vipps_dispatched
                if (not isinstance(context, Mapping)
                        or context.get("order_id") != child["order_id"]):
                    raise HouseholdError("Recovery Vipps handoff belongs to a different Oda order")
                with self.store.locked() as state:
                    if (not dispatch_claimed
                            or canonical(state.get("pending_checkout")) != canonical(vipps_prepared or dispatched)
                            or vipps_prepared and context != vipps_prepared["recovery"]["vipps_request_context"]):
                        raise HouseholdError("Recovery changed before the Vipps request")
                    current = state["pending_checkout"]["recovery"]
                    current["vipps_request_status"] = "dispatching"
                    current["vipps_request_attempted_at"] = self._now().isoformat()
                    current["vipps_request_context"] = deepcopy(context)
                    vipps_dispatched = deepcopy(state["pending_checkout"])

            if not self._recovery_old_request_allows_dispatch(pending, child):
                raise HouseholdError(
                    "The original Oda/Vipps request is not positively closed; do not retry payment"
                )
            target = self._checkout_recovery_target(pending, deadline)
            if target != child["order_id"]:
                raise HouseholdError("Recovery merchant target changed")
            with self.store.locked() as state:
                self._recovery_dispatch_state_guard(
                    state, pending, child, request, request_digest, deadline, claim=False,
                )
            self._guard_same_order_payment(pending, deadline, explicit_switch=child.get("explicit_switch") is True)
            try:
                submit_result = self.browser.submit_payment_recovery(
                    pending["cart"], child["browser_review"], before_click,
                    deadline=deadline,
                    before_vipps_request=(before_vipps_request if self.provider == "oda"
                                          and child["browser_review"]["payment_choice"]["method"] == "vipps" else None),
                    **({"on_vipps_gateway": on_vipps_gateway} if self.provider == "oda"
                       and child["browser_review"]["payment_choice"]["method"] == "vipps" else {}),
                    **self._recovery_browser_options(pending),
                )
                context = submit_result.get("authentication_context") if isinstance(submit_result, Mapping) else None
                unresolved = isinstance(submit_result, Mapping) and submit_result.get("authentication_unresolved") is True
                vipps_request_sent = (self.provider == "oda"
                                      and child["browser_review"]["payment_choice"]["method"] == "vipps"
                                      and isinstance(submit_result, Mapping)
                                      and submit_result.get("vipps_request_sent") is True)
                with self.store.locked() as state:
                    expected_dispatched = vipps_dispatched or vipps_prepared or dispatched
                    if not dispatch_claimed or canonical(state.get("pending_checkout")) != canonical(expected_dispatched):
                        raise HouseholdError("Recovery changed after its payment dispatch")
                    current = state["pending_checkout"]["recovery"]
                    if context:
                        current.pop("authentication_unresolved", None)
                        current["authentication_context"] = deepcopy(context)
                    if unresolved:
                        current["authentication_unresolved"] = True
                    if vipps_request_sent:
                        if vipps_dispatched is None:
                            raise HouseholdError("The Oda/Vipps request has no durable dispatch acknowledgement")
                        current["status"] = "awaiting_user_payment"
                        current["vipps_request_status"] = "sent"
                        current["payment_requested_at"] = self._now().isoformat()
            except CheckoutPreconditionError as exc:
                # Before the claim, no click-capable turn was dispatched. After
                # it, only the validated atomic clicked:false result proves that
                # the durable dispatch fence may be removed.
                if not dispatch_claimed or isinstance(exc, RecoveryClickNotDispatchedError):
                    with self.store.locked() as state:
                        current = state.get("pending_checkout")
                        expected = (vipps_dispatched or vipps_prepared or dispatched) if dispatch_claimed else pending
                        if canonical(current) == canonical(expected):
                            current.pop("recovery")
                if dispatch_claimed and not isinstance(exc, RecoveryClickNotDispatchedError):
                    exc.outcome_unknown = True
                raise
            except HouseholdError as exc:
                exc.outcome_unknown = dispatch_claimed
                raise
            if vipps_request_sent:
                return {
                    "confirmed": False,
                    "recovery": True,
                    "order_id": child["order_id"],
                    "confirmation_id": child["confirmation_id"],
                    "original_confirmation_id": pending["confirmation_id"],
                    "summary": recovery_summary,
                    "awaiting_user_payment": True,
                    "payment_method": "vipps",
                    "payment_request_sent": True,
                    "payment": self._payment_evidence("unpaid_order"),
                    "retry_allowed": False,
                    "next": "Approve this exact Oda recovery payment in Vipps, then reconcile this same confirmation. Do not submit again.",
                }
            return self._checkout_reconcile_unlocked(deadline, child["confirmation_id"])

    def _checkout_confirm(self, deadline: float | None = None, confirmation_id: str = "", *, request=None) -> dict[str, Any]:
        with self.store.locked() as state:
            review = state.get("pending_checkout") or {}
            if review.get("status") == "awaiting_confirmation" and review.get("confirmation_id") == confirmation_id:
                self._guard_retired_menu(state, review)
            if ((request or {}).get("weekly") and review.get("status") == "awaiting_confirmation"
                    and review.get("confirmation_id") == confirmation_id and not review.get("recovery")
                    and (not request.get("occurrence") or request["occurrence"] == review.get("occurrence"))
                    and self._review_buys_menu(review)):
                # Token-only retries must observe the weekly requirements as well.
                review["weekly"] = True
            pending = deepcopy(review)
            recovered = self._read_protected_result(state, confirmation_id, "checkout")
            self._check_checkout_occurrence(state, (request or {}).get("occurrence"), confirmation_id, recovered)
            current_payment = deepcopy(state["checkout_payment"])
        if recovered:
            return recovered
        if (request or {}).get("repeat_purchase_approved") and (
                not pending or pending.get("recovery") or pending.get("order_change")
                or not pending.get("summary", {}).get("retired_order_ids")):
            raise HouseholdError("This checkout does not have a reviewed repeat purchase")
        if pending and pending.get("recovery"):
            if confirmation_id == pending["recovery"]["confirmation_id"]:
                return self._checkout_recovery_confirm(pending, deadline, request)
            if confirmation_id == pending["confirmation_id"]:
                return self._checkout_reconcile(deadline, confirmation_id)
        if not pending or pending["status"] != "awaiting_confirmation":
            raise HouseholdError("no fresh checkout confirmation is pending")
        if not pending.get("order_change"):
            self._require_menu_provider(pending.get("menu"))
        if not pending.get('order_change') and self._checkout_menu_attribution(pending.get('menu'), pending.get('cart_plan')) == 'menu_bound':
            equipment_state = self.store.read()
            equipment_state['menu'] = pending['menu']
            issues = [i for i in assess_menu(equipment_state).get('issues', []) if i.get('code') == 'equipment_unavailable']
            if issues:
                return {'confirmed': False, 'status': 'needs_input', 'reason': 'equipment_unavailable', 'issues': issues}
        if confirmation_id != pending.get("confirmation_id"):
            raise HouseholdError("checkout confirmation does not match the prepared summary")
        weekly = bool(pending.get("weekly") or (request or {}).get("weekly"))
        if weekly and not self._review_buys_menu(pending):
            raise HouseholdError("This unsubmitted review is cart_only, not for the saved weekly menu; nothing was submitted. "
                                 "Prepare a weekly review to buy for the menu")
        if weekly and (problem := self._weekly_checkout_problem(review=pending)):
            return problem
        if pending.get("cart_only") and (problem := self._cart_only_checkout_problem(self.store.read())):
            return problem
        if current_payment != pending.get("payment_preference", pending.get("checkout_payment")):
            raise HouseholdError("payment preference changed or was not bound; prepare a new summary")
        instant = self._now()
        if confirmation_deadline_expired(pending, instant):
            if can_discard_expired_review(pending, instant):
                with self.store.locked() as state:
                    if canonical(state.get("pending_checkout")) == canonical(pending):
                        state["pending_checkout"] = None
            scope = " with cart_only=true" if pending.get("cart_only") else " with weekly=true" if weekly else ""
            raise HouseholdError(f"checkout confirmation expired; prepare a fresh review{scope} before confirming")
        if pending["summary"].get("retired_order_ids") and not (request or {}).get("repeat_purchase_approved"):
            return {"confirmed": False, "confirmation_required": True, "confirmation_id": confirmation_id,
                    "summary": deepcopy(pending["summary"]), "next": checkout_retirement.REPEAT_REVIEW}
        price_review = self._delivery_price_review(pending["summary"], pending.get("order_change"))
        if price_review is not None:
            if price_review != pending["summary"].get("delivery_change"):
                raise HouseholdError("Delivery price review changed or is missing; prepare a fresh review")
            if price_review["confirmation_required"] and not (request or {}).get("delivery_price_approved"):
                return {"confirmed": False, "confirmation_required": True, "confirmation_id": confirmation_id,
                        "summary": deepcopy(pending["summary"]),
                        "next": "The new full total exceeds the original and any authorized price limit. Obtain one approval of this exact window, difference and total, then confirm this ID with delivery_price_approved=true."}
        elif (request or {}).get("delivery_price_approved"):
            raise HouseholdError("Delivery price approval cannot authorize a different checkout operation")
        # No payment effect is possible here. Keep the original expiry and
        # require the same complete revalidation on the next explicit confirm.
        self._meny_preserve_before_navigation(state, deadline)
        reprepared = self._revalidate_checkout_delivery(pending, deadline=deadline)
        if reprepared is not None:
            return reprepared
        pending_change = pending.get("order_change") or {}
        arguments = {"confirm_order_code": pending_change.get("code")} if self.provider == "meny" else {}
        cart = self.provider_client.call("get_cart", arguments, deadline=deadline)
        expected_cart = cart_summary(pending["cart"])
        if canonical(cart_summary(cart)) != canonical(expected_cart):
            with self.store.locked() as state:
                if canonical(state.get("pending_checkout")) == canonical(pending):
                    state["pending_checkout"] = None
            raise HouseholdError("cart or delivery changed; show a new summary")
        current_dietary = self._checkout_dietary(cart_summary(cart), deadline)
        if canonical(current_dietary) != canonical(pending.get('dietary_assessment')):
            return {'confirmed': False, 'reprepared': True, **self._checkout_prepare(deadline,
                occurrence=pending.get('occurrence'), automatic_checkout=pending.get('automatic_checkout', False),
                scheduler_context=pending.get('scheduler_context'), delivery_reselections=pending.get('delivery_reselections', 0),
                payment_override=pending['checkout_payment'] if 'payment_preference' in pending else None,
                cart_only=bool(pending.get('cart_only')), weekly=weekly)}
        gate = self._dietary_checkout_gate(pending, request)
        if gate:
            return {**gate, 'confirmation_id': pending['confirmation_id'], 'summary': pending['summary']}
        with self.store.locked() as state:
            if canonical(state.get("order_change")) != canonical(pending.get("order_change")):
                raise HouseholdError("order change changed; show a new summary")
            if (pending.get("cart_plan") is not None or pending.get("independent_cart")) and canonical(state.get("cart_plan")) != canonical(pending.get("cart_plan")):
                raise HouseholdError("cart plan changed; show a new summary")
        dispatch_started = False
        submission_returned = False
        try:
            with self._browser_operation(deadline):
                retry_of = None
                if self.provider == "meny":
                    retry_of = self._meny_retry_check(pending, deadline, request)
                    if isinstance(retry_of, dict):
                        return retry_of
                with self.store.locked() as state:
                    current_pending = state.get("pending_checkout")
                    if weekly and (problem := self._weekly_checkout_problem(state, review=pending)):
                        return problem
                    if pending.get("cart_only") and (problem := self._cart_only_checkout_problem(state)):
                        return problem
                    if state.get("pending_cart_change"):
                        raise HouseholdError("reconcile_change before checkout")
                    if not current_pending or current_pending.get("status") != "awaiting_confirmation" or canonical(current_pending) != canonical(pending):
                        raise HouseholdError("no fresh checkout confirmation is pending")
                    self._guard_retired_menu(state, pending)
                    if canonical(state.get("order_change")) != canonical(pending.get("order_change")):
                        raise HouseholdError("order change changed; show a new summary")
                    if (pending.get("cart_plan") is not None or pending.get("independent_cart")) and canonical(state.get("cart_plan")) != canonical(pending.get("cart_plan")):
                        raise HouseholdError("cart plan changed; show a new summary")
                    if state["checkout_payment"] != pending.get("payment_preference", pending.get("checkout_payment")):
                        raise HouseholdError("payment preference changed or was not bound; prepare a new summary")
                    self._pending_scheduler_guard(state, pending)
                    mp.require_calendar_eligible(state, pending.get("menu") or {})
                    if state.get("pending_cancellation") is not None:
                        self._supersede_cancellation_review(state)
                    state["pending_checkout"]["status"] = "clicking"
                    if self.provider == "meny":
                        if retry_of:
                            attempt = state["protected_results"][retry_of]["meny_attempt"]
                            if attempt.get("replacement_id"):
                                raise HouseholdError("This MENY retry has already been used")
                            attempt["replacement_id"] = confirmation_id
                            state["pending_checkout"]["retry_of"] = pending["retry_of"] = retry_of
                        pending["dispatch_started_at"] = self._now().isoformat()
                        state["pending_checkout"]["dispatch_started_at"] = pending["dispatch_started_at"]
                    dispatch_started = True
                    if (self.provider in {"oda", "mathem"}
                            and (not pending_change.get("requested_delivery") or price_review["payable_ore"] > 0)
                            and (pending_change.get("requested_delivery") or pending["checkout_payment"]["method"] == "saved_card")):
                        # Persist before browser dispatch so a crash or lost
                        # first response cannot enable an overlapping payment.
                        state["pending_checkout"]["authentication_unresolved"] = True
                        pending["authentication_unresolved"] = True

                def before_click() -> None:
                    with self.store.locked() as locked:
                        try:
                            mp.require_calendar_eligible(locked, pending.get("menu") or {})
                        except HouseholdError as exc:
                            raise CheckoutPreconditionError(str(exc)) from exc
                    # MENY's provider client is this same locked browser tab;
                    # submit_checkout performs its own exact fresh review.
                    if self.provider in {"oda", "mathem"}:
                        if (self.managed_recovery and not pending_change
                                and not getattr(self.browser, "native_receipt_reconciliation", False)):
                            try:
                                recent = self.provider_client.call(
                                    "get_orders", {"page": 1, "size": 20}, deadline=deadline)
                                recent = complete_history(self.provider_client, recent, deadline)
                                if retail_evidence.listed_ids(recent) - retail_evidence.listed_ids(pending["orders_before"]):
                                    raise HouseholdError("another order appeared after preparation")
                            except HouseholdError as exc:
                                raise CheckoutPreconditionError(
                                    "Order history changed or is incomplete. Review the orders before a fresh checkout."
                                ) from exc
                        fresh = self.provider_client.call("get_cart", {}, deadline=deadline)
                        expected = cart_summary(pending["cart"])
                        if canonical(cart_summary(fresh)) != canonical(expected):
                            raise CheckoutPreconditionError("cart or delivery changed before the final click")
                        try:
                            if not (self.provider in {"oda", "mathem"} and pending_change and not pending_change.get("requested_delivery")):
                                self._unchanged_delivery_binding(
                                    pending["summary"]["delivery"],
                                    occurrence=str(pending.get("occurrence") or "") or None,
                                    deadline=deadline,
                                )
                        except HouseholdError as exc:
                            raise CheckoutPreconditionError(
                                f"delivery changed again before the final click: {exc}"
                            ) from exc
                    problem = self._scheduled_checkout_problem(
                        pending["summary"], str(pending.get("occurrence") or "") or None,
                        automatic=pending.get("automatic_checkout", bool(pending.get("occurrence"))),
                    )
                    if problem is not None:
                        raise CheckoutPreconditionError(
                            f"scheduled checkout stopped before the final click: {problem}"
                        )
                    if pending_change:
                        with self.store.locked() as state:
                            if canonical(state.get("order_change")) != canonical(pending_change):
                                raise CheckoutPreconditionError("order change changed before the final click")
                        if self.provider in {"oda", "mathem"}:
                            fresh_target = self._orders({"action": "get", "order_id": pending_change["order_id"], "_deadline": deadline})
                            if canonical(fresh_target) != canonical(pending_change["before"]):
                                raise CheckoutPreconditionError("the target order changed before the final click")
                    from dietary_assessment import digest
                    with self.store.locked() as state:
                        if weekly and (problem := self._weekly_checkout_problem(state, review=pending)):
                            raise CheckoutPreconditionError(problem["next"])
                        if pending.get("cart_only") and (problem := self._cart_only_checkout_problem(state)):
                            raise CheckoutPreconditionError(problem["next"])
                        if pending.get('dietary_assessment') and digest({'diet': state['profile']['diet'], 'equipment': state['profile']['meals'].get('equipment', [])}) != pending['dietary_assessment']['profile_digest']:
                            raise CheckoutPreconditionError('dietary rules changed before dispatch; prepare a new summary')
                        try:
                            self._guard_retired_menu(state, pending)
                            self._pending_scheduler_guard(state, pending)
                        except HouseholdError as exc:
                            raise CheckoutPreconditionError(str(exc)) from exc
                        if (pending.get("cart_plan") is not None or pending.get("independent_cart")) and canonical(state.get("cart_plan")) != canonical(pending.get("cart_plan")):
                            raise CheckoutPreconditionError("cart plan changed before the final click")
                        if state["checkout_payment"] != pending.get("payment_preference", pending.get("checkout_payment")):
                            raise CheckoutPreconditionError("payment preference changed before dispatch; prepare a new summary")
                        current_pending = state.get("pending_checkout")
                        expected = {**pending, "status": "clicking"}
                        if not current_pending or canonical(current_pending) != canonical(expected):
                            raise CheckoutPreconditionError("checkout confirmation changed before the final click")
                    if not pending_change:
                        self._require_menu_provider(pending.get("menu"))
                    if confirmation_deadline_expired(pending, self._now()):
                        raise CheckoutPreconditionError("checkout confirmation expired before the final click")

                vipps_dispatched = None
                vipps_prepared = None

                def on_vipps_gateway(context) -> None:
                    nonlocal vipps_prepared
                    if not self._vipps_context_matches(context, pending,
                            pending_change.get("order_id") if pending_change else None):
                        raise HouseholdError("The Oda/Vipps gateway differs from the reviewed payment")
                    with self.store.locked() as state:
                        current = state.get("pending_checkout")
                        if vipps_prepared is not None or canonical(current) != canonical({**pending, "status": "clicking"}):
                            raise HouseholdError("Checkout changed before retaining its Vipps gateway")
                        if "pay_response_order_id" in context:
                            if not self.managed_recovery:
                                raise HouseholdError("This checkout cannot retain the Oda order identity")
                            require_checkout_evidence_reader(state)
                        current["vipps_request_status"] = "prepared"
                        current["vipps_request_context"] = deepcopy(context)
                        vipps_prepared = deepcopy(current)
                    # Preserve even a contradiction before stopping the mobile request.
                    captured = retail_evidence.pay_order_id(vipps_prepared)
                    if captured and (captured in retail_evidence.prior_ids(state, pending)
                                     or captured in retail_evidence.listed_ids(
                                         pending["orders_before"], require_complete=False)):
                        raise HouseholdError("Oda returned an order already known before checkout")

                def before_vipps_request(context) -> None:
                    nonlocal vipps_dispatched
                    if not self._vipps_context_matches(context, pending,
                            pending_change.get("order_id") if pending_change else None):
                        raise HouseholdError("The Oda payment handoff does not match the reviewed order and payable amount")
                    with self.store.locked() as state:
                        current = state.get("pending_checkout")
                        expected = vipps_prepared or {**pending, "status": "clicking"}
                        if (not current or canonical(current) != canonical(expected)
                                or "pay_response_order_id" in context and vipps_prepared is None
                                or vipps_prepared and context != vipps_prepared["vipps_request_context"]):
                            raise HouseholdError("checkout changed before the Oda/Vipps request")
                        # The exact reviewed cart, one controlled Oda click and
                        # same-tab hosted page bind this attempt.
                        # Do not wait on Oda history. A captured order constrains
                        # reconciliation but says nothing about payment status.
                        current["vipps_request_status"] = "dispatching"
                        current["vipps_request_context"] = deepcopy(context)
                        current["vipps_request_attempted_at"] = self._now().isoformat()
                        if (self.managed_recovery and self.provider == "oda" and not pending_change
                                and not any(current.get(key) for key in (
                                    "weekly", "automatic_checkout", "occurrence", "scheduler_context"))
                                and not context.get("pay_response_order_id")):
                            # Only this checkpoint can establish that candidate
                            # recording preceded the original mobile request.
                            require_unattributed_closure_reader(state)
                            current["closure_history"] = {"seen": [], "incomplete": False}
                        vipps_dispatched = deepcopy(current)

                if self.provider == "meny":
                    try:
                        # The native submit can use this final slot observation
                        # under the same browser operation, then independently
                        # verify the delivery window and total on the pay page.
                        current_delivery = self._unchanged_delivery_binding(
                            pending["summary"]["delivery"],
                            occurrence=str(pending.get("occurrence") or "") or None,
                            deadline=deadline,
                        )
                    except HouseholdError as exc:
                        raise CheckoutPreconditionError(
                            f"delivery changed again before the final provider action: {exc}"
                        ) from exc

                if pending_change.get("requested_delivery") and self.provider in {"oda", "mathem"}:
                    change = pending["order_change"]
                    submit_result = self.browser.submit_delivery_change(
                        change["order_id"],
                        change["before"]["order"],
                        change["requested_delivery"],
                        pending["browser_review"],
                        before_click,
                        deadline=deadline,
                    )
                elif pending.get("order_change") and self.provider in {"oda", "mathem"}:
                    change = pending["order_change"]
                    submit_result = self.browser.submit_order_change(
                        cart,
                        change["order_id"],
                        change["before"]["order"],
                        pending["browser_review"],
                        before_click,
                        deadline=deadline,
                        **({"before_vipps_request": before_vipps_request, "on_vipps_gateway": on_vipps_gateway}
                           if self.provider == "oda" and pending["checkout_payment"]["method"] == "vipps" else {}),
                    )
                else:
                    submit_result = self.browser.submit_checkout(
                        cart,
                        pending["browser_review"],
                        before_click,
                        order_change=pending_change or None,
                        selected_slot=current_delivery["selected"],
                        deadline=deadline,
                    ) if self.provider == "meny" else self.browser.submit_checkout(
                        cart,
                        pending["browser_review"],
                        before_click,
                        deadline=deadline,
                        **({"before_vipps_request": before_vipps_request, "on_vipps_gateway": on_vipps_gateway}
                           if pending["checkout_payment"]["method"] == "vipps" else {}),
                    )
                submission_returned = True
                if self.provider == "meny" and isinstance(submit_result, Mapping) and submit_result.get("awaiting_user_payment") is True:
                    requested_at = self._now()
                    with self.store.locked() as state:
                        current_pending = state.get("pending_checkout")
                        if not current_pending or current_pending.get("status") != "clicking" or current_pending.get("browser_review") != pending.get("browser_review"):
                            raise HouseholdError("checkout state changed after the Vipps request")
                        state["pending_checkout"]["status"] = "awaiting_user_payment"
                        state["pending_checkout"]["payment_requested_at"] = requested_at.isoformat()
                        state["pending_checkout"]["payment_expires_at"] = (requested_at + MENY_VIPPS_EXPIRY_BUFFER).isoformat()
                    return {
                        "confirmed": False,
                        "awaiting_user_payment": True,
                        "payment": "vipps",
                        "retry_allowed": False,
                        "next": "Approve this exact MENY payment in Vipps, then call checkout reconcile. Do not submit again.",
                    }
                if (self.provider == "oda" and pending["checkout_payment"]["method"] == "vipps"
                        and isinstance(submit_result, Mapping) and submit_result.get("vipps_request_sent") is True):
                    requested_at = self._now()
                    with self.store.locked() as state:
                        current_pending = state.get("pending_checkout")
                        if (not current_pending or vipps_dispatched is None
                                or canonical(current_pending) != canonical(vipps_dispatched)):
                            raise HouseholdError("checkout state changed after the Oda/Vipps request")
                        state["pending_checkout"]["status"] = "awaiting_user_payment"
                        state["pending_checkout"]["vipps_request_status"] = "sent"
                        state["pending_checkout"]["payment_requested_at"] = requested_at.isoformat()
                    return {
                        "confirmed": False,
                        "confirmation_id": pending["confirmation_id"],
                        "summary": self._addition_payment_summary(pending, vipps_dispatched),
                        "awaiting_user_payment": True,
                        "payment_method": "vipps",
                        "payment_request_sent": True,
                        "payment": self._payment_evidence(),
                        "retry_allowed": False,
                        "next": "Approve this exact Oda payment in Vipps, then call checkout reconcile. Do not submit again.",
                    }
                evidence = {}
                if self.provider in {"oda", "mathem"} and isinstance(submit_result, Mapping):
                    if submit_result.get("authentication_context"):
                        evidence["authentication_context"] = deepcopy(submit_result["authentication_context"])
                    if submit_result.get("authentication_unresolved") is True:
                        evidence["authentication_unresolved"] = True
                    if (submit_result.get("payment_failed") is True and self.provider == "mathem"
                            and (not pending_change or (not pending_change.get("requested_delivery")
                                 and submit_result.get("order_id") == pending_change["order_id"]))):
                        evidence["payment_failure"] = {key: submit_result[key] for key in
                            (("payment_failed", "order_id", "order_change_id") if pending_change else ("payment_failed", "order_id"))}
                if evidence or pending.get("authentication_unresolved"):
                    with self.store.locked() as state:
                        expected_dispatched = vipps_dispatched or vipps_prepared or {**pending, "status": "clicking"}
                        if canonical(state.get("pending_checkout")) != canonical(expected_dispatched):
                            raise HouseholdError("Checkout changed after the original payment dispatch")
                        if evidence.get("authentication_context") or evidence.get("payment_failure"):
                            state["pending_checkout"].pop("authentication_unresolved", None)
                        state["pending_checkout"].update(evidence)
                return self._checkout_reconcile_unlocked(deadline)
        except CheckoutPreconditionError as exc:
            if submission_returned:
                exc.outcome_unknown = True
                raise
            with self.store.locked() as state:
                current = state.get("pending_checkout")
                if canonical(current) == canonical({**pending, "status": "clicking"}):
                    self._meny_unlink_undispatched(state, current)
                    self._store_protected_result(state, confirmation_id, "checkout", {
                        "confirmation_id": confirmation_id, "confirmed": False,
                        "status": "not_dispatched", "retry_allowed": False,
                        "next": "Prepare a fresh checkout. For standing authorization, use a new intent key.",
                    })
                    state["pending_checkout"] = None
            raise
        except HouseholdError as exc:
            if dispatch_started:
                exc.outcome_unknown = True
            try:
                with self.store.locked() as state:
                    current = state.get("pending_checkout")
                    if current and current.get("confirmation_id") == confirmation_id and current.get("status") == "clicking":
                        exc.outcome_unknown = True
                        current["status"] = "uncertain"
            except (HouseholdError, OSError):
                if not dispatch_started:
                    raise
                # The local callback already established possible dispatch.
                # A failed journal reread cannot reverse that fact.
                raise exc
            raise

    def _purchase_delivery(self, state, order_id):
        if state.get("order_snapshot_providers", {}).get(order_id) != self.provider:
            return None
        snapshot = state.get("order_snapshots", {}).get(order_id)
        if not isinstance(snapshot, Mapping):
            return None
        if snapshot.get("calendar_status"):
            return {"provider": self.provider, "order_id": order_id, "status": "needs_input",
                "reason": snapshot["calendar_status"], "menu_ref": self._cart_menu_ref(snapshot),
                "next": "The purchase is confirmed. Meal history changed or the start-date review is unavailable; retain the order and ask how to schedule the remaining meals. No recipe email was queued. Never purchase again to fix the calendar."}
        job = next((j for j in state["email_jobs"] if j.get("provider") == self.provider
                    and j.get("order_id") == order_id and j.get("trigger") == "after_purchase"), None)
        from delivery_operations import legacy_held
        email = None
        guidance = ["No further checkout is needed."]
        if job:
            status = job["status"]
            if status in {"claimed", "sending", "uncertain"}:
                email = {"action": "reconcile_order", "status": status}
                guidance.append("Use email_sender reconcile_order for the original recipe email attempt; never resend an uncertain delivery. If its executor receipt is missing, inspect email status rather than start another send.")
            elif status == "pending" and not legacy_held(state, job):
                email = {"action": "send_order", "status": status}
                guidance.append("Use email_sender send_order to complete this existing authorized recipe email job, preserving the original order and sender binding.")
            else:
                email = {"action": "status", "status": status, "held": legacy_held(state, job)}
                guidance.append("Recipe email is already settled or held. Report its actual status; do not send again or release held work without an explicit instruction.")
        else:
            guidance.append("No after-purchase email job is queued. Do not infer a send request from channel availability; offer recipes only when useful to the conversation.")
        guidance.append("For explicitly requested native chat or PDF delivery, use recipe_delivery with this provider/order, stable request_id, actual authorized destination and verified capabilities. Enabled chat alone is not a sending request.")
        return {"provider": self.provider, "order_id": order_id,
                "menu_ref": self._cart_menu_ref(snapshot), "email": email,
                "chat_enabled": state["recipe_delivery"]["preferences"]["chat"]["enabled"],
                "request_id": "purchase-" + hashlib.sha256(f"{self.provider}:{order_id}".encode()).hexdigest()[:24],
                "next": " ".join(guidance)}

    def _record_order_snapshot(self, state: dict[str, Any], pending: Mapping[str, Any], order_id: str) -> None:
        order_id = safe_order_id(order_id)
        occurrence = pending.get("occurrence")
        if occurrence:
            record = state.setdefault("occurrences", {}).get(occurrence)
            context = pending.get("scheduler_context")
            if isinstance(record, dict) and (not context or record.get("attempt_id") == context["attempt_id"]):
                record["status"] = "completed"
                record["order_id"] = order_id
                record["confirmation_id"] = pending["confirmation_id"]
                record["completed_at"] = self._now().isoformat()
        if pending.get("order_change"):
            return
        plan = pending.get('cart_plan') or {}
        purchased, _ = self._cart_lines(pending.get('summary') or {})
        for item in plan.get('recurring_items', []):
            product_id = str(item['product_id'])
            required = plan.get('required_quantities', {}).get(product_id, item['quantity'])
            if purchased.get(product_id, 0) >= required and item['fulfillment_key'] not in state.setdefault('recurring_fulfilled', {}):
                state['recurring_fulfilled'][item['fulfillment_key']] = {'order_id': order_id, 'provider': self.provider, 'recorded_at': self._now().isoformat()}
                original_id = str(item.get('original_product_id') or item['product_id'])
                for recurring in state.get('recurring_items', []):
                    if (str(recurring.get('product_id')) == original_id and recurring.get('schedule') == item.get('schedule')
                            and (recurring.get('schedule') or {}).get('unit') == 'days'):
                        fulfilled_on = self._household_today(state).isoformat()
                        recurring['last_fulfilled_on'] = fulfilled_on
                        state['recurring_fulfilled'][item['fulfillment_key']].update(
                            original_product_id=original_id, schedule=deepcopy(item['schedule']), fulfilled_on=fulfilled_on)
        attribution = pending.get("summary", {}).get("menu_attribution") or self._checkout_menu_attribution(
            pending.get("menu"), pending.get("cart_plan"))
        if attribution != "menu_bound":
            if pending.get("independent_cart") and canonical(state.get("cart_plan")) == canonical(pending.get("cart_plan")):
                state["cart_plan"] = None
            return
        if isinstance(pending.get("cart_plan"), Mapping) and canonical(state.get("cart_plan")) == canonical(pending.get("cart_plan")):
            state["cart_plan"] = None
        snapshot = deepcopy(pending.get("menu"))
        if not isinstance(snapshot, dict):
            return
        previous_order_id = snapshot.get("order_id")
        if previous_order_id and previous_order_id != order_id:
            return
        existing = state.get("order_snapshots", {}).get(order_id)
        if isinstance(existing, Mapping):
            return
        source_ref = mp.menu_ref(snapshot)
        if mp.relative(snapshot):
            reviewed = pending.get("summary", {}).get("menu_schedule") or {}
            try:
                if reviewed.get("source_menu_ref") != source_ref:
                    raise HouseholdError("relative start review is unavailable")
                mp.require_calendar_eligible(state, snapshot)
                bound = mp.bind_calendar(snapshot, reviewed["first_meal_date"], reviewed["delivery"], timezone_name=reviewed["timezone"])
                if mp.menu_ref(bound) != reviewed.get("bound_menu_ref"):
                    raise HouseholdError("relative calendar review changed")
                history = state["menu_planning"]["history"]
                history.setdefault(mp.lock_key(snapshot), deepcopy(snapshot))
                state["menu_planning"]["locks"][mp.lock_key(bound)] = [slot_id for slot_id in state["menu_planning"]["locks"].get(mp.lock_key(snapshot), []) if slot_id in {s["slot_id"] for s in bound["slots"]}]
                snapshot = bound
            except (HouseholdError, KeyError, TypeError, ValueError, OverflowError):
                # Merchant success must remain recorded even if legacy calendar
                # evidence is incomplete. Never repeat the purchase to fix dates.
                snapshot["calendar_status"] = "needs_start_date_review"
        snapshot["phase"] = "ordered"
        delivery = pending.get("summary", {}).get("delivery") or {}
        delivery_date = delivery.get("date")
        if isinstance(delivery.get("slot"), Mapping):
            delivery_date = self._delivery_slot_date(delivery["slot"])
        if isinstance(delivery_date, str) and not snapshot.get("calendar_binding"):
            snapshot["delivery_date"] = delivery_date
        if snapshot.get("calendar_status"):
            from service_common import menu_digest
            state["menu_planning"]["history"].setdefault(mp.lock_key(pending["menu"]), deepcopy(pending["menu"]))
            snapshot["revision"] += 1
            snapshot["digest"] = menu_digest(snapshot)
            state["menu_planning"]["locks"][mp.lock_key(snapshot)] = deepcopy(
                state["menu_planning"]["locks"].get(mp.lock_key(pending["menu"]), []))
        snapshot["order_id"] = order_id
        first_confirmation = order_id not in state.get("order_snapshots", {})
        state.setdefault("order_snapshots", {})[order_id] = snapshot
        state.setdefault("order_snapshot_times", {})[order_id] = self._now().isoformat()
        state.setdefault("order_snapshot_providers", {})[order_id] = self.provider
        menu_id = snapshot.get("menu_id")
        usage = state.setdefault("recipe_usage", {}).get(menu_id)
        if isinstance(usage, dict):
            usage["status"] = "ordered"
            usage["ordered_slot_ids"] = [s["slot_id"] for s in snapshot.get("slots", []) if s["slot_id"] not in snapshot.get("historical_slot_ids", [])]
            usage["order_id"] = order_id
            usage["updated_at"] = self._now().isoformat()
        if snapshot.get("calendar_binding"):
            by_owner = {}
            for slot in snapshot["slots"]:
                owner = snapshot.get("slot_owners", {}).get(slot["slot_id"], menu_id)
                by_owner.setdefault(owner, {})[slot["slot_id"]] = slot
            for owner, bound_slots in by_owner.items():
                record = state["recipe_usage"].get(owner)
                if not isinstance(record, dict):
                    continue
                record["slots"] = [deepcopy(bound_slots.get(s["slot_id"], s)) for s in record.get("slots", [])]
                record["week"] = date.fromisoformat(min(s["date"] for s in bound_slots.values())).strftime("%G-W%V")
        current = state.get("menu")
        if isinstance(current, Mapping) and current.get("menu_id") == snapshot.get("menu_id") and mp.menu_ref(current) == source_ref:
            state["menu"] = deepcopy(snapshot)
        if first_confirmation and not snapshot.get("calendar_status"):
            self._enqueue_purchase_email(state, snapshot, order_id)
        OrderOperations._prune_order_snapshots(state, keep_order_id=order_id)

    def _checkout_authentication_wait(self, pending, deadline):
        if self.provider not in {"oda", "mathem"}:
            return {}
        child = pending.get("recovery")
        attempt = child if child and child.get("status") != "awaiting_confirmation" else pending
        context = attempt.get("authentication_context")
        if attempt.get("payment_failure"):
            return {}
        if ((attempt.get("payment_abort") or {}).get("closure") or {}).get("status") == "closed" and checkout_payment_closed(pending):
            return {}
        if not context and attempt.get("authentication_unresolved") is not True:
            return {}
        observed = self.browser.checkout_payment_authentication(context, deadline=deadline) if context else None
        change = pending.get("order_change") or {}
        if (not observed and context and not change.get("requested_delivery")
                and hasattr(self.browser, "checkout_payment_failure")):
            failure = self.browser.checkout_payment_failure(context, deadline=deadline,
                **({"expected_order_id": change["order_id"]} if change else {}))
            if failure:
                if attempt is child:
                    target = (self._closed_payment_switch(pending) or {}).get("target") or {}
                    expected_change = target.get("order_change_id") or (pending.get("payment_failure") or {}).get("order_change_id")
                    if (failure.get("order_id") != child["order_id"]
                            or self.provider == "mathem" and failure != pending.get("payment_failure")
                            or self.provider == "oda" and failure.get("order_change_id") != (expected_change if change else None)):
                        raise HouseholdError("Recovery bank verification resolved to another merchant change")
                candidate = {**pending, "payment_failure": failure} if change and attempt is pending else pending
                if (self.provider == "oda" and not change
                        and pending.get("unpaid_order_id") == failure["order_id"]
                        and not pending.get("automatic_checkout")):
                    # This is observation of a terminal native payment, not a
                    # request to dispatch a retry. The retry page may disappear
                    # after 3D Secure closes, while the frozen order remains.
                    self._exact_checkout_order_for_cancellation(candidate, failure["order_id"], deadline)
                elif failure["order_id"] != self._checkout_recovery_target(candidate, deadline):
                    raise HouseholdError("The original bank verification resolved to another merchant order")
                with self.store.locked() as state:
                    if canonical(state.get("pending_checkout")) != canonical(pending):
                        raise HouseholdError("The pending checkout changed while resolving bank verification")
                    current = state["pending_checkout"]["recovery"] if attempt is child else state["pending_checkout"]
                    current["payment_failure"] = deepcopy(failure)
                    current.pop("authentication_unresolved", None)
                    attempt["payment_failure"] = deepcopy(failure)
                    attempt.pop("authentication_unresolved", None)
                return {}
        observed = observed or {}
        active = observed.get("active") is True
        challenge = active and observed.get("challenge") is True
        recovery = attempt is child
        summary = (self._recovery_summary(pending, child["browser_review"], child["dietary_assessment"])
                   if recovery else deepcopy(pending["summary"]))
        method = (child["browser_review"]["payment_choice"]["method"] if recovery else
                  (pending.get("browser_review", {}).get("payment_choice") or {"method": "saved_card"})["method"]
                  if pending.get("order_change") else pending["checkout_payment"]["method"])
        return {
            "confirmed": False, "confirmation_id": attempt["confirmation_id"],
            **({"original_confirmation_id": pending["confirmation_id"]} if recovery else {}),
            "summary": summary, "payment_method": method, "retry_allowed": False,
            "recovery_preparation_available": False, "payment_followup_required": True,
            "awaiting_user_payment": challenge, "authentication_required": challenge,
            "authentication_status": "challenge" if challenge else "awaiting_outcome" if active else "unavailable",
            "bank_app_choice_attempted": attempt.get("bank_app_choice_attempted") is True,
            **({"authentication_mode": "bank_ui"} if challenge else {}),
            "next": (
                ("Use authenticate with this confirmation to select a supported bank-app method if the payment page asks for one. "
                 if not attempt.get("bank_app_choice_attempted") else "")
                + "Complete the matching payment approval in your bank's own app or payment page, then reconcile this same confirmation. "
                "Do not send a BankID password to the assistant. Keep the existing payment page open and do not submit again."
                if challenge else
                "The original bank verification has no confirmed outcome. Preserve its payment page and reconcile this same confirmation; do not submit again."
                if active else
                "The original bank verification can no longer be observed. Its outcome remains unknown. Reconcile this same confirmation; do not start another payment."
            ),
        }

    def _checkout_authenticate(self, deadline, confirmation_id):
        if self.provider not in {"oda", "mathem"} or not confirmation_id:
            raise HouseholdError("Bank-app authentication requires the original Oda or Mathem confirmation")
        with self._browser_operation(deadline):
            result = self._checkout_reconcile_unlocked(deadline, confirmation_id)
            if result.get("authentication_required") is not True:
                return result
            pending = deepcopy(self.store.read().get("pending_checkout"))
            child = pending.get("recovery")
            attempt = child if child and child.get("status") != "awaiting_confirmation" else pending
            if attempt["confirmation_id"] != confirmation_id:
                raise HouseholdError("Use the current payment authentication confirmation")
            if attempt.get("payment_failure") or attempt.get("bank_app_choice_attempted"):
                return result
            context = attempt.get("authentication_context")
            if not context:
                return result

            def before_choice():
                with self.store.locked() as state:
                    if canonical(state.get("pending_checkout")) != canonical(pending):
                        raise HouseholdError("The pending payment changed before selecting its bank app")
                    current = state["pending_checkout"]["recovery"] if attempt is child else state["pending_checkout"]
                    current["bank_app_choice_attempted"] = True

            choice = self.browser.choose_checkout_bank_app(context, before_choice, deadline=deadline)
            return {**self._checkout_reconcile_unlocked(deadline, confirmation_id),
                    "bank_app_method_chosen": choice.get("chosen") is True}

    def _finalize_confirmed_checkout(self, state, pending, order_id, tracking_status, *,
                                     recovery_dispatched=False, owner_payment_completed=False,
                                     merchant_evidence=None):
        """Commit shared attribution and terminal journals after transport proof."""
        state["pending_checkout"] = None
        self._record_order_snapshot(state, pending, order_id)
        # A confirmed recurring occurrence releases its own fulfillment key.
        # Only an approved full-basket match can clear the basket warning.
        reviewed = pending["summary"].get("retired_order_ids", [])
        exact_repeats = [prior for prior in checkout_retirement.matching_retired_orders(state, pending["summary"])
                         if prior in reviewed] if reviewed else []
        terminal = {
            "confirmed": True, "order_id": order_id, "tracking_status": tracking_status,
            "recipe_delivery": self._purchase_delivery(state, order_id),
            **({"repeat_of_retired_order_ids": exact_repeats} if exact_repeats else {}),
            "retry_allowed": False, "confirmation_id": (pending["recovery"] if recovery_dispatched else pending)["confirmation_id"],
            **({"original_confirmation_id": pending["confirmation_id"]} if recovery_dispatched else {}),
            "payment": self._payment_evidence(tracking_status),
            **({"owner_payment_completed": True} if owner_payment_completed else {}),
            "menu_shortfall": deepcopy(pending["summary"].get("menu_shortfall", [])),
            "menu_attribution": pending["summary"].get("menu_attribution") or self._checkout_menu_attribution(
                pending.get("menu"), pending.get("cart_plan")),
            **({"menu_coverage": pending["summary"]["menu_coverage"]} if "menu_coverage" in pending["summary"] else {}),
        }
        if merchant_evidence is not None:
            terminal["merchant_evidence"] = deepcopy(merchant_evidence)
            terminal["payment"] = {**terminal["payment"], "source": "native_order_detail",
                                   "provider_status": merchant_evidence["payment_status"]}
        self._store_protected_result(state, pending["confirmation_id"], "checkout", terminal,
            target_id=order_id, intent_signature=checkout_intent_signature(pending["summary"]))
        if pending.get("recovery"):
            self._store_protected_result(state, pending["recovery"]["confirmation_id"], "checkout", terminal,
                target_id=order_id, intent_signature=checkout_intent_signature(pending["summary"]))
        return terminal

    @staticmethod
    def _meny_order_ids(history):
        rows = history.get("orders") if isinstance(history, Mapping) else None
        if not isinstance(rows, list):
            raise HouseholdError("MENY order history is incomplete")
        ids = set()
        for row in rows:
            if not isinstance(row, Mapping):
                raise HouseholdError("MENY order history is incomplete")
            identity = safe_order_id(str(row.get("orderNumber") or row.get("order_number") or row.get("id") or ""))
            require_provider_identity(row, identity)
            ids.add(identity)
        return ids

    @staticmethod
    def _meny_released_result(token):
        return {"confirmed": False, "confirmation_id": token, "retry_allowed": False,
                "fresh_review_required": True, "payment_outcome": "unknown",
                "next": "This confirmation is closed. Recheck MENY orders and use a fresh review for any authorized replacement."}

    def _meny_release_review(self, state, pending, decision):
        """Retire the old request key, keeping enough evidence for a later order read."""
        token = pending["confirmation_id"]
        summary = pending["summary"]
        result = self._meny_released_result(token)
        attempt = {
            "decision": decision, "dispatch_started_at": pending.get("dispatch_started_at"),
            "interactive": self.managed_recovery and not any(pending.get(key) for key in
                ("occurrence", "automatic_checkout", "scheduler_context", "order_change", "recovery")),
            "menu_ref": deepcopy(pending.get("menu_ref")) if summary.get("menu_attribution") == "menu_bound" else None,
            "payment_expires_at": pending.get("payment_expires_at"),
            "before_ids": sorted(self._meny_order_ids(pending["orders_before"])),
            "summary": {key: deepcopy(summary.get(key)) for key in ("order_lines", "count", "total", "payment")},
            "delivery_display": (summary.get("delivery") or {}).get("display"),
            "delivery_date": self._meny_delivery_day(summary),
            "retry_offered_at": pending.get("meny_retry_offered_at"),
        }
        self._store_protected_result(state, token, "checkout", result,
                                     intent_signature=checkout_intent_signature(summary))
        state["protected_results"][token]["meny_attempt"] = attempt

    def _meny_checking_orders(self, pending, order_ids):
        """Retain unchecked IDs before navigation, without attributing a purchase."""
        if pending.get("meny_checking_order_ids", []) == sorted(order_ids):
            return pending
        updated = dict(pending)
        if order_ids:
            updated["meny_checking_order_ids"] = sorted(order_ids)
        else:
            updated.pop("meny_checking_order_ids", None)
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("MENY checkout changed while checking possible orders")
            if order_ids and self.managed_recovery:
                require_managed_recovery_reader(state)
            state["pending_checkout"] = updated
        return updated

    @staticmethod
    def _meny_delivery_day(summary):
        delivery = summary.get("delivery") or {}
        return delivery.get("date") or str((delivery.get("slot") or {}).get("start_at") or "")[:10]

    @staticmethod
    def _meny_unlink_undispatched(state, pending):
        if pending.get("retry_of"):
            attempt = state["protected_results"][pending["retry_of"]]["meny_attempt"]
            if attempt.get("replacement_id") == pending["confirmation_id"]:
                del attempt["replacement_id"]

    def _meny_preserve_before_navigation(self, state, deadline=None):
        """Keep evidence the next cart, slot or history read could navigate away from."""
        if (self.provider != "meny" or not self.managed_recovery
                or (state.get("pending_checkout") or {}).get("status") in UNRESOLVED_CHECKOUT_STATUSES):
            return
        today = self._now().astimezone(ZoneInfo("Europe/Oslo")).date().isoformat()
        attempts = [
            (token, attempt) for token, record in state.get("protected_results", {}).items()
            if (attempt := record.get("meny_attempt"))
            and not attempt.get("replacement_id") and not attempt.get("matching_order_ids")
            and (attempt.get("owner_resolution") or {}).get("relation") != "this_purchase"
            and (not attempt.get("delivery_date") or attempt["delivery_date"] >= today)
        ]
        if not attempts:
            return
        if deadline is None:
            deadline = time.monotonic() + MENY_READ_TIMEOUT
        with self._browser_operation(deadline, allow_pending_cart=True, allow_pending_delivery=True):
            current = self.store.read()
            if current.get("pending_checkout") != state.get("pending_checkout"):
                raise HouseholdError("The MENY checkout changed before checking the current receipt")
            receipt, hint = self._meny_visible_order(deadline)
            if receipt or hint:
                identity = safe_order_id(receipt or hint)
                for token, attempt in attempts:
                    # An open detail can be an unrelated historic order. An
                    # existing hold already requires a fresh history review.
                    if receipt or not attempt.get("possible_order_ids"):
                        self._meny_retain_late_candidates(token, attempt, {identity}, receipt=receipt,
                                                          detail_hint=hint)

    def _meny_visible_order(self, deadline):
        receipt = self.browser.checkout_confirmation_order_id(deadline=deadline)
        hint_reader = getattr(self.browser, "checkout_order_detail_hint", None)
        hint = hint_reader(deadline=deadline) if not receipt and callable(hint_reader) else None
        return receipt, hint

    def _meny_retain_late_candidates(self, token, attempt, ids, *, receipt=None, detail_hint=None):
        # Navigation can hide the receipt or open order even if the next
        # history or detail read fails. Retain new IDs before leaving the page.
        checking = attempt.get("checking_order_ids", [])
        candidates = sorted(ids.union(checking).difference(attempt["before_ids"], attempt.get("possible_order_ids", [])))
        updated = dict(attempt)
        if candidates != checking:
            updated["checking_order_ids"] = candidates
        if detail_hint in candidates and detail_hint not in checking:
            updated["detail_order_ids"] = sorted([*attempt.get("detail_order_ids", []), detail_hint])
        if receipt and receipt not in attempt["before_ids"]:
            # A checkout confirmation is stronger evidence than a history
            # entry. Preserve it even when the order is already on hold.
            updated.setdefault("meny_confirmation_order_id", receipt)
        if updated == attempt:
            return attempt
        with self.store.locked() as state:
            record = state["protected_results"][token]
            if record["meny_attempt"] != attempt:
                raise HouseholdError("The previous MENY attempt changed during review")
            if self.managed_recovery:
                require_managed_recovery_reader(state)
            record["meny_attempt"] = updated
        return updated

    def _meny_matching_late_orders(self, token, attempt, deadline, prepared_history=None):
        if attempt.get("matching_order_ids"):
            return attempt["matching_order_ids"], attempt.get("possible_order_ids", []) + attempt.get("checking_order_ids", [])
        receipt, detail_hint = self._meny_visible_order(deadline)
        if receipt:
            receipt = safe_order_id(receipt)
            attempt = self._meny_retain_late_candidates(token, attempt, {receipt}, receipt=receipt)
        if attempt.get("possible_order_ids"):
            return [], attempt["possible_order_ids"] + attempt.get("checking_order_ids", [])
        ids = self._meny_order_ids(prepared_history) if prepared_history is not None else set()
        if receipt or detail_hint:
            ids.add(safe_order_id(receipt or detail_hint))
        attempt = self._meny_retain_late_candidates(token, attempt, ids)
        ids.update(self._meny_order_ids(self.provider_client.call(
            "get_orders", {"page": 1, "size": 20}, deadline=deadline)))
        attempt = self._meny_retain_late_candidates(token, attempt, ids)
        candidates = attempt.get("checking_order_ids")
        if not candidates:
            return [], []
        summary = {**attempt["summary"], "delivery": {"display": attempt["delivery_display"]}}
        matches = []
        possible = []
        checking = []
        retained_details = set(attempt.get("detail_order_ids", []))
        for order_id in candidates:
            # A historical detail can be older than the visible list. Check
            # its own creation time even after navigation or a restart.
            detail_only = (order_id == detail_hint or order_id in retained_details) and (
                attempt.get("meny_confirmation_order_id") != order_id)
            if order_id not in ids and not detail_only:
                checking.append(order_id)
                continue
            order = self.provider_client.call("get_order", {"order_number": order_id}, deadline=deadline)
            require_provider_identity(order, order_id)
            resolution = attempt.get("owner_resolution")
            if (resolution and resolution["relation"] == "another_order"
                    and attempt.get("meny_confirmation_order_id") != order_id
                    and order == resolution["observation"]["order"]):
                continue
            if detail_only and self._meny_order_created_during_checkout(order, attempt) is False:
                continue
            if meny_order_matches_checkout(order, summary):
                matches.append(order_id)
                continue
            risk = meny_checkout_duplicate_risk(order, summary)
            if risk == "possible":
                possible.append(order_id)
            elif risk == "incomplete":
                checking.append(order_id)
        with self.store.locked() as state:
            record = state["protected_results"][token]
            if record["meny_attempt"] != attempt:
                raise HouseholdError("The previous MENY attempt changed during review")
            if checking:
                record["meny_attempt"]["checking_order_ids"] = checking
            else:
                del record["meny_attempt"]["checking_order_ids"]
            if retained_details:
                remaining = retained_details.intersection(checking)
                if remaining:
                    record["meny_attempt"]["detail_order_ids"] = sorted(remaining)
                else:
                    del record["meny_attempt"]["detail_order_ids"]
            if matches:
                record["meny_attempt"]["matching_order_ids"] = matches
            if possible:
                record["meny_attempt"]["possible_order_ids"] = possible
            if attempt.get("owner_resolution"):
                return matches, possible + checking
            result = self._meny_released_result(token)
            if matches:
                result.update(matching_order_ids=matches, fresh_review_required=False,
                    next="A matching MENY order appeared. Check its receipt and payment before further action. Do not reorder.")
            if possible or checking:
                result.update(possible_order_ids=possible + checking, fresh_review_required=False,
                    next="A possible MENY order appeared. Check its receipt and payment. Use review_meny_order with this confirmation_id and exact order_id after expiry. Do not reorder.")
            record["result"] = result
            for bound in state["protected_requests"].values():
                if bound.get("kind") == "checkout" and bound.get("confirmation_id") == token:
                    bound["result"] = deepcopy(result)
        return matches, possible + checking

    def _meny_recheck_released(self, token, attempt, recovered, deadline):
        # Matching goods alone cannot attribute a later order to this payment.
        if attempt.get("owner_resolution"):
            return recovered
        if attempt.get("replacement_id"):
            return {**recovered, "replacement_confirmation_id": attempt["replacement_id"],
                    "next": "Reconcile the replacement confirmation. Never resend this attempt."}
        self._meny_matching_late_orders(token, attempt, deadline)
        return self._read_protected_result(self.store.read(), token, "checkout")

    def _meny_retry_check(self, pending, deadline, request):
        """Inspect related active delivery days even if prices or goods changed."""
        if pending.get("order_change"):
            return None
        signature = checkout_intent_signature(pending["summary"])
        day = self._meny_delivery_day(pending["summary"])
        retry_of = None
        for token, record in self.store.read().get("protected_results", {}).items():
            attempt = record.get("meny_attempt")
            if not attempt or attempt.get("replacement_id"):
                continue
            same = signature and record.get("intent_signature") == signature
            previous_day = attempt.get("delivery_date")
            if day and previous_day and day != previous_day:
                continue
            if not same and not (day and previous_day):
                # Legacy undated attempts must not interfere with unrelated shops.
                display = (pending["summary"].get("delivery") or {}).get("display")
                prior_day = meny_display_day(attempt["delivery_display"])
                if (attempt["delivery_display"] != display
                        and (not prior_day or prior_day != meny_display_day(display))):
                    continue
            if pending.get("automatic_checkout"):
                raise HouseholdError("An earlier MENY attempt needs interactive review before a replacement")
            matches, possible = self._meny_matching_late_orders(token, attempt, deadline, pending["orders_before"])
            if possible:
                raise HouseholdError("A possible MENY order appeared. Check its receipt and payment before ordering again")
            if matches and (same or attempt["summary"]["order_lines"] == pending["summary"].get("order_lines")):
                raise HouseholdError("A matching MENY order appeared. Check its receipt and payment before ordering again")
            if (not same or attempt.get("owner_resolution")) and not (pending.get("meny_changed_terms_review_for") == token
                                 and (request or {}).get("meny_retry_authorized") is True):
                with self.store.locked() as state:
                    if canonical(state.get("pending_checkout")) != canonical(pending):
                        raise HouseholdError("MENY checkout changed during review")
                    state["pending_checkout"]["meny_changed_terms_review_for"] = token
                return {"confirmed": False, "confirmation_required": True,
                        "confirmation_id": pending["confirmation_id"], "summary": pending["summary"],
                        "next": "An earlier MENY order for this day may have succeeded. Review the changed terms and duplicate risk with the owner. Only after explicit approval, confirm this new ID with meny_retry_authorized=true."}
            retry_of = token
        return retry_of

    def _checkout_reconcile(self, deadline: float | None = None, confirmation_id: str = "", *,
                            explicit_reconcile: bool = False,
                            occurrence: str | None = None,
                            meny_retry_authorized: bool = False,
                            vipps_approval_completed: bool = False,
                            vipps_request_not_received: bool = False,
                            owner_payment_completed: bool = False) -> dict[str, Any]:
        with self._browser_operation(deadline):
            return self._checkout_reconcile_unlocked(
                deadline, confirmation_id,
                explicit_reconcile=explicit_reconcile,
                occurrence=occurrence,
                meny_retry_authorized=meny_retry_authorized,
                vipps_approval_completed=vipps_approval_completed,
                vipps_request_not_received=vipps_request_not_received,
                owner_payment_completed=owner_payment_completed,
            )

    def _meny_order_created_during_checkout(self, order, pending):
        """Return None when the merchant creation time cannot date this attempt."""
        try:
            # The mobile request can follow creation of the order. Older journals
            # have no dispatch time, so use the beginning of their review window.
            start_text = pending.get("dispatch_started_at")
            end_text = pending.get("payment_expires_at")
            if not start_text or not end_text:
                review_expiry = datetime.fromisoformat(pending["expires_at"])
            start = datetime.fromisoformat(start_text) if start_text else review_expiry - CHECKOUT_REVIEW_TTL
            end = datetime.fromisoformat(end_text) if end_text else review_expiry + MENY_VIPPS_EXPIRY_BUFFER
            created = datetime.fromisoformat(order["merchant_created_at"])
            if any(value.utcoffset() is None for value in (start, created, end)):
                return None
            return start <= created <= min(end, self._now())
        except (KeyError, TypeError, ValueError):
            return None

    def _meny_confirmation_before_navigation(self, pending, deadline):
        observed = self.browser.checkout_confirmation_order_id(deadline=deadline)
        captured = pending.get("meny_confirmation_order_id")
        if captured:
            if observed is not None and observed != captured:
                raise HouseholdError("MENY checkout confirmation changed from the retained order")
            return captured, pending
        if observed is None:
            return None, pending
        change = pending.get("order_change")
        if change:
            if observed != change["order_id"]:
                raise HouseholdError("MENY checkout confirmation does not match the changed order")
        elif observed in {
            str(item.get("orderNumber") or item.get("order_number") or item.get("id") or "")
            for item in pending["orders_before"].get("orders", []) if isinstance(item, Mapping)
        }:
            raise HouseholdError("MENY checkout confirmation belongs to an earlier order")
        # Order reads navigate away from this authenticated receipt. Retain its
        # identity first so a failed read or restart cannot lose the binding.
        updated = {**pending, "meny_confirmation_order_id": observed}
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("checkout state changed while retaining its confirmation")
            state["pending_checkout"] = updated
        return observed, updated

    def _resolve_original_vipps_order(self, pending, deadline, *, observe_status=None):
        """A positive payment lookup can disambiguate history, never authorize a retry."""
        context = pending.get("vipps_request_context")
        lookup = getattr(self.browser, "checkout_vipps_order_id", None)
        if (not self.managed_recovery or not callable(lookup) or pending.get("recovery")
                or not isinstance(context, Mapping) or "pay_response_order_id" in context
                or not self._vipps_context_matches(context, pending, None)):
            return
        active = False

        def on_status(status):
            nonlocal active
            if observe_status is not None:
                observe_status(status)
            active = status in {"ACCEPTED", "SUBMITTED"}
            if status == "ACCEPTED" and not pending.get("vipps_accepted_confirmation_id"):
                self._retain_payment_report(pending, pending, "vipps_accepted_confirmation_id")

        identity = lookup(context, deadline=deadline, on_status=on_status)
        if identity is None:
            return active
        updated = {**pending, "vipps_request_context": {**context, "pay_response_order_id": safe_order_id(identity)}}
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("Checkout changed during payment lookup")
            require_checkout_evidence_reader(state)
            if pending.get("unpaid_order_id") in (None, identity):
                updated.pop("candidate_binding_ambiguous", None)
                updated.pop("retail_candidate_ids", None)
            state["pending_checkout"] = updated
        pending.clear()
        pending.update(updated)
        return active

    def _read_checkout_pair(self, pending, identity, deadline, *, checkout_state=None):
        """Keep a conflicting order number from disappearing after a failed read."""
        def read(tool, aliases):
            result = self.provider_client.call(tool, {"order_number": identity}, deadline=deadline)
            if ((pending or {}).get("closure_history") and not retail_evidence.pay_order_id(pending)
                    and not pending.get("unpaid_order_id")):
                ids = [result[k] for k in aliases if isinstance(result, Mapping) and result.get(k) is not None]
                if not ids or any(type(key) not in (str, int) or str(key) != identity for key in ids):
                    self._remember_checkout_candidates(pending, retail_evidence.outstanding(pending), ambiguous=True)
                    raise HouseholdError("A merchant response lacks the exact checkout order number")
            return result

        order = read("get_order", ("order_number", "orderNumber"))
        if checkout_state:
            unattributed_closure.observe_page(self, checkout_state, {"orders": [order]})
        tracking = read("order_tracking", ("order_id", "order_number", "orderNumber"))
        return order, tracking

    def _checkout_candidate_history(self, pending, first, excluded, deadline):
        def before_next(visible, *, ambiguous=False):
            self._remember_checkout_candidates(pending, retail_evidence.outstanding(pending) | (visible - excluded),
                                               ambiguous=ambiguous)
        page = complete_history(self.provider_client, first, deadline, before_next=before_next,
                                full_record=bool(pending.get("closure_history")))
        if pending.get("closure_history"):
            # Final pages, including a single rejected recovery target, can
            # disappear before the next reconciliation just like earlier pages.
            before_next(retail_evidence.listed_ids(page))
        return page

    def _remaining_checkout_orders(self, pending, history, excluded, deadline):
        """An inferred ID still needs a unique match when a payment review is used."""
        visible = retail_evidence.listed_ids(history) - excluded
        target = pending.get("unpaid_order_id")
        if not self.managed_recovery or not retail_evidence.inferred_identity(pending) or visible == {target}:
            return visible
        remembered = retail_evidence.outstanding(pending) | visible | {target}
        self._remember_checkout_candidates(pending, remembered)
        if target not in visible:
            raise HouseholdError("The inferred order is missing. Reconcile the original attempt before recovery")
        matches, unresolved, _ = retail_evidence.inspect_candidates(
            self._read_checkout_pair, pending, self.provider, history, visible - {target}, remembered - {target}, deadline)
        remaining = {target} | set(matches) | unresolved
        self._remember_checkout_candidates(pending, remaining)
        return remaining

    def _remember_checkout_candidates(self, pending, identities, *, ambiguous=False):
        """Publish before detail reads. A crash or a shrinking history must not choose a winner."""
        if not self.managed_recovery:
            return
        saved = retail_evidence.outstanding(pending)
        overflow = len(identities) > MAX_CANDIDATES
        if overflow:
            # Never evict a retained order to make room for a new one.
            identities = saved | set(sorted(identities - saved)[:max(0, MAX_CANDIDATES - len(saved))])
        update = {"retail_candidate_ids": sorted(identities)}
        if ambiguous or overflow:
            update["candidate_binding_ambiguous"] = True
        if history := pending.get("closure_history"):
            # The live candidate set can shrink. Retain the union separately
            # so a future owner review cannot overlook an earlier order.
            seen = set(history["seen"]) | saved | identities
            update["closure_history"] = {
                **history,
                "seen": sorted(seen)[:MAX_CANDIDATES],
                "incomplete": history["incomplete"] or ambiguous or overflow or len(seen) > MAX_CANDIDATES,
            }
            if saved != identities or ambiguous or overflow:
                update["closure_history"].pop("payment", None)
        if (saved == identities and not ambiguous and not overflow
                and update.get("closure_history") == pending.get("closure_history")):
            return
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("Checkout changed while recording possible merchant orders")
            require_checkout_evidence_reader(state)
            state["pending_checkout"].update(update)
        pending.update(update)
        if overflow:
            raise HouseholdError("Possible merchant orders exceed the checkout history limit. Preserve this attempt.")

    def _checkout_reconcile_unlocked(self, deadline: float | None = None, confirmation_id: str = "", *,
                                     explicit_reconcile: bool = False,
                                     occurrence: str | None = None,
                                     meny_retry_authorized: bool = False,
                                     vipps_approval_completed: bool = False,
                                     vipps_request_not_received: bool = False,
                                     owner_payment_completed: bool = False) -> dict[str, Any]:
        with self.store.locked() as state:
            pending = deepcopy(state.get("pending_checkout"))
            recovered = self._read_protected_result(state, confirmation_id, "checkout") if confirmation_id else None
            if (explicit_reconcile and self.managed_recovery and self.provider in {"oda", "mathem"}
                    and recovered and pending
                    and checkout_retirement.restored_dispatch(
                        pending, confirmation_id, checkout_retirement.prior_receipts(state, pending))):
                recovered = None
            self._check_checkout_occurrence(state, occurrence, confirmation_id, recovered)
            released = deepcopy(state.get("protected_results", {}).get(confirmation_id, {}).get("meny_attempt"))
            cancellation = deepcopy(state.get("pending_cancellation"))
            # Reconcile the current attempt after an unused unrelated preview
            # or an expired preview bound to this exact payment.
            if (cancellation is not None and not recovered and pending
                    and pending.get("status") in UNRESOLVED_CHECKOUT_STATUSES
                    and (not confirmation_id or confirmation_id == checkout_review(pending).get("confirmation_id"))):
                self._supersede_cancellation_review(state, reconciling=True)
                cancellation = None
        if recovered:
            if (released and self.provider == "meny" and not cancellation
                    and (not pending or pending.get("status") == "awaiting_confirmation" or released.get("replacement_id"))):
                return self._meny_recheck_released(confirmation_id, released, recovered, deadline)
            return recovered
        if cancellation:
            raise HouseholdError("Finish or reconcile the pending order cancellation before checkout reconciliation")
        if confirmation_id and isinstance(pending, Mapping) and confirmation_id not in {
                pending.get("confirmation_id"), (pending.get("recovery") or {}).get("confirmation_id")}:
            raise HouseholdError("checkout reconciliation does not match the pending attempt")
        if not pending:
            raise HouseholdError("no checkout attempt is pending")
        if pending.get("status") not in {"clicking", "uncertain", "awaiting_user_payment"}:
            raise HouseholdError("checkout has not reached reconciliation")
        payment_expiry = pending.get("payment_expires_at")
        try:
            payment_expires_at = datetime.fromisoformat(str(payment_expiry or ""))
        except ValueError:
            payment_expires_at = None
        if self.provider == "meny":
            # A merchant handoff may already be open even when confirming the
            # phone form timed out before the mobile-request timestamp existed.
            # Limit tab preservation separately from financial expiry evidence.
            preserve_until = payment_expires_at
            if preserve_until is None:
                try:
                    preserve_until = datetime.fromisoformat(str(pending.get("expires_at") or "")) + MENY_VIPPS_EXPIRY_BUFFER
                except ValueError:
                    pass
            total = ((pending.get("browser_review") or {}).get("summary") or {}).get("total")
            total_minor = money_cents(total)
            if total_minor is not None:
                handoff = self.browser.checkout_payment_handoff(total_minor, deadline=deadline)
                if handoff == "mismatch":
                    return {"confirmed": False, "order": None, "tracking": None,
                            "retry_allowed": False, "awaiting_user_payment": False,
                            "next": "The open Vipps page does not match this MENY checkout. Return to the original MENY checkout or receipt in the checkout browser, then reconcile this attempt."}
                if handoff and preserve_until and preserve_until.tzinfo and self._now() < preserve_until:
                    next_step = {
                        "sent": "Approve the existing MENY request in Vipps, then reconcile.",
                        "phone": "On the open Vipps page, check the phone number and Remember choice, press Next, then approve the MENY payment in Vipps and reconcile.",
                        "gateway": "Let the Vipps page finish loading, then reconcile this attempt.",
                    }[handoff]
                    return {"confirmed": False, "expired": False, "order": None, "tracking": None,
                            "retry_allowed": False, "awaiting_user_payment": True, "next": next_step}
                if handoff and not pending.get("order_change") and not pending.get("meny_unresolved_handoff"):
                    # The history read can navigate away from this page. A lost read
                    # or a restart must not turn an observed handoff into absence.
                    with self.store.locked() as state:
                        if canonical(state.get("pending_checkout")) != canonical(pending):
                            raise HouseholdError("MENY checkout changed while checking the payment")
                        pending["meny_unresolved_handoff"] = handoff
                        state["pending_checkout"]["meny_unresolved_handoff"] = handoff
        if pending.get("order_change"):
            if owner_payment_completed:
                raise HouseholdError("Owner payment completion requires the exact original Oda order")
            return self._order_change_reconcile(pending, deadline)
        legacy_child = pending.get("recovery")
        legacy_attempt = (legacy_child if legacy_child and legacy_child.get("status") != "awaiting_confirmation"
                          else pending)
        if (self.provider == "oda" and legacy_attempt.get("vipps_request_status") == "expired"
                and not vipps_expiry_proven(legacy_attempt)):
            # Older releases persisted a screen timeout as payment expiry.
            # Re-read that exact request before the old label can authorize
            # another payment. Unknown is not a terminal provider outcome.
            context = legacy_attempt.get("vipps_request_context")
            observed = self._observe_vipps_request(pending, legacy_attempt, deadline)
            with self.store.locked() as state:
                if canonical(state.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError("The payment changed while verifying its stored expiry")
                target = (state["pending_checkout"]["recovery"] if legacy_attempt is not pending
                          else state["pending_checkout"])
                if observed.get("status") == "expired" and isinstance(context, Mapping):
                    target["vipps_expiry_gateway_digest"] = context["gateway_url_digest"]
                else:
                    target["vipps_request_status"] = "sent" if observed.get("status") == "sent" else "unknown"
                    if (target.get("payment_failure") or {}).get("reason") == "vipps_request_expired":
                        target.pop("payment_failure", None)
                pending = deepcopy(state["pending_checkout"])
        if vipps_request_not_received:
            child = pending.get("recovery")
            reported_attempt = checkout_review(pending)
            reported_order_id = child.get("order_id") if isinstance(child, Mapping) else pending.get("unpaid_order_id")
            reported_payment = ((child.get("browser_review") or {}).get("payment_choice", {})
                                if isinstance(child, Mapping) else pending.get("checkout_payment", {}))
            same_unsent_attempt = (
                self.provider == "oda"
                and confirmation_id == reported_attempt.get("confirmation_id")
                and reported_attempt.get("status") in {"clicking", "uncertain", "awaiting_user_payment"}
                and reported_payment.get("method") == "vipps"
                and reported_order_id and reported_order_id == pending.get("unpaid_order_id")
                and reported_attempt.get("vipps_request_attempted_at") is None
                and reported_attempt.get("payment_requested_at") is None
                and reported_attempt.get("owner_vipps_approval_completed_at") is None
            )
            context = reported_attempt.get("vipps_request_context")
            contextless_exact_recovery = (
                same_unsent_attempt
                and pending.get("unpaid_order_binding_source") == "oda_retry_available_page"
                and reported_attempt.get("vipps_request_status") is None and context is None
            )
            prior_report = (
                same_unsent_attempt
                and isinstance(reported_attempt.get("owner_reported_no_vipps_request_after_attempt_at"), str)
                and bool(reported_attempt["owner_reported_no_vipps_request_after_attempt_at"])
            )
            recorded_owner_no_request = (
                prior_report and context is None
                and pending.get("unpaid_order_binding_source") == "oda_retry_available_page"
                and reported_attempt.get("vipps_request_status") == "not_sent"
                and reported_attempt.get("payment_failure") == {
                    "payment_failed": True, "order_id": reported_order_id,
                    "reason": "owner_reported_no_vipps_request_before_dispatch_fence",
                }
            )
            adopted_unsent_report = (
                prior_report and isinstance(context, Mapping)
                and pending.get("unpaid_order_binding_source") in ODA_VIPPS_ORDER_BINDING_SOURCES
                and context.get("order_id") == (reported_order_id if child else None)
                and self._vipps_context_matches(context, pending, reported_order_id, child=bool(child))
                and reported_attempt.get("vipps_request_status") in {"unknown", "expired", "not_sent"}
            )
            if adopted_unsent_report:
                # Adoption discovers the existing session; it cannot erase a
                # prior exact pre-Next observation. A fresh provider read must
                # not contradict that observation or the renewed owner report.
                observation = self._observe_vipps_request(pending, reported_attempt, deadline)
                adopted_unsent_report = observation.get("status") in {"unknown", "prepared"}
            if not (contextless_exact_recovery or recorded_owner_no_request or adopted_unsent_report):
                raise HouseholdError(
                    "vipps_request_not_received does not match an exact Oda attempt before request dispatch"
                )
            # Re-open only the exact unpaid order after Oda exposes its retry
            # surface again. The missing pre-request journal fence plus the
            # owner's current phone observation are both required.
            if not recorded_owner_no_request:
                self._checkout_recovery_target(pending, deadline, reported_order_id)
                with self.store.locked() as state:
                    if canonical(state.get("pending_checkout")) != canonical(pending):
                        raise HouseholdError("checkout state changed while recording the missing Vipps request")
                    current = state["pending_checkout"]["recovery"] if isinstance(child, Mapping) else state["pending_checkout"]
                    current["vipps_request_status"] = "not_sent"
                    current["owner_reported_no_vipps_request_after_attempt_at"] = self._now().isoformat()
                    current["payment_failure"] = {
                        "payment_failed": True,
                        "order_id": safe_order_id(reported_order_id),
                        "reason": "owner_reported_no_vipps_request_before_dispatch_fence",
                    }
                    pending = deepcopy(state["pending_checkout"])
        if vipps_approval_completed:
            child = pending.get("recovery")
            context = child.get("vipps_request_context") if isinstance(child, Mapping) else None
            if not (
                self.provider == "oda"
                and pending.get("unpaid_order_binding_source") == "oda_retry_available_page"
                and isinstance(child, Mapping)
                and confirmation_id == child.get("confirmation_id")
                and child.get("vipps_request_status") in {"dispatching", "sent"}
                and isinstance(context, Mapping)
                and context.get("order_id") == child.get("order_id") == pending.get("unpaid_order_id")
            ):
                raise HouseholdError(
                    "vipps_approval_completed does not match an exact dispatched Oda recovery"
                )
            with self.store.locked() as state:
                if canonical(state.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError("checkout state changed while recording Vipps approval")
                current = state["pending_checkout"]["recovery"]
                current.setdefault("owner_vipps_approval_completed_at", self._now().isoformat())
                pending = deepcopy(state["pending_checkout"])
        recovery_attempt = pending.get("recovery")
        active_attempt = (recovery_attempt if recovery_attempt
                          and recovery_attempt.get("status") != "awaiting_confirmation" else pending)
        if owner_payment_completed and (
            self.provider != "oda"
            or not confirmation_id
            or confirmation_id != active_attempt.get("confirmation_id")
            or not pending.get("unpaid_order_id")
            or not (pending.get("browser_review") or {}).get("account_reference_digest")
        ):
            raise HouseholdError("Owner payment completion requires the current confirmation, exact Oda order and original account binding")
        if owner_payment_completed:
            if getattr(self.browser, "native_receipt_reconciliation", False):
                raise HouseholdError("Muse native merchant receipt does not accept payment reports as proof")
            self._retain_payment_report(pending, active_attempt, "owner_payment_report_id")
        active_payment = ((active_attempt.get("browser_review") or {}).get("payment_choice")
                          if active_attempt is not pending else pending.get("checkout_payment")) or {}
        oda_vipps_observation = None
        mobile_observation = {}
        oda_vipps_active = False
        oda_vipps_expired = False
        oda_vipps_not_sent = False
        oda_vipps_bound = not (
            self.provider == "oda" and active_payment.get("method") == "vipps"
        )
        if self.provider == "oda" and active_payment.get("method") == "vipps":
            if active_attempt is pending:
                original_context = pending.get("vipps_request_context")
                oda_vipps_bound = (
                    pending.get("unpaid_order_binding_source") in ODA_VIPPS_ORDER_BINDING_SOURCES
                    or (
                        pending.get("vipps_request_status") in {"prepared", "dispatching", "sent"}
                        and isinstance(original_context, Mapping)
                        and original_context.get("order_id") is None
                    )
                )
            else:
                recovery_context = active_attempt.get("vipps_request_context")
                oda_vipps_bound = (
                    pending.get("unpaid_order_binding_source") in ODA_VIPPS_ORDER_BINDING_SOURCES
                    or (
                        isinstance(recovery_context, Mapping)
                        and recovery_context.get("order_id") == active_attempt.get("order_id")
                        and active_attempt.get("order_id") == pending.get("unpaid_order_id")
                    )
                )
        retained_vipps_active = (
            self.provider == "oda" and not owner_payment_completed
            and self._retained_vipps_active(pending, deadline, exclude=active_attempt,
                                            reconcile=explicit_reconcile and confirmation_id == pending["confirmation_id"])
        )
        if self.provider == "oda" and active_payment.get("method") == "vipps" and not owner_payment_completed:
            request_status = active_attempt.get("vipps_request_status")
            if request_status in {"prepared", "dispatching", "sent", "unknown"}:
                observed = self._observe_vipps_request(pending, active_attempt, deadline)
                mobile_observation = observed
                oda_vipps_observation = str((observed or {}).get("status") or "unknown")
                if oda_vipps_observation == "unknown" and request_status == "prepared":
                    oda_vipps_observation = "prepared"
            elif request_status == "expired":
                oda_vipps_observation = "expired"
                if self._recheck_vipps_expiry(active_attempt):
                    observed = self._observe_vipps_request(pending, active_attempt, deadline)
                    mobile_observation = observed
                    if observed.get("status") == "sent":
                        self._restore_active_request(pending, active_attempt)
                        oda_vipps_observation = "sent"
            elif request_status in {"verifying", "not_sent"} and oda_vipps_bound:
                oda_vipps_observation = "not_sent"
                oda_vipps_not_sent = True
            else:
                oda_vipps_observation = "unknown"
            oda_vipps_expired = oda_vipps_observation == "expired"
            oda_vipps_active = (not oda_vipps_expired and not oda_vipps_not_sent
                                and not active_attempt.get("payment_failure"))
            if (active_attempt is pending and not oda_vipps_expired and not oda_vipps_not_sent
                    and self._resolve_original_vipps_order(pending, deadline)):
                oda_vipps_observation = "sent"
                oda_vipps_active = True
        vipps_before_dispatch = (
            self.provider == "oda" and active_payment.get("method") == "vipps"
            and active_attempt.get("vipps_request_status") in {"prepared", "unknown"}
            and active_attempt.get("vipps_request_attempted_at") is None
            and oda_vipps_observation != "sent"
            and ((active_attempt.get("payment_switch") or {}).get("closure") or {}).get("status") != "paid"
            and not owner_payment_completed
        )
        payment_not_dispatched = (
            self.provider == "meny"
            and not pending.get("meny_unresolved_handoff")
            and not pending.get("payment_requested_at") and not pending.get("payment_expires_at")
            and pending.get("status") == "uncertain"
            and self.browser.checkout_payment_not_dispatched(pending["browser_review"], deadline=deadline)
        )
        nondispatch_reader = getattr(self.browser, "checkout_nondispatch_evidence", None)
        nondispatch_evidence = (nondispatch_reader(pending, deadline=deadline)
                               if self.provider == "oda" and callable(nondispatch_reader) else None)
        if getattr(self.browser, "native_receipt_reconciliation", False) and not nondispatch_evidence:
            if vipps_approval_completed or vipps_request_not_received or owner_payment_completed:
                raise HouseholdError("Muse native merchant receipt does not accept payment reports as proof")
            evidence = self.browser.native_checkout_receipt(pending, deadline=deadline)
            if evidence is None:
                return {"confirmed": False, "confirmation_id": pending["confirmation_id"],
                        "retry_allowed": False,
                        "next": "Preserve the original native task. A click acknowledgement alone does not identify an accepted order; never submit again."}
            with self.store.locked() as state:
                if canonical(state.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError("checkout state changed while reconciling the native receipt")
                return self._finalize_confirmed_checkout(state, pending, evidence["order_id"], None,
                                                         merchant_evidence=evidence)
        confirmation_order_id = None
        detail_hint = None
        if self.provider == "meny":
            confirmation_order_id, pending = self._meny_confirmation_before_navigation(pending, deadline)
            hint_reader = getattr(self.browser, "checkout_order_detail_hint", None)
            if not confirmation_order_id and callable(hint_reader):
                detail_hint = hint_reader(deadline=deadline)
        # A retained receipt or a detail page already open in the browser
        # addresses an order that the open-only history may no longer include.
        exact_meny_id = confirmation_order_id or detail_hint
        after = ({"orders": []} if exact_meny_id else
                 self.provider_client.call("get_orders", {"page": 1, "size": 20}, deadline=deadline))
        snapshot = self.store.read()
        abandoned_order_ids = self._abandoned_order_ids(snapshot)
        candidates = []
        if self.provider == "meny":
            before_ids = self._meny_order_ids(pending["orders_before"])
            candidates = self._meny_order_ids(after) - before_ids - abandoned_order_ids
        if self.provider == "meny" and not confirmation_order_id:
            # Remember even an interrupted detail read. Only a complete,
            # unrelated observation of that ID can dismiss it.
            unchecked = set(pending.get("meny_checking_order_ids", []))
            visible = {safe_order_id(detail_hint)} if detail_hint else self._meny_order_ids(after)
            pending = self._meny_checking_orders(pending, unchecked | (visible - before_ids - abandoned_order_ids))
        if nondispatch_evidence:
            def exact_order_ids(value):
                rows = value.get("orders") if isinstance(value, Mapping) else None
                if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
                    raise HouseholdError("Nondispatch reconciliation requires valid merchant order lists")
                ids = set()
                for row in rows:
                    identity = safe_order_id(str(row.get("orderNumber") or row.get("order_number") or row.get("id") or ""))
                    require_provider_identity(row, identity)
                    if identity in ids:
                        raise HouseholdError("Nondispatch reconciliation found duplicate merchant order identities")
                    ids.add(identity)
                return ids
            merchant_list_unchanged = exact_order_ids(after) <= exact_order_ids(pending.get("orders_before"))
            with self.store.locked() as state:
                if canonical(state.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError("checkout changed while verifying its unclaimed delegation")
                if not merchant_list_unchanged:
                    return {"confirmed": False, "confirmation_id": pending["confirmation_id"],
                            "retry_allowed": False, "payment_dispatched": False,
                            "preparation_available": False,
                            "next": "Merchant orders changed outside the unclaimed delegation. Preserve this attempt; do not attribute another order or reuse its confirmation."}
                terminal = {"confirmed": False, "confirmation_id": pending["confirmation_id"],
                            "expired": False, "order": None, "tracking": None,
                            "payment_dispatched": False, "retry_allowed": False,
                            "preparation_available": True, "nondispatch_evidence": nondispatch_evidence,
                            "next": "The original delegation closed without action authority. Do not reuse this confirmation; prepare a fresh checkout."}
                self._store_protected_result(state, pending["confirmation_id"], "checkout", terminal)
                self._release_detached_checkout_usage(state, pending)
                state["pending_checkout"] = None
                return terminal
        exact_failed_order_id = ((pending.get("payment_failure") or {}).get("order_id")
                                 if self.provider == "mathem" else None)
        retained_unpaid_id = pending.get("unpaid_order_id") if self.provider in {"oda", "mathem"} else None
        captured_id = retail_evidence.pay_order_id(pending) if self.provider == "oda" else None
        inferred = self.managed_recovery and retained_unpaid_id and retail_evidence.inferred_identity(pending)
        exact_retail_id = exact_failed_order_id or captured_id or (None if inferred else retained_unpaid_id)
        candidate_evidence_unresolved = False
        candidate_ambiguous = bool(pending.get("candidate_binding_ambiguous"))
        matches = {}
        receipt_gaps = set()
        if self.provider in {"oda", "mathem"}:
            if self.managed_recovery and retail_evidence.incomplete_baseline(pending, self.provider):
                if canonical(snapshot.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError("Checkout changed during order history inspection")
                recovery = retail_evidence.recovery_summary(snapshot)
                return {"confirmed": False, "confirmation_id": checkout_review(pending)["confirmation_id"],
                        "checkout_recovery": recovery, "next": retail_evidence.hold_reason(recovery),
                        "retry_allowed": False, "payment_replacement_blocked": True,
                        "recovery_preparation_available": False, "authentication_required": False,
                        "awaiting_user_payment": False}
            before_ids = retail_evidence.listed_ids(pending["orders_before"], require_complete=exact_retail_id is None)
            if self.managed_recovery:
                before_ids |= retail_evidence.prior_ids(snapshot, pending)
                if exact_retail_id is None:
                    after = self._checkout_candidate_history(pending, after, before_ids | abandoned_order_ids, deadline)
            visible = retail_evidence.listed_ids(after, require_complete=exact_retail_id is None)
            if exact_retail_id is None:
                visible -= before_ids | abandoned_order_ids
                remembered = retail_evidence.outstanding(pending) | visible
                self._remember_checkout_candidates(pending, remembered)
                matches, unresolved, receipt_gaps = retail_evidence.inspect_candidates(
                    self._read_checkout_pair, pending, self.provider, after, visible, remembered, deadline)
                if inferred and retained_unpaid_id not in matches:
                    unresolved.add(retained_unpaid_id)
                    receipt_gaps.add("unverified_target")
                candidate_ambiguous |= len(matches) > 1
                candidate_evidence_unresolved = bool(unresolved)
                self._remember_checkout_candidates(pending, unresolved | set(matches))
        elif not confirmation_order_id:
            candidate_ambiguous |= len(candidates) > 1
        order = None
        tracking = None
        candidate_id = ""
        details_id = ""
        tracking_id = ""
        if ((exact_failed_order_id is not None and str(exact_failed_order_id) in abandoned_order_ids)
                or (retained_unpaid_id is not None and str(retained_unpaid_id) in abandoned_order_ids)):
            raise HouseholdError(
                "This merchant order was explicitly abandoned and must never be reconciled"
            )
        single_meny_candidate = self.provider == "meny" and len(candidates) == 1 and not candidate_ambiguous
        if exact_meny_id is not None or single_meny_candidate:
            candidate_id = safe_order_id(exact_meny_id or next(iter(candidates)))
            if candidate_id in abandoned_order_ids or candidate_id in before_ids:
                raise HouseholdError("This MENY order was already known before the current checkout")
            order = self.provider_client.call("get_order", {"order_number": candidate_id}, deadline=deadline)
            tracking = self.provider_client.call("order_tracking", {"order_number": candidate_id}, deadline=deadline)
            require_provider_identity(order, candidate_id)
            require_provider_identity(tracking, candidate_id, tracking=True)
            if not exact_meny_id:
                order = {**retail_evidence.listed_order(after, candidate_id), **order}
            details_id = tracking_id = candidate_id
        elif exact_retail_id is not None:
            candidate_id = safe_order_id(exact_retail_id)
            if (candidate_id in before_ids or retail_evidence.conflicts(pending, candidate_id)
                    or retained_unpaid_id not in (None, candidate_id)):
                raise HouseholdError("The exact merchant order conflicts with prior checkout evidence")
            order = self.provider_client.call("get_order", {"order_number": candidate_id}, deadline=deadline)
            tracking = self.provider_client.call("order_tracking", {"order_number": candidate_id}, deadline=deadline)
            retail_evidence.verify_pair(order, tracking, candidate_id, pending,
                                        retail_evidence.listed_order(after, candidate_id))
            details_id = tracking_id = candidate_id
        elif len(matches) == 1 and not candidate_ambiguous and not candidate_evidence_unresolved:
            candidate_id, (order, tracking) = next(iter(matches.items()))
            details_id = tracking_id = candidate_id
        tracking_status = str((tracking or {}).get("status") or "").casefold()
        oda_unpaid_cancelled = (self.provider == "oda" and tracking_status in {"cancelled", "canceled"}
                                and candidate_id == details_id == tracking_id == pending.get("unpaid_order_id"))
        meny_receipt_cancelled = (confirmation_order_id and tracking_status == "cancelled"
                                  and order.get("status") == "cancelled"
                                  and meny_order_matches_checkout(order, pending["summary"]))
        within_attempt = self._meny_order_created_during_checkout(order, pending) if exact_meny_id else None
        if confirmation_order_id and order.get("merchant_created_at") is not None and within_attempt is not True:
            if within_attempt is False:
                # The receipt was saved before navigating so a failed detail read
                # could be retried. Only a dated contradiction releases that ID.
                with self.store.locked() as state:
                    if canonical(state.get("pending_checkout")) != canonical(pending):
                        raise HouseholdError("The checkout changed while verifying the MENY receipt")
                    state["pending_checkout"].pop("meny_confirmation_order_id", None)
                next_step = "This MENY receipt is outside the checkout window. Open the original receipt and reconcile."
            else:
                next_step = "The merchant creation time could not be verified. Reconcile the retained MENY receipt again."
            return {"confirmed": False, "retry_allowed": False, "confirmation_id": pending["confirmation_id"],
                    "next": next_step}
        if detail_hint:
            # An open order detail identifies a candidate but is not a receipt.
            if (within_attempt and order.get("merchant_deleted") is True
                    and order.get("status") == tracking_status == "cancelled"
                    and meny_order_matches_checkout(order, pending["summary"])):
                meny_receipt_cancelled = True
            else:
                unrelated = (within_attempt is False
                             or meny_checkout_duplicate_risk(order, pending["summary"]) == "unrelated")
                if unrelated or "cancelled" in {order.get("status"), tracking_status}:
                    # An unverified cancellation cannot resolve prior evidence
                    # or become a newly attributed purchase.
                    self._meny_checking_orders(pending, unchecked - {candidate_id} if unrelated else unchecked)
                    return {"confirmed": False, "retry_allowed": False,
                            "confirmation_id": pending["confirmation_id"],
                            "next": "The open order does not establish cancellation of this checkout. Preserve the attempt and open its MENY receipt or exact cancelled order."}
        if (oda_unpaid_cancelled or meny_receipt_cancelled) and not self.store.read().get("pending_cancellation"):
            if oda_unpaid_cancelled:
                self._exact_checkout_order_for_cancellation(pending, candidate_id, deadline)
            with self.store.locked() as state:
                if canonical(state.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError("The checkout changed while verifying merchant cancellation")
                self._mark_order_cancelled(state, candidate_id, provider=self.provider,
                                           active_provider=self.provider)
                self._archive_cancelled_checkout(state, pending, candidate_id)
            return {"confirmed": False, "cancelled": True, "order_id": candidate_id,
                    "confirmation_id": confirmation_id or (pending.get("recovery") or pending)["confirmation_id"],
                    "retry_allowed": False,
                    "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"},
                    "next": "The exact merchant order is cancelled. Do not confirm or retry its payment."}
        cancelled_binding_reader = getattr(self.browser, "read_cancelled_checkout_binding", None)
        if (self.provider == "oda" and order is not None
                and tracking_status in {"cancelled", "canceled"}
                and candidate_id and candidate_id == details_id == tracking_id
                and retained_unpaid_id is None and not candidate_ambiguous
                and not candidate_evidence_unresolved and callable(cancelled_binding_reader)
                and not pending.get("order_change") and not pending.get("recovery")
                and not pending.get("automatic_checkout")):
            # A cancelled order may precede the first successful attribution.
            # Its original native completion must identify it; matching goods
            # alone cannot attribute another actor's otherwise identical order.
            for merchant_list in (pending["orders_before"], after):
                rows = merchant_list.get("orders") if isinstance(merchant_list, Mapping) else None
                if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
                    raise HouseholdError("Cancelled checkout reconciliation requires valid order lists")
                identities = set()
                for row in rows:
                    identity = safe_order_id(str(row.get("orderNumber") or row.get("order_number") or row.get("id") or ""))
                    require_provider_identity(row, identity)
                    if identity in identities:
                        raise HouseholdError("Cancelled checkout reconciliation found duplicate order identities")
                    identities.add(identity)
            require_provider_identity(order, candidate_id)
            require_provider_identity(tracking, candidate_id, tracking=True)
            address = pending["summary"]["delivery"]["address"]
            expected_binding = require_order_binding({
                "account_reference_digest": pending["browser_review"].get("account_reference_digest"),
                "receipt_address": address})
            observed = cancelled_binding_reader(pending, candidate_id, order,
                expected_binding=expected_binding, deadline=deadline)
            if canonical(require_order_binding(observed)) != canonical(expected_binding):
                raise HouseholdError("The cancelled order account differs from the pending checkout")
            current = self.provider_client.call("get_order", {"order_number": candidate_id}, deadline=deadline)
            current_tracking = self.provider_client.call("order_tracking", {"order_number": candidate_id}, deadline=deadline)
            require_provider_identity(current, candidate_id)
            require_provider_identity(current_tracking, candidate_id, tracking=True)
            addressed = current if "deliveryAddress" in current or "delivery_address" in current else {
                **current, "deliveryAddress": observed["receipt_address"]}
            if (str(current_tracking.get("status") or "").casefold() not in {"cancelled", "canceled"}
                    or not order_matches_checkout(addressed, pending["summary"], provider="oda")):
                raise HouseholdError("The cancelled merchant order changed while verifying its receipt")
            with self.store.locked() as state:
                if state.get("pending_cancellation") or canonical(state.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError("The checkout changed while verifying merchant cancellation")
                self._mark_order_cancelled(state, candidate_id, provider=self.provider, active_provider=self.provider)
                self._archive_cancelled_checkout(state, pending, candidate_id)
                return deepcopy(state["protected_results"][pending["confirmation_id"]]["result"])
        recovery_dispatched = bool(
            pending.get("recovery")
            and pending["recovery"].get("status") != "awaiting_confirmation"
        )
        exact_not_sent_recovery = bool(
            isinstance(active_attempt, Mapping)
            and (active_attempt is pending or recovery_dispatched and active_attempt is pending.get("recovery"))
            and (pending.get("unpaid_order_id") if active_attempt is pending else active_attempt.get("order_id")) == pending.get("unpaid_order_id")
            and self._vipps_reported_unsent(active_attempt, pending.get("unpaid_order_id"))
        )
        page_bound_before_retry = self.provider == "oda" and oda_page_bound_before_retry(
            pending, vipps_observation=oda_vipps_observation,
            owner_payment_completed=owner_payment_completed,
        )
        paid_tracking = (order is not None and candidate_id == details_id == tracking_id
                         and tracking_status in {"paid_and_modifiable", "paid_and_not_modifiable"})
        original_vipps = (self.provider == "oda" and active_attempt is pending
                          and active_payment.get("method") == "vipps")
        # A request acknowledgement identifies a gateway, not an order. A
        # different purchase may have the exact same goods, price and delivery.
        unverified_vipps = (
            original_vipps and not payment_approval_recorded(pending)
            and (exact_retail_id is None and (not inferred or unclosed_vipps_dispatch(pending)
                                             or oda_vipps_observation in {"sent", "prepared"})
                 or oda_vipps_observation in {"sent", "prepared"} and unclosed_vipps_dispatch(pending))
        )
        # Even a fulfilled lookalike can be an independent purchase while
        # the original mobile request is outstanding, including after tab loss.
        unbound_request = (self.managed_recovery and exact_retail_id is None and unverified_vipps)
        if unbound_request and candidate_id:
            receipt_gaps.add("unverified_target")
        page_conflict = None
        if (page_bound_before_retry and paid_tracking
                and (exact_not_sent_recovery
                     or (not recovery_dispatched and active_attempt is pending
                         and pending.get("vipps_request_status") is None
                         and pending.get("vipps_request_context") is None))):
            payment_page = self.browser.order_payment_state(candidate_id, deadline=deadline)
            page_conflict = oda_tracking_conflict(payment_page, require_started_page=True)
        # Keep the second observation fresh. The legacy heading and the
        # same-order retry control answer different questions.
        first_order_check = (self.managed_recovery and self.provider == "oda" and active_attempt is pending
                             and retained_unpaid_id is None and oda_vipps_bound)
        if (self.provider == "oda" and (self._same_order_payment_probe(pending) or first_order_check)
                and paid_tracking and not owner_payment_completed and page_conflict is None):
            payment_page = self.browser.order_payment_state(candidate_id, deadline=deadline)
            page_conflict = oda_tracking_conflict(payment_page, require_started_page=False)
        tracking_conflict = page_conflict is not None
        merchant_payable_conflict = tracking_conflict and page_conflict.merchant_payable
        # An original pre-request failure has no frozen retry review yet. Its
        # exact provider order and payment-started page authorize preparing
        # that review; all account/items/fees are checked before any new click.
        exact_retry_review_matches = exact_not_sent_recovery and active_attempt is pending
        if exact_not_sent_recovery and active_attempt is not pending and tracking_conflict:
            try:
                current_review = self.browser.review_payment_recovery(
                    pending["cart"], candidate_id,
                    payment=active_attempt["browser_review"]["payment_choice"],
                    expected_binding=active_attempt["browser_review"]["binding"],
                    deadline=deadline,
                )
                exact_retry_review_matches = canonical(current_review) == canonical(active_attempt["browser_review"])
            except HouseholdError:
                pass
        receipt_order = order
        if (self.provider in {"oda", "mathem"} and order is not None and candidate_id == details_id == tracking_id
                and tracking_status in {"paid_and_modifiable", "paid_and_not_modifiable", "picking", "shipped", "delivered"}
                and (not page_bound_before_retry
                     or tracking_status in {"picking", "shipped", "delivered"})):
            # Keep an unpaid checkout or bank challenge on its current page.
            # Receipt navigation is needed only for a potentially accepted order.
            address = (pending["summary"].get("delivery") or {}).get("address")
            verified = False
            # Receipt fallback may fill an omitted address, never replace explicit MCP evidence.
            addressed_order = order if "deliveryAddress" in order or "delivery_address" in order else {**order, "deliveryAddress": address}
            if (isinstance(address, str) and address.strip() and self.browser is not None
                    and order_matches_checkout(addressed_order, pending["summary"], provider=self.provider)):
                try:
                    reference = (pending.get("browser_review") or {}).get("account_reference_digest")
                    if reference:
                        binding = {"account_reference_digest": reference, "receipt_address": address}
                        verified = self.browser.read_order_binding(candidate_id, order, deadline=deadline, expected_binding=binding) == binding
                    else:
                        verified = self.browser.receipt_address_matches(candidate_id, address, deadline=deadline)
                except HouseholdError:
                    pass  # Keep this attempt uncertain; no second payment.
            if verified is True:
                receipt_order = {**order, "deliveryAddress": address}
            else:
                receipt_order = {**order, "deliveryAddress": None, "delivery_address": None}
        authentication = None
        new_failure = False
        if (self.managed_recovery and self.provider in {"oda", "mathem"} and paid_tracking
                and active_attempt.get("authentication_context") and not active_attempt.get("payment_failure")
                and not owner_payment_completed):
            authentication = self._checkout_authentication_wait(pending, deadline)
            new_failure = bool(active_attempt.get("payment_failure"))
        if self.provider == "meny":
            confirmed = (
                order is not None
                and confirmation_order_id == candidate_id
                and candidate_id == details_id == tracking_id
                and order.get("status") in {"confirmed", "delivered"}
                and tracking_status in {"confirmed", "delivered"}
                and meny_order_matches_checkout(order, pending["summary"])
            )
        else:
            fulfillable = {"paid_and_modifiable", "paid_and_not_modifiable", "picking", "shipped", "delivered"}
            confirmed = (order is not None and candidate_id and candidate_id == details_id == tracking_id
                         and tracking_status in fulfillable and oda_vipps_bound
                         and not merchant_payable_conflict and not unbound_request
                         and (tracking_status in {"picking", "shipped", "delivered"}
                              or not page_bound_before_retry and not vipps_before_dispatch
                              and not unverified_vipps
                              and (authentication or {}).get("authentication_status") not in {"challenge", "awaiting_outcome"}
                              and not new_failure)
                         and order_matches_checkout(receipt_order, pending["summary"], provider=self.provider))
        undispatched_retryable = payment_not_dispatched and confirmation_order_id is None and not candidates
        retry_decision = "hold"
        possible_meny_orders = []
        checking_meny_orders = []
        meny_warnings = []
        if self.provider == "meny" and not confirmed:
            possible_meny_orders = pending.get("meny_possible_order_ids", [])
            checking_meny_orders = pending.get("meny_checking_order_ids", [])
            if not confirmation_order_id and order is not None:
                require_provider_identity(order, candidate_id)
                require_provider_identity(tracking, candidate_id, tracking=True)
                risk = meny_checkout_duplicate_risk(order, pending["summary"])
                if risk == "possible":
                    possible_meny_orders = possible_meny_orders or [candidate_id]
                if risk != "incomplete":
                    checking_meny_orders = [item for item in checking_meny_orders if item != candidate_id]
            meny_warnings = ([confirmation_order_id] if confirmation_order_id else
                             sorted(set(possible_meny_orders + checking_meny_orders)))
            if meny_warnings or candidate_ambiguous:
                undispatched_retryable = False
            retry_decision = meny_retry_decision(
                pending, self._now(), receipt=confirmation_order_id, candidates=len(candidates),
                matching_order=bool(meny_warnings or candidate_ambiguous),
                owner_accepts_risk=meny_retry_authorized)
        released_for_review = retry_decision in {"fresh_review", "owner_retry"}
        unpaid_matches = (
            self.provider in {"oda", "mathem"} and order is not None
            and candidate_id == details_id == tracking_id
            and tracking_status == "unpaid_order"
            and order_matches_checkout(
                order if "deliveryAddress" in order or "delivery_address" in order else {
                    **order, "deliveryAddress": (pending["summary"].get("delivery") or {}).get("address")},
                pending["summary"], provider=self.provider)
        )
        exact_payment_started_matches = (
            exact_not_sent_recovery
            and tracking_conflict
            and exact_retry_review_matches
            and order is not None
            and candidate_id == details_id == tracking_id
            and order_matches_checkout(
                order if "deliveryAddress" in order or "delivery_address" in order else {
                    **order, "deliveryAddress": (pending["summary"].get("delivery") or {}).get("address")},
                pending["summary"], provider=self.provider)
        )
        merchant_payable_matches = (
            merchant_payable_conflict and order is not None
            and candidate_id == details_id == tracking_id
            and order_matches_checkout(
                order if "deliveryAddress" in order or "delivery_address" in order else {
                    **order, "deliveryAddress": (pending["summary"].get("delivery") or {}).get("address")},
                pending["summary"], provider=self.provider)
        )
        recovery_target_matches = unpaid_matches or exact_payment_started_matches or merchant_payable_matches
        approval_recorded = self.provider == "oda" and payment_approval_recorded(pending)
        replacement_blocked = approval_recorded or retained_vipps_active or oda_vipps_observation == "sent"
        lost_dispatch = (self.provider == "oda" and not replacement_blocked
                         and unclosed_vipps_dispatch(
                             pending, snapshot.get("protected_results"), exclude=active_attempt if oda_vipps_expired else None))
        same_order_payment_review = (
            not confirmed and recovery_target_matches
            and not replacement_blocked and not lost_dispatch
            and self.provider in {"oda", "mathem"}
            and not pending.get("order_change")
            and not pending.get("automatic_checkout")
            and not candidate_ambiguous and not candidate_evidence_unresolved
            and self._same_order_payment_probe(pending)
            and not owner_payment_completed
        )
        if authentication is None:
            authentication = self._checkout_authentication_wait(pending, deadline) if not confirmed else {}
        elif confirmed:
            authentication = {}
        # Offer the existing non-submitting legacy recovery review, not a
        # payment retry. Its owner report and merchant/browser proof are still
        # required by prepare and confirm; missing telemetry alone proves nothing.
        legacy_recovery_review = (
            self.provider == "oda" and not confirmed and unpaid_matches
            and not replacement_blocked
            and not owner_payment_completed
            and not candidate_ambiguous and not candidate_evidence_unresolved
            and not pending.get("recovery") and not pending.get("order_change")
            and not pending.get("automatic_checkout") and not authentication
            and (pending.get("checkout_payment") or {}).get("method") == "vipps"
            and pending.get("confirmation_id")
            and (pending.get("browser_review") or {}).get("account_reference_digest")
            and pending.get("unpaid_order_binding_source") in {None, "oda_retry_available_page"}
            and pending.get("unpaid_order_id") in {None, candidate_id}
            and all(pending.get(key) is None for key in (
                "vipps_request_status", "vipps_request_context", "vipps_request_attempted_at",
                "payment_requested_at", "owner_vipps_approval_completed_at",
                "payment_failure", "payment_switch",
            ))
        )
        recovery_failed = bool(
            recovery_dispatched and (
                pending["recovery"].get("payment_failure")
                or (oda_vipps_expired and unpaid_matches)
            )
        )
        closure_proof = None
        if (pending.get("closure_history") and active_attempt is pending and len(matches) >= 2
                and not candidate_evidence_unresolved and exact_retail_id is None):
            closure_proof = unattributed_closure.native_proof(self.browser, pending, mobile_observation, deadline)
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("checkout state changed while reconciling the order")
            if confirmed:
                order_id = str(order.get("orderNumber") or order.get("order_number") or order.get("id"))
                terminal = self._finalize_confirmed_checkout(state, pending, order_id, tracking_status,
                    recovery_dispatched=recovery_dispatched, owner_payment_completed=owner_payment_completed)
            elif released_for_review or undispatched_retryable:
                if released_for_review:
                    self._meny_release_review(state, pending, retry_decision)
                elif undispatched_retryable:
                    self._meny_unlink_undispatched(state, pending)
                self._release_detached_checkout_usage(state, pending)
                state["pending_checkout"] = None
            else:
                if self.provider == "meny":
                    if possible_meny_orders:
                        state["pending_checkout"]["meny_possible_order_ids"] = possible_meny_orders
                    if checking_meny_orders:
                        state["pending_checkout"]["meny_checking_order_ids"] = checking_meny_orders
                    else:
                        state["pending_checkout"].pop("meny_checking_order_ids", None)
                if retry_decision == "ask_once":
                    state["pending_checkout"].setdefault("meny_retry_offered_at", self._now().isoformat())
                if candidate_ambiguous:
                    state["pending_checkout"]["candidate_binding_ambiguous"] = True
                if pending.get("closure_history"):
                    incomplete = (candidate_evidence_unresolved or exact_retail_id is not None
                                  or set(pending["closure_history"]["seen"]) != visible)
                    unattributed_closure.record_observation(
                        state["pending_checkout"], matches, incomplete, closure_proof)
                if ((unpaid_matches or merchant_payable_matches and original_vipps and captured_id)
                        and self.provider in {"oda", "mathem"}
                        and not (self.provider == "mathem" and pending.get("payment_failure"))
                        and oda_vipps_bound):
                    state["pending_checkout"]["unpaid_order_id"] = safe_order_id(candidate_id)
                    if (self.provider == "oda"
                            and pending.get("unpaid_order_binding_source") not in ODA_VIPPS_ORDER_BINDING_SOURCES
                            and active_attempt is pending
                            and isinstance(pending.get("vipps_request_context"), Mapping)
                            and pending["vipps_request_context"].get("order_id") is None):
                        state["pending_checkout"]["unpaid_order_binding_source"] = (
                            "oda_checkout_pay_response" if captured_id else "oda_reconciled_exact_order")
                if oda_vipps_active:
                    state["pending_checkout"]["status"] = "awaiting_user_payment"
                else:
                    state["pending_checkout"]["status"] = "uncertain"
                if oda_vipps_expired and not approval_recorded:
                    target = (state["pending_checkout"].get("recovery")
                              if active_attempt is not pending else state["pending_checkout"])
                    target["vipps_request_status"] = "expired"
                    context = target.get("vipps_request_context") or {}
                    if context.get("gateway_url_digest"):
                        target["vipps_expiry_gateway_digest"] = context["gateway_url_digest"]
                    if active_attempt is not pending and unpaid_matches:
                        target["payment_failure"] = {
                            "payment_failed": True,
                            "order_id": safe_order_id(candidate_id),
                            "reason": "vipps_request_expired",
                        }
        recovery = retail_evidence.recovery_summary(state) if self.managed_recovery else None
        if recovery and receipt_gaps:
            recovery["receipt_gaps"] = sorted(receipt_gaps)
        retirement_review = None
        if (self.managed_recovery and self.provider == "oda" and self.browser is not None
                and not confirmed and not undispatched_retryable and not authentication
                and not retail_evidence.conflicting_history(recovery)
                and not recovery_target_matches):
            retirement_review = oda_retirement_review(pending, self._now(), delivered=tracking_status == "delivered")
        result = {
            **(terminal if confirmed else {}),
            **({"checkout_recovery": recovery, "confirmation_id": checkout_review(pending)["confirmation_id"],
                "next": "The purchase is unconfirmed. Check the original order and payment, then reconcile this attempt without submitting again."}
               if recovery else {}),
            "confirmed": confirmed,
            "expired": retry_decision == "fresh_review",
            "order": order if confirmed else None,
            "tracking": tracking if confirmed else None,
            "retry_allowed": released_for_review or undispatched_retryable,
            **({"confirmation_id": pending["confirmation_id"], "payment_outcome": "unknown",
                "possible_order_ids": meny_warnings,
                "next": "A possible MENY order appeared. Check the original receipt and payment, then reconcile this confirmation. For a changed receipt after expiry use review_meny_order with the confirmation_id and order_id. Do not reorder."}
               if meny_warnings else {}),
            **({"confirmation_id": pending["confirmation_id"], "payment_outcome": "unknown",
                "fresh_review_required": True,
                "next": "The earlier outcome is unknown. Prepare a fresh checkout within the original approval. Never resend the old confirmation."}
               if released_for_review else {}),
            **({"confirmation_id": pending["confirmation_id"], "payment_outcome": "unknown",
                "owner_retry_available": True,
                "next": "MENY shows no matching order but the Vipps request may still complete. A new request risks a duplicate order or charge. If the owner accepts this risk for this attempt, reconcile this confirmation_id with meny_retry_authorized=true. Otherwise recheck later."}
               if retry_decision == "ask_once" else {}),
            **({"payment": self._payment_evidence(tracking_status or None)}
               if self.provider in {"oda", "mathem"} else {}),
            **({"tracking_conflict": {
                    "provider_tracking_status": tracking_status,
                    "order_page_status": page_conflict.page_status,
                }} if tracking_conflict else {}),
            **({"payment_dispatched": False} if undispatched_retryable else {}),
            **({"payment_failed": True} if not confirmed and (oda_vipps_expired or recovery_failed or (pending.get("payment_failure") and not recovery_dispatched)) else {}),
            **({"payment_followup_required": True,
                "payment_method": (pending["recovery"]["browser_review"]["payment_choice"]
                                   if recovery_dispatched else pending["checkout_payment"])["method"]}
               if self.provider == "oda" and (pending.get("checkout_payment") or {}).get("method") == "vipps" and not confirmed else {}),
            **({**({"unpaid_order_id": candidate_id} if unpaid_matches else {"recovery_order_id": candidate_id}),
                "tracking_status": tracking_status,
                "recovery_preparation_available": True,
                "next": ("The exact Oda order page still says payment started although tracking reports paid. Inspect its supported same-order retry review with checkout prepare recovery=true; do not recreate the cart or resubmit the original confirmation. A new review does not send payment."
                         if exact_payment_started_matches else
                         "The original merchant order is unpaid. Inspect its supported retry review with checkout prepare recovery=true; do not recreate the cart or resubmit the original confirmation. A new review does not send payment.")}
               if recovery_target_matches and oda_vipps_bound and not oda_vipps_active and not replacement_blocked
               and not lost_dispatch
               and (not recovery_dispatched or recovery_failed) and not authentication else {}),
            **({"tracking_status": tracking_status,
                "recovery_payment_unconfirmed": True,
                "next": "Recovery payment was dispatched but is not confirmed. Preserve that payment and reconcile this same attempt; the earlier failure does not authorize another payment."}
               if not confirmed and recovery_dispatched and not recovery_failed and not oda_vipps_active else {}),
            **({"awaiting_user_payment": oda_vipps_observation != "prepared",
                "payment_request_state": oda_vipps_observation,
                "tracking_status": tracking_status or None,
                **({"unpaid_order_id": candidate_id} if unpaid_matches else {}),
                "next": ("The exact Vipps gateway is retained before its mobile request. An explicit switch_payment can close this same payment and prepare the requested method; do not submit another order."
                         if oda_vipps_observation == "prepared" else
                         "The original Oda/Vipps request may still be active. Approve it if present, or use switch_payment for an explicitly requested replacement. Reconcile this same attempt; never send another payment while its outcome is unknown.")}
               if not confirmed and oda_vipps_active else {}),
            **({"payment_request_state": "expired", "payment_request_expired": True}
               if not confirmed and oda_vipps_expired else {}),
            **({"payment_request_state": "not_sent", "payment_dispatched": False}
               if not confirmed and oda_vipps_not_sent else {}),
            **({"payment_followup_required": True,
                "payment_method": "vipps",
                "next": "The original Oda/Vipps payment is not confirmed. Check its original payment page and complete any requested approval, then reconcile this same attempt. Do not submit again."}
               if self.provider == "oda" and (pending.get("checkout_payment") or {}).get("method") == "vipps"
               and not confirmed and tracking_status != "unpaid_order" and not recovery_dispatched
               and not oda_vipps_active else {}),
            **({"tracking_status": tracking_status or None,
                "payment": self._payment_evidence(tracking_status or None),
                "next": "The original Mathem payment is not yet confirmed. Preserve its payment page and any bank approval; reconcile this same attempt without submitting again."}
               if self.provider == "mathem" and not confirmed and tracking_status != "unpaid_order" and not recovery_dispatched else {}),
            **({"retry_allowed": False,
                "recovery_review_requires_owner_report": True,
                "next_action": {"operation": "checkout", "action": "prepare", "recovery": True,
                                "order_id": candidate_id, "confirmation_id": pending["confirmation_id"]},
                "next": "No Vipps request context or dispatch timestamp was recorded for this original attempt. If the owner confirms no Vipps request or manual payment for this exact order, prepare its same-order recovery review with the returned next_action plus vipps_request_not_received=true and the requested checkout_payment. Preparation independently verifies the merchant retry page, account, goods, delivery and amounts without paying. A missing request record or owner report alone does not authorize payment; confirm only the fresh review under the existing authorization. Do not delete the journal, recreate the cart, or treat retry_allowed=false as a ban on this non-submitting review."}
               if legacy_recovery_review else {}),
            **({"recovery_preparation_available": True,
                "available_actions": ["inspect_same_order_payment"],
                "next_action": {"operation": "checkout", "action": "prepare",
                                "recovery": True},
                "next": "Inspect the merchant's current payment review for this exact unpaid order. The original payment outcome remains recorded. A fresh review does not submit payment; confirm only its returned confirmation after checking the account, goods, delivery, amount and selected method."}
               if same_order_payment_review and not legacy_recovery_review and not authentication else {}),
            **authentication,
            **({"payment_replacement_blocked": True,
                "awaiting_user_payment": not approval_recorded,
                "next": ("Payment approval recorded. Reconcile this order without sending another payment."
                         if approval_recorded else
                         "The existing Vipps request is active. Reconcile this attempt before replacing it.")}
               if not confirmed and replacement_blocked else {}),
            **({"next": "The original mobile request may still be open. Reconcile it again. Do not request payment twice."}
               if not confirmed and lost_dispatch else {}),
            **({"next_action": retirement_review, "next": retirement_review["reason"],
                "retry_allowed": False, "recovery_preparation_available": False}
               if retirement_review else {}),
        }
        if recovery:
            conflict = retail_evidence.conflicting_history(recovery)
            if recovery["payment_evidence"] == "approval_recorded":
                # A later gateway timeout cannot revoke approval or imply a safe retry.
                for field in ("payment_failed", "payment_request_expired", "payment_request_state", "payment_dispatched"):
                    result.pop(field, None)
            if conflict or recovery["payment_evidence"] == "approval_recorded":
                # authenticate consumes this result too. Preserve the observed
                # challenge but do not select a bank app under a payment hold.
                result.update(awaiting_user_payment=False, authentication_required=False)
                result.pop("authentication_mode", None)
            if conflict:
                result.update(confirmation_id=checkout_review(pending)["confirmation_id"],
                              retry_allowed=False, recovery_preparation_available=False,
                              next=retail_evidence.hold_reason(recovery))
                result.pop("next_action", None)
                result.pop("available_actions", None)
                if self.browser is not None and (review := unattributed_closure.next_review(state)):
                    result.update(next_action=review, next=review["reason"])
        return result

    def _order_change_reconcile(self, pending: Mapping[str, Any], deadline: float | None = None) -> dict[str, Any]:
        change = pending["order_change"]
        recovery_dispatched = pending.get("recovery") and pending["recovery"].get("status") != "awaiting_confirmation"
        binding = require_order_binding(change.get("binding")) if self.provider in {"oda", "mathem"} else None
        order_id = change["order_id"]
        confirmation_order_id = order_id
        if self.provider == "meny":
            confirmation_order_id, pending = self._meny_confirmation_before_navigation(pending, deadline)
        current = self._orders({"action": "get", "order_id": order_id, "_deadline": deadline})
        current_id = str((current.get("order") or {}).get("orderNumber") or (current.get("order") or {}).get("order_number") or "")
        tracking_id = str((current.get("tracking") or {}).get("order_id") or (current.get("tracking") or {}).get("orderNumber") or "")
        status = str((current.get("tracking") or {}).get("status") or "").casefold()
        if (self.provider == "oda" and status in {"cancelled", "canceled"}
                and current_id == tracking_id == order_id
                and not self.store.read().get("pending_cancellation")):
            verified = self._exact_checkout_order_for_cancellation(pending, order_id, deadline)
            if str((verified.get("tracking") or {}).get("status") or "").casefold() not in {"cancelled", "canceled"}:
                raise HouseholdError("Merchant cancellation status changed during verification; preserve the payment and order-change journals and reconcile again")
            with self.store.locked() as state:
                if canonical(state.get("pending_checkout")) != canonical(pending):
                    raise HouseholdError("The checkout changed while verifying merchant cancellation")
                self._mark_order_cancelled(state, order_id, provider=self.provider,
                                           active_provider=self.provider)
                self._archive_cancelled_checkout(state, pending, order_id)
            return {"confirmed": False, "cancelled": True, "order_id": order_id,
                    "confirmation_id": (pending.get("recovery") or pending)["confirmation_id"],
                    "retry_allowed": False,
                    "payment_resolution": {"authorization_release": "unknown", "refund": "unknown"},
                    "next": "The exact merchant order is cancelled. Do not confirm or retry its payment."}
        if self.provider == "meny":
            matched = confirmation_order_id == order_id and meny_order_matches_checkout(current["order"], pending["summary"])
            if change.get("requested_delivery"):
                total = money_cents(current["order"].get("order_total"))
                expected = (pending["summary"].get("delivery_change") or {}).get("new_total_ore")
                matched = (confirmation_order_id == order_id and current["order"].get("code") == change.get("code")
                           and total is not None and total == expected
                           and meny_order_matches_checkout({**current["order"], "grossAmount": total / 100}, pending["summary"]))
            fulfillable = status in {"confirmed", "delivered"}
        elif change.get("requested_delivery"):
            expected_delivery = str(change["requested_delivery"].get("display") or "")
            actual_delivery = str(current["order"].get("deliverySlotDisplay") or current["order"].get("deliveryDate") or "")
            expected_signature = oda_delivery_signature(expected_delivery, provider=self.provider)
            actual_signature = oda_delivery_signature(actual_delivery, provider=self.provider)
            actual_date_value = current["order"].get("deliveryDate")
            try:
                actual_date = date.fromisoformat(actual_date_value) if isinstance(actual_date_value, str) else None
            except ValueError:
                actual_date = None
            expected_month = {
                "jan": 1, "feb": 2, "mar": 3, "apr": 4, "mai": 5, "maj": 5, "jun": 6,
                "jul": 7, "aug": 8, "sep": 9, "okt": 10, "nov": 11, "des": 12, "dec": 12,
            }.get(expected_signature[5]) if expected_signature is not None else None
            # The frozen receipt/account binding is rechecked below only once
            # MCP reports the expected accepted change. No new address is inferred.
            before_address = oda_order_address_identity(change["before"]["order"])
            current_address = oda_order_address_identity(current["order"])
            address_matches = binding is not None and before_address == current_address
            before_quantities = oda_order_quantities(change["before"]["order"])
            current_quantities = oda_order_quantities(current["order"])
            before_total = money_cents(change["before"]["order"].get("grossAmount"))
            current_total = money_cents(current["order"].get("grossAmount"))
            price_review = pending["summary"].get("delivery_change") or {}
            expected_total = price_review.get("new_total_ore")
            # Legacy already-dispatched free reviews remain reconciliation-only.
            # They cannot authorize a new dispatch or a changed-price outcome.
            if not price_review and money_cents(pending["summary"].get("total")) == 0:
                expected_total = before_total
            matched = (
                expected_signature is not None
                and expected_signature == actual_signature
                and actual_date is not None
                and actual_date.isoformat() == actual_date_value
                and (actual_date.month, actual_date.day) == (expected_month, expected_signature[4])
                and address_matches
                and before_quantities is not None
                and before_quantities == current_quantities
                and before_total is not None
                and current_total is not None
                and type(expected_total) is int
                and current_total == expected_total
            )
            currency = "SEK" if self.provider == "mathem" else "NOK"
            matched = (matched and change["before"]["order"].get("currency") == current["order"].get("currency") == currency
                       and actual_date_value == self._delivery_slot_date(change["requested_delivery"]["slot"]))
            fulfillable = status in {"paid_and_modifiable", "paid_and_not_modifiable", "picking", "shipped", "delivered"}
        else:
            matched = oda_order_matches_addition(change["before"]["order"], current["order"], pending["summary"], provider=self.provider)
            fulfillable = status in {"paid_and_modifiable", "paid_and_not_modifiable", "picking", "shipped", "delivered"}
        attempt = pending["recovery"] if recovery_dispatched else pending
        before_vipps_dispatch = (
            self.provider == "oda" and attempt.get("vipps_request_status") in {"prepared", "unknown"}
            and attempt.get("vipps_request_attempted_at") is None
            and ((attempt.get("payment_switch") or {}).get("closure") or {}).get("status") != "paid"
        )
        confirmed = (current_id == tracking_id == order_id and matched and fulfillable
                     and (not before_vipps_dispatch or status in {"picking", "shipped", "delivered"}))
        authentication = self._checkout_authentication_wait(pending, deadline) if not confirmed else {}
        vipps_followup = {}
        vipps_status = None
        if (not confirmed and self.provider == "oda" and not change.get("requested_delivery")
                and attempt.get("browser_review", {}).get("payment_choice", {}).get("method") == "vipps"):
            context = attempt.get("vipps_request_context")
            if self._vipps_context_matches(context, pending, order_id):
                observed = self.browser.checkout_vipps_request_state(context, deadline=deadline)
                vipps_status = observed.get("status") if observed.get("status") in {"prepared", "sent", "expired"} else (
                    "prepared" if attempt.get("vipps_request_status") == "prepared" else "unknown")
            else:
                vipps_status = "unknown"
            vipps_followup = {
                "confirmation_id": attempt["confirmation_id"],
                "summary": self._addition_payment_summary(pending, attempt),
                "payment_method": "vipps", "payment_request_state": vipps_status,
                "awaiting_user_payment": vipps_status == "sent", "payment_followup_required": True,
                "recovery_preparation_available": False,
                "next": (
                    "Approve the existing request for only these added goods in Vipps, then reconcile this same confirmation. "
                    if vipps_status == "sent" else
                    "The Vipps request for these added goods expired; the original order alone does not confirm the addition. "
                    if vipps_status == "expired" else
                    "The addition payment outcome is unknown; the original paid order alone does not confirm these added goods. "
                ) + "Keep this order and payment attempt. Do not restage the goods or submit another payment; reconcile this same confirmation.",
            }
        if self.provider in {"oda", "mathem"} and confirmed:
            # An unpaid change may still be completing in the checkout page or
            # showing a bank challenge. Do not navigate away for receipt binding
            # until the provider actually reports the expected accepted change.
            self.browser.read_order_binding(order_id, current["order"], deadline=deadline,
                                            expected_binding=binding)
        with self.store.locked() as state:
            if canonical(state.get("pending_checkout")) != canonical(pending):
                raise HouseholdError("checkout state changed while reconciling the order change")
            if confirmed:
                state["pending_checkout"] = None
                state["order_change"] = None
                self._record_order_snapshot(state, pending, order_id)
                terminal = {
                    "confirmed": True, "changed_existing_order": True, "order_id": order_id,
                    "tracking_status": status, "retry_allowed": False,
                    "confirmation_id": (pending["recovery"] if recovery_dispatched else pending)["confirmation_id"],
                    **({"original_confirmation_id": pending["confirmation_id"]} if recovery_dispatched else {}),
                    "payment": self._payment_evidence(status),
                }
                self._store_protected_result(
                    state, pending["confirmation_id"], "checkout", terminal,
                    target_id=order_id, intent_signature=checkout_intent_signature(pending["summary"]),
                )
                if pending.get("recovery"):
                    self._store_protected_result(state, pending["recovery"]["confirmation_id"], "checkout", terminal,
                        target_id=order_id, intent_signature=checkout_intent_signature(pending["summary"]))
            else:
                state["pending_checkout"]["status"] = "awaiting_user_payment" if vipps_status == "sent" else "uncertain"
                if vipps_status is not None:
                    target_attempt = state["pending_checkout"]["recovery"] if recovery_dispatched else state["pending_checkout"]
                    target_attempt["vipps_request_status"] = vipps_status
        recovery_failed = bool(recovery_dispatched and pending["recovery"].get("payment_failure"))
        recovery_available = (self.provider == "mathem" and (not recovery_dispatched or recovery_failed) and status == "unpaid_order_change"
                              and (pending.get("payment_failure") or {}).get("payment_failed") is True and not authentication)
        return {**(terminal if confirmed else {}), "confirmed": confirmed, "changed_existing_order": confirmed, "order": current["order"] if confirmed else None, "tracking": current["tracking"] if confirmed else None, "retry_allowed": False,
                **({"tracking_status": status, "payment": self._payment_evidence(status),
                    "next": "The original Mathem change is not yet confirmed. Preserve its payment page and any bank approval; reconcile this same attempt without submitting again."}
                   if self.provider == "mathem" and not confirmed else {}),
                **({"payment_failed": True, "recovery_preparation_available": True,
                    "confirmation_id": (pending["recovery"] if recovery_dispatched else pending)["confirmation_id"],
                    "next": "The merchant rejected this addition payment. Use checkout prepare recovery=true for a fresh review of its retained order/change and original goods; do not restage the cart or resubmit the failed confirmation."}
                   if not confirmed and recovery_available else {}),
                **({"recovery_payment_unconfirmed": True,
                    "next": "Recovery payment was dispatched but is not confirmed. Reconcile this same attempt; the earlier failure never authorizes another payment."}
                   if not confirmed and recovery_dispatched and not recovery_failed else {}), **authentication, **vipps_followup}

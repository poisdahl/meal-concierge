"""Pure decisions from the current checkout and its retained payment evidence."""
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone


def current_review(pending):
    child = pending.get('recovery')
    return child if isinstance(child, Mapping) else pending


def review_method(pending, attempt):
    choice = ((attempt.get('browser_review') or {}).get('payment_choice') or {}) if attempt is not pending else (pending.get('checkout_payment') or {})
    return choice.get('method')


def prior_payment_attempts(pending):
    """A preview has no payment of its own. Keep its dispatched source visible."""
    child = pending.get('recovery')
    if child and child.get('status') == 'awaiting_confirmation':
        child = child.get('restore_recovery')
    return (child, pending) if child else (pending,)


def retained_payment_attempts(pending, records):
    """An intervening review or failed submission can leave only an archived source."""
    seen = set()
    for attempt in prior_payment_attempts(pending):
        seen.add(attempt.get('confirmation_id'))
        yield attempt
    order = pending.get('unpaid_order_id')
    original = pending.get('confirmation_id')
    if not order or not original:
        return
    for token, record in records.items():
        if (token in seen or not isinstance(record, Mapping)
                or record.get('kind') != 'checkout' or record.get('target_id') != order):
            continue
        result = record.get('result')
        attempt = record.get('failed_attempt')
        if (isinstance(result, Mapping) and isinstance(attempt, Mapping)
                and result.get('original_confirmation_id') == original
                and result.get('confirmation_id') == attempt.get('confirmation_id') == token
                and result.get('order_id') == attempt.get('order_id') == order):
            yield attempt


def attempt_approved(attempt):
    return bool(attempt.get('owner_vipps_approval_completed_at')
                or any(((attempt.get(action) or {}).get('closure') or {}).get('status') == 'paid'
                       for action in ('payment_switch', 'payment_abort')))


def payment_approval_recorded(pending):
    """Approval blocks replacement. Only merchant evidence can confirm an order."""
    return bool(pending.get('vipps_accepted_confirmation_id') or pending.get('owner_payment_report_id')
                or pending.get('prior_payment_approval_id')
                or any(attempt_approved(attempt) for attempt in prior_payment_attempts(pending)))


def vipps_expiry_proven(attempt):
    context = attempt.get("vipps_request_context") or {}
    digest = context.get("gateway_url_digest")
    return (isinstance(digest, str) and bool(re.fullmatch(r"[0-9a-f]{64}", digest))
            and attempt.get("vipps_expiry_gateway_digest") == digest)


def switch_closes_active_attempt(pending):
    child = pending.get("recovery")
    attempt = child if child and child.get("status") != "awaiting_confirmation" else pending
    switch = attempt.get("payment_switch") or {}
    return (switch.get("source_confirmation_id") == attempt.get("confirmation_id")
            and (switch.get("closure") or {}).get("status") == "closed")


def checkout_payment_closed(pending):
    if payment_approval_recorded(pending) or pending.get("reopened_vipps_requests"):
        return False
    child = pending.get("recovery")
    attempt = current_review(pending)
    closure = (attempt.get("payment_abort") or {}).get("closure") or {}
    failure = attempt.get("payment_failure") or {}
    order_id = child.get("order_id") if isinstance(child, Mapping) else pending.get("unpaid_order_id")
    if isinstance(child, Mapping) and child.get("status") == "awaiting_confirmation":
        retained_source = child.get("closed_source")
        if (child.get("prior_vipps_request_status") == "expired"
                and not vipps_expiry_proven(retained_source or {})):
            return False
        if (isinstance(retained_source, Mapping)
                and retained_source.get("confirmation_id") != child.get("confirmation_id")
                and retained_source.get("order_id") == pending.get("unpaid_order_id")
                and checkout_payment_closed({**pending, "recovery": retained_source})):
            return True
        switch = child.get("payment_switch") or {}
        source = switch.get("closure") or {}
        untouched = not any(child.get(key) for key in (
            "authentication_context", "vipps_request_context", "payment_requested_at",
            "vipps_request_attempted_at", "payment_failure", "payment_abort"))
        card_source_closed = (
            source.get("source") in {"oda_three_ds", "native_payment_failure"}
            and source.get("terminal_status") == ("checkout-payment-retry" if source.get("source") == "oda_three_ds" else "FAILED")
            and source.get("order_id") == order_id
            and (isinstance(source.get("payment_id"), str) and bool(source["payment_id"])
                 or isinstance(source.get("card_failure_context"), Mapping)
                 and isinstance(source["card_failure_context"].get("checkout_request_digest"), str)
                 and re.fullmatch(r"[0-9a-f]{64}", source["card_failure_context"]["checkout_request_digest"])))
        vipps_source_closed = (
            source.get("terminal_status") in {"REJECTED", "FAILED", "TIMEOUT"}
            and isinstance(source.get("gateway_url_digest"), str)
            and re.fullmatch(r"[0-9a-f]{64}", source["gateway_url_digest"]))
        source_closed = (switch.get("status") == "closed"
            and isinstance(switch.get("source_confirmation_id"), str)
            and switch["source_confirmation_id"] != child.get("confirmation_id")
            and switch.get("checkout_payment") == (child.get("browser_review") or {}).get("payment_choice")
            and child.get("order_id") == pending.get("unpaid_order_id")
            and untouched and source.get("status") == "closed"
            and (card_source_closed or vipps_source_closed))
        return bool(source_closed)
    method = review_method(pending, attempt)
    if method == "saved_card":
        context = attempt.get("authentication_context") or {}
        positively_closed = (closure.get("status") == "closed"
            and closure.get("order_id") == order_id
            and closure.get("payment_id") == context.get("payment_id")
            and (closure.get("source"), closure.get("terminal_status")) in {
                ("oda_three_ds", "checkout-payment-retry"),
                ("native_payment_failure", "FAILED")})
    elif method == "vipps":
        context = attempt.get("vipps_request_context") or {}
        positively_closed = (closure.get("status") == "closed"
            and closure.get("gateway_url_digest") == context.get("gateway_url_digest")
            and closure.get("terminal_status") in {"REJECTED", "FAILED", "TIMEOUT"})
    else:
        positively_closed = False
    card_context = attempt.get("authentication_context") or {}
    card_identity = (isinstance(card_context, Mapping)
                     and isinstance(card_context.get("tab_id"), str) and bool(card_context["tab_id"])
                     and (isinstance(card_context.get("payment_id"), str) and bool(card_context["payment_id"])
                          or isinstance(card_context.get("checkout_request_id"), str)
                          and bool(card_context["checkout_request_id"])
                          and isinstance(card_context.get("checkout_request_digest"), str)
                          and re.fullmatch(r"[0-9a-f]{64}", card_context["checkout_request_digest"])))
    native_failure = (method == "saved_card" and card_identity and failure.get("payment_failed") is True
                      and failure == {"payment_failed": True, "order_id": order_id})
    vipps_failure = method == "vipps" and vipps_expiry_proven(attempt)
    return positively_closed or native_failure or vipps_failure


VIPPS_REJECTIONS = frozenset({"REJECTED", "FAILED", "TIMEOUT"})


def unobserved_card_recovery(pending):
    """A claimed recovery click without a bank response still belongs to this order."""
    child = pending.get("recovery") or {}
    return (child.get("status") == "clicking" and review_method(pending, child) == "saved_card"
            and child.get("authentication_unresolved") is True and not child.get("authentication_context")
            and not child.get("payment_failure") and not checkout_payment_closed(pending))


def declined_card_switch(pending, payment, records):
    """Only a proven decline can reopen the same explicit, interactive card choice."""
    child = pending.get("recovery") or {}
    review = child.get("browser_review") or {}
    order = pending.get("unpaid_order_id")
    if (not order or payment.get("method") != "saved_card" or payment != review.get("payment_choice")
            or any(pending.get(key) for key in ("order_change", "occurrence", "automatic_checkout", "scheduler_context"))
            or child.get("status") != "clicking" or child.get("explicit_switch") is not True
            or child.get("payment_action") != "same_order_payment"
            or child.get("order_id") != order or review.get("order_id") != order
            or child.get("payment_abort") or child.get("authentication_unresolved")
            or child.get("payment_failure") != {"payment_failed": True, "order_id": order}
            or not checkout_payment_closed(pending)):
        return False
    # The newest decline says nothing about earlier lost card responses.
    for attempt in retained_payment_attempts(pending, records):
        if attempt_approved(attempt):
            return False
        if review_method(pending, attempt) == "saved_card":
            source = {**pending, "recovery": None if attempt is pending else attempt}
            if not checkout_payment_closed(source):
                return False
    return unclosed_vipps_dispatch(pending, records)


def vipps_context_digest(context):
    return hashlib.sha256(json.dumps(context, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def archived_expiry_matches(pending, attempt, records):
    """Only the previously observed, archived mobile dispatch can use this receipt."""
    proof = pending.get("archived_vipps_expiry")
    if not proof or attempt is pending or attempt is pending.get("recovery"):
        return False
    token = attempt.get("confirmation_id")
    context = attempt.get("vipps_request_context") or {}
    digest = context.get("gateway_url_digest")
    return (isinstance(proof, Mapping) and proof.get("confirmation_id") == token
            and proof.get("terminal_status") in VIPPS_REJECTIONS
            and proof.get("order_id") == context.get("order_id") == pending.get("unpaid_order_id")
            and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
            and proof.get("context_digest") == vipps_context_digest(context)
            and (records.get(token) or {}).get("failed_attempt") is attempt)


def unclosed_vipps_dispatch(pending, records=None, *, exclude=None):
    """A lost tab cannot close a recorded mobile dispatch, regardless of elapsed time."""
    if pending.get("reopened_vipps_requests"):
        return True
    for attempt in retained_payment_attempts(pending, records or {}):
        if (attempt is exclude or review_method(pending, attempt) != "vipps"
                or attempt.get("vipps_request_status") not in {"sent", "dispatching", "unknown"}
                or not (attempt.get("vipps_request_attempted_at") or attempt.get("payment_requested_at"))):
            continue
        if archived_expiry_matches(pending, attempt, records or {}):
            continue
        source = {**pending, "recovery": None if attempt is pending else attempt}
        if (not checkout_payment_closed(source)
                and not switch_closes_active_attempt(source)):
            return True
    return False


def _oda_paid_abort_matches(pending, attempt):
    """A paid result observed during an abort must belong to this attempt."""
    abort = attempt.get('payment_abort') or {}
    closure = abort.get('closure') or {}
    order_id = pending.get('unpaid_order_id')
    if (abort.get('confirmation_id') != attempt.get('confirmation_id')
            or closure.get('status') != 'paid'
            or attempt is not pending and attempt.get('order_id') != order_id):
        return False
    method = review_method(pending, attempt)
    if method == 'saved_card':
        context = attempt.get('authentication_context') or {}
        return (closure.get('source') == 'oda_three_ds'
                and closure.get('terminal_status') == 'checkout-payment-success'
                and closure.get('order_id') == order_id
                and closure.get('payment_id') == context.get('payment_id'))
    if method == 'vipps':
        context = attempt.get('vipps_request_context') or {}
        return (closure.get('terminal_status') == 'ACCEPTED'
                and closure.get('gateway_url_digest') == context.get('gateway_url_digest')
                and isinstance(closure.get('payment_id'), str) and bool(closure['payment_id'])
                and context.get('order_id') == order_id)
    return False


def oda_page_bound_before_retry(pending, *, vipps_observation, owner_payment_completed):
    """Should a retry-page binding still prevent confirmation from paid tracking?

    A preview leaves its parent active for this decision.
    Removing this restriction still requires separate receipt and order checks.
    """
    if pending.get('unpaid_order_binding_source') != 'oda_retry_available_page' or owner_payment_completed:
        return False
    child = pending.get('recovery') or {}
    dispatched = bool(child and child.get('status') != 'awaiting_confirmation')
    order_id = pending.get('unpaid_order_id')
    same_order_dispatch = (
        dispatched
        and child.get('payment_action') == 'same_order_payment'
        and child.get('order_id') == order_id
        and (child.get('browser_review') or {}).get('order_id') == order_id
    )
    context = child.get('vipps_request_context')
    approved_retry = (
        isinstance(context, Mapping)
        and context.get('order_id') == child.get('order_id') == order_id
        and child.get('vipps_request_status') in {'dispatching', 'sent'}
        and isinstance(child.get('owner_vipps_approval_completed_at'), str)
        and bool(child['owner_vipps_approval_completed_at'])
        and vipps_observation != 'expired'
    )
    attempt = child if dispatched else pending
    return not (same_order_dispatch or approved_retry or _oda_paid_abort_matches(pending, attempt))


@dataclass(frozen=True)
class OdaTrackingConflict:
    page_status: str
    merchant_payable: bool


def oda_tracking_conflict(page, *, require_started_page):
    """Classify one exact order-page read against coarse paid tracking.

    The legacy read can establish a conflict only. A separate same-order
    read can establish a payable page for further review.
    """
    status = page.get('status')
    if require_started_page:
        if page.get('payment_started_page') is True:
            return OdaTrackingConflict(str(status or 'unknown'), merchant_payable=False)
    elif status in {'retry_available', 'payment_started'}:
        return OdaTrackingConflict(str(status), merchant_payable=True)
    return None


def _confirmation_deadline(attempt):
    try:
        expiry = datetime.fromisoformat(attempt.get('expires_at'))
    except (ValueError, TypeError):
        return None
    return expiry if expiry.tzinfo is not None else None


def confirmation_deadline_expired(attempt, instant):
    """Authorization requires a known, future deadline."""
    expiry = _confirmation_deadline(attempt)
    return expiry is None or instant >= expiry


def can_discard_expired_review(attempt, instant):
    """Automatic cleanup needs positive evidence that an undispatched review elapsed."""
    if not isinstance(attempt, Mapping) or attempt.get('status') != 'awaiting_confirmation':
        return False
    expiry = _confirmation_deadline(attempt)
    return expiry is not None and instant >= expiry


def review_expired(attempt, now=None):
    return (isinstance(attempt, Mapping) and attempt.get('status') == 'awaiting_confirmation'
            and confirmation_deadline_expired(attempt, now or datetime.now(timezone.utc)))


def oda_retirement_review(pending, instant, *, delivered=False):
    """Elapsed delivery changes guidance only. Retirement still requires fresh merchant proof."""
    if (pending.get("status") not in {"clicking", "uncertain", "awaiting_user_payment"}
            or any(pending.get(key) for key in ("order_change", "occurrence", "automatic_checkout", "scheduler_context"))):
        return None
    attempt = current_review(pending)
    token = attempt.get("confirmation_id")
    if not isinstance(token, str) or not token:
        return None
    if not delivered:
        if attempt.get("status") == "awaiting_confirmation":
            return None
        slot = (((pending.get("summary") or {}).get("delivery") or {}).get("slot") or {})
        if not isinstance(slot, Mapping):
            return None
        try:
            end = datetime.fromisoformat(slot.get("end_at"))
        except (TypeError, ValueError):
            return None
        if end.tzinfo is None or instant.tzinfo is None or instant < end:
            return None
    # Retirement counts all new orders unless the payment names one. An
    # excluded receipt can leave one candidate, too few for local closure.
    if (attempt is pending and len((pending.get("closure_history") or {}).get("seen", [])) > 1
            and len(pending.get("retail_candidate_ids", [])) == 1
            and not (pending.get("vipps_request_context") or {}).get("pay_response_order_id")):
        return {"operation": "checkout", "action": "reconcile", "confirmation_id": token,
                "reason": "Several new orders were seen but only one remains a possible match. "
                          "Preserve this checkout. Reconcile when new payment or receipt evidence "
                          "is available. Do not pay again."}
    return {"operation": "checkout", "action": "review_retirement", "confirmation_id": token,
            "reason": "Inspect the original order and delivery evidence without submitting again. "
                      "Payment is unresolved. Only an explicit owner instruction can close the local attempt."}


def meny_retry_decision(pending, instant, *, receipt, candidates, matching_order,
                        owner_accepts_risk):
    """A local deadline permits review. It cannot establish a bank outcome."""
    payment_deadline = pending.get('payment_expires_at')
    if (receipt or candidates > 1 or matching_order or pending.get('order_change')
            or pending.get('status') not in {'awaiting_user_payment', 'uncertain'}
            or pending.get('status') == 'uncertain' and not payment_deadline):
        return 'hold'
    deadline = _confirmation_deadline({'expires_at': payment_deadline or pending.get('expires_at')})
    if not deadline or instant < deadline:
        return 'hold'
    if not pending.get('meny_unresolved_handoff'):
        return 'fresh_review'
    return 'owner_retry' if owner_accepts_risk and pending.get('meny_retry_offered_at') else 'ask_once'

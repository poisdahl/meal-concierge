"""Pure selectors for a checkout's current review; not dispatch/closure proof."""
from collections.abc import Mapping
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

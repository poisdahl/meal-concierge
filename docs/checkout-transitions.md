# Checkout and recovery decisions

The managed service owns one household journal. The browser operation lock
serializes work in the merchant session. The state lock protects a shorter
read, comparison and durable write. An observation made while the state lock
is released can be stale by the time it is used. Compare the current journal
again before claiming a write. Keep merchant calls outside that state lock.

## Managed checkout

| Entry point in `order_operations.py` | Evidence and durable transition | What may happen next |
| --- | --- | --- |
| `_checkout_confirm` | Check the supplied occurrence and confirmation against the pending or completed purchase. Under the browser lock, compare the frozen review, cart plan, payment preference and applicable scheduler and calendar constraints under the state lock. Claim `clicking` before submission. | The provider rechecks the exact review. The callback checks current cart and delivery on Oda and Mathem. MENY verifies the checkout in its own browser session. |
| `_supersede_cancellation_review` | Close a verified independent cancellation preview as `not_dispatched` and retain its original target and result. For an expired Oda preview tied to the checkout, verify the attempt, target, checkout digest and any addition before closing it under both locks. | A live bound preview, attempted cancellation or unrecognized record still requires resolution. A replay with a different target fails. |
| Provider callbacks | Record payment or authentication context against the claimed attempt. Retain the Vipps gateway and record the request attempt before requesting the phone notification. | A failed read after dispatch leaves the journal available for reconciliation. A proven pre-dispatch stop can take the provider's existing release path. |
| `_checkout_reconcile_unlocked` | Recheck the exact merchant identity, order contents and fulfillment evidence. Compare the journal under the state lock before finalizing. | A confirmed receipt closes the attempt and protects the result against replay. A stale payment page, ambiguous match or lost reply alone cannot establish success or failure. |
| `_checkout_recovery_prepare_unlocked` | For an identified new order, inspect the same order, account, goods, delivery and amounts. Keep the preceding dispatch when replacing a review. | A new review requires its own confirmation. Discarding an unused recovery review restores the previous attempt. |
| `_checkout_recovery_confirm` | Under the browser lock, check the review, diet, target and dispatch eligibility. Check retained Oda payment evidence before entering the provider submission. The provider callback repeats the local guard under the state lock and commits the dispatch claim. | Do not navigate to a payment tab inside the callback. The provider must retain the reviewed submission page through the click. |
| `_checkout_retire_attempt` | A read-only review binds the current interactive Oda journal and delivered evidence. Local retirement repeats the merchant reads under the browser lock and rechecks the original and archived attempts under the state lock. | Explicit owner instructions and both matching digests are required. Retain the discrepancy and previous evidence. The receipt prevents recovery of that order and leaves payment unknown. |
| `_meny_matching_late_orders` and [MENY review](../meny_order_review.py) | Retain observed confirmation IDs before navigation. After expiry, compare a single changed receipt with the original interactive attempt. Repeat reads and recheck both digests on explicit owner instruction. | Link the order or set aside that exact observation locally. A captured checkout receipt cannot be dismissed as unrelated. No decision proves payment or authorizes a retry. |

## Managed Oda and Mathem receipts

[Order history](../retail_history.py) establishes the pre-checkout
baseline. [Order evidence](../retail_order_evidence.py) excludes previous
receipts and cancellation targets and checks merchant identities. Before
reading the order details, the service saves candidate IDs. A fully
different delivery date or a complete basket with no products in common
can rule out a competing order. Missing goods, changed prices or a lost
detail read leave the ID pending. A previously observed unpaid candidate
must still agree with new evidence. An exact payment response can identify
the order independently of a changing list.

The service verifies explicit product IDs, quantities, counts, currency,
total, delivery slot and address. For a potentially accepted order the
browser independently checks the receipt against the reviewed account.
Signed credits remain limited to the owner-reviewed retirement path.
See [attribution tests](../tests/test_retail_checkout_attribution.py)
and [first payment observations](../tests/test_oda_checkout_identity.py).

The same state comparison protects candidate IDs from a rejected page.
They are warnings only. An unreadable identity or candidate overflow
records ambiguity before the error returns. Preparation and read-only
retirement reviews never publish candidates. An independent order number
from the original payment can resolve ambiguity when no bound target
conflicts. Never clear it merely because one candidate remains.
Older first pages can omit identical purchases. A continuation marker or
a full page without an end marker requires independent payment evidence.
The same hold applies to recovery, cancellation and retirement.

The [recovery summary](../retail_order_evidence.py) uses the current
checkout and its linked receipts. Both workflow guidance and reconciliation
use the [payment decisions](../payment_attempts.py) for approval and
outstanding dispatches. The browser reads and durable updates remain in
`OrderOperations`. Only explicit reconciliation can look past a superseded
receipt after a matching discard restored the original dispatch. A new
observation on an archived request must match the saved checkout and
protected receipt under the state lock before its expiry can be recorded.
See [restart and replay tests](../tests/test_checkout_recovery_guidance.py).

## Managed Oda closure without attribution

An original interactive Vipps checkout can have several matching
delivered receipts and no independent order number. Before requesting
mobile approval for such an unbound new order, the service starts a
separate history of possible order numbers and requires a v18 reader.
Reconciliation may narrow the current candidate list. The closure history
remembers earlier candidates, including those seen in separate order lookups,
rejected recovery and retirement reviews, and before failed reads.
An unreadable identity or overflow of the 400-candidate limit leaves the
history incomplete. An older checkout cannot recover missing history by
upgrading or rereading a shorter list.

* `review_unattributed_closure` takes the exact current confirmation. The
  service requires a complete baseline and at least two matching delivered
  receipts. Verified exclusions for another delivery date or a disjoint
  basket remain part of the reviewed evidence. The original Vipps request
  must show `ACCEPTED`, `REJECTED`, `FAILED` or `TIMEOUT` without a payment
  order number. The service rechecks the retained native responses for a
  single payment on the original tab. Missing, tied or contradictory
  observations block closure. An active request, loss of the original tab, elapsed time,
  missing receipts or conflicting evidence keeps the checkout pending.
* `close_unattributed` requires explicit owner instructions and the
  checkout and review digests. Under the browser lock the service repeats
  the native Vipps check and the checks for the same set of orders,
  including the exclusions. Under the state lock it verifies
  the saved checkout, archives the evidence, records the replay result
  and clears the pending attempt together.

No candidate becomes the selected order. The local result leaves payment
unknown and prevents a retry. Later checkouts cannot use the candidates
as new receipts, reuse the same bound menu, repeat the basket or repurchase
the same recurring occurrence. An Oda addition to another order also checks
the staged basket at preparation, locked save and confirmation. It does
not consume the saved menu plan. Closing the attempt never initiates merchant
changes, purchase follow-up or scheduling.
See the [operator instructions](reference.md#closing-an-oda-checkout-without-attribution),
[closure and replay tests](../tests/test_unattributed_closure.py),
[native evidence tests](../tests/test_unattributed_native.py) and
[MCP tests](../tests/test_unattributed_mcp.py).

## Oda new-order replacement

The two tracking conflict checks in `payment_attempts.py` have different
inputs. The first needs a payment-started page. If it records a conflict,
skip the second read. Otherwise the second can use a fresh payable status.
The service still controls both reads and the subsequent journal write.
See [the synthetic tracking cases](../tests/test_oda_paid_tracking.py).

| Evidence | Decision |
| --- | --- |
| A retained Vipps request currently reads as sent | Block replacement by card or Vipps. Reconcile the retained attempt. |
| Native acceptance, a paid closure or an exact owner completion report | Retain the evidence across restart. Check archived attempts tied to the original confirmation and the same order, including after an intervening failure. Block replacement even if the tab disappears. Verify the order separately. |
| Recorded mobile dispatch, fresh observation unknown | Preserve the request and suppress ordinary retry. Only an explicit switch to a saved card may proceed to a fresh review of that same payable order with a warning. Check again before dispatch. |
| Native decline after an explicit card switch | A fresh explicit request for the same card can produce a warned review after verifying the declines and checking the original mobile requests. No unresolved card may remain. A separate confirmation rechecks the requests before dispatch. |
| Legacy sent label without a dispatch timestamp | Preserve the ambiguous attempt. Require the existing exact same-order merchant checks for a new review. |
| A local timer elapsed or an old journal says expired without matching provider evidence | Recheck the payment. Elapsed time cannot prove closure. |

This table covers the managed new-order path. Additions, delivery changes,
MENY retries, native host dispatch and manual checkout have distinct merchant
evidence and recovery rules. Keep their dispatch mechanisms separate. Share
decisions only where the inputs and consequences match.

## Verification boundaries

Exercise a successful transition, lost response, restart, replay and changed
target. Assert the number of provider calls and the stored journal as well
as the reply. Start with `tests/test_checkout_cancellation_boundaries.py`,
`tests/test_payment_recovery.py` and `tests/test_payment_switch.py`.
These synthetic tests model the adapters. They cannot establish the live
merchant's settlement timing or eliminate a change after the last observation.

For the incremental extraction plan see
[checkout transition extraction](proposals/checkout-transition-extraction.md).
See also the [host parity matrix](host-parity.md) and
[household growth benchmark](household-growth.md).

# Meal Concierge technical reference

For everyday use, see the [user guide](usage.md); for setup, see the
[installation guide](runtime.md). This developer and advanced-agent reference
contains provider behavior, advanced configuration, data contracts and recovery
details. Run shell examples from the repository root.

## Contents

- [Message presentation](#message-presentation)
- [Provider support](#provider-support)
- [Upgrade and confirmation details](#upgrade-and-confirmation-details)
- [First-run configuration](#first-run-configuration)
- [Product observations and bounded selection](#product-observations-and-bounded-selection)
- [Delivery prices and selection](#delivery-prices-and-selection)
- [Manual cart goods during a weekly menu](#manual-cart-goods-during-a-weekly-menu)
- [Provider login and startup](#provider-login-and-startup)
- [Recipe import sources and retained legacy connections](#recipe-import-sources-and-retained-legacy-connections)
- [Private recipe bank](#private-recipe-bank)
- [Deterministic weekly-menu planning](#deterministic-weekly-menu-planning)
- [Natural-language workflow](#natural-language-workflow)
- [State and safety](#state-and-safety)
- [Explicit menu cost comparison](#explicit-menu-cost-comparison)
- [Exact meal slots and remaining-week replanning](#exact-meal-slots-and-remaining-week-replanning)
- [Explicit planning feedback](#explicit-planning-feedback)
- [Deliberate batch leftovers](#deliberate-batch-leftovers)
- [Explicit recipe-library copy](#explicit-recipe-library-copy)
- [Complete household workflow](#complete-household-workflow)

## Message presentation

The installer copies the shared Meal Concierge skill. Its
[conversation guidance](../skill/SKILL.md#guide-the-conversation) explains how
to present choices in the user’s language and when to ask for confirmation.
Use numbered text choices in ordinary messages and the host’s own choice
fields when using a supported question tool.

The host determines which formatting, controls and attachments reach the
recipient. For recipe text, PDFs and images, follow the
[delivery guide](recipe-delivery.md) for that agent and destination.

Before claiming a destination is verified, exercise its real delivery path in
a sandbox/test conversation, or an explicitly authorized recipient conversation:

- A short cart update: distinguish package count/size and update/whole-cart
  totals; check a known cart link and product names containing `&`, `_`, `(`,
  `)`, `*` and Norwegian characters.
- A seven-day menu: retain dates, portions and recipe links through wrapping,
  any message splitting and the recipient's narrow/mobile view.
- A partial or uncertain result: keep the unresolved product, unknown price or
  pending payment action visible without claiming complete success.

Inspect the received message, including link labels/targets and any raw markup.
Instruction review and local package tests do not establish end-to-end channel
compatibility. Fall back to simple text when a richer feature is unverified.

## Provider support

| Capability | Oda | Mathem | MENY |
|---|---|---|---|
| Product and recipe search | Store connection | Store connection | Logged-in browser |
| Read, change and active-menu sync cart | Store connection | Store connection | Logged-in browser |
| Product favorites, recurring items and menus | Local | Local | Local |
| Delivery selection / read and track orders | Yes | Yes | Yes |
| Add, reduce or cancel goods / move an existing order | When the current order permits it | When the current order permits it | When the current order permits it |
| Protected checkout | Dedicated browser; saved card or Vipps | Dedicated browser; saved card | Dedicated browser; Vipps |

All three stores use the configured fresh or standing authorization policy and
reconcile uncertain outcomes before another attempt.

The table describes managed store runtimes. On a Dot, Oda and Mathem use their
respective ChatGPT apps and signed-in browser sessions. MENY uses the Dot’s
cloud browser for shopping. Each store supports a different set of order
changes. [Dots store capabilities](dots.md#store-availability)

Oda and Mathem share their retail connection and checkout implementation, with
separate accounts, currencies and store-specific payment controls. Mathem uses `provider="mathem"`, `https://www.mathem.se/mcp` and the separate
provider OAuth registration `mathem-weekly`. The `retail_mcp.RetailMcpClient`
transport supports Oda and Mathem; endpoint, OAuth token/client/metadata files,
operation lock, product identities, recipe sources and delivery references remain bound to the selected provider.
No Oda token is reused and redirects outside the configured origin are rejected.
The shared client is not a general adapter for arbitrary MCP stores; MENY uses
its own browser client. `oda.py` remains a compatibility entrypoint for the
shipped read-only preflight command; new imports use `retail_mcp`.
The service checks the required tools through authenticated `initialize` and
`tools/list` at startup. Missing tools or changed response shapes fail explicitly.

The direct Oda client accepts page sizes of 1–20 for product search, recipe
search and order history. Product search defaults to five results per query.
The managed client, the Dots Oda plugin path and Duet's Oda connector
recognize both the older camelCase fields and Oda MCP 2.7's snake_case
response fields. They reject duplicate aliases. When a 2.7 search
returns extra products, each path validates up to 40 rows per query, rejects
larger replies and shows only the requested window in provider order.
An abbreviated page reports `scope.truncated` and `scope.has_more`.
For an explicit request in a private Oda product search on these paths, set
`action=products` and `include_previously_bought=true`. The default is false.
The optional boolean `previously_bought` describes one product on the connected
account. Missing, malformed or conflicting signals are omitted. This local
display option leaves ranking and shopping plans unchanged. The marker
appears only on the fresh response. Receipts and replays omit it. The host
determines the chat context, so use this option only in a private session.
Checkout and payment take place in Oda's shop.
[Oda MCP specification](https://oda.com/mcp/manifest/)

Mathem prices are SEK; exact decimal prices and kronor displays are accepted,
while estimated/from prices remain unavailable. Swedish `st` package counts
normalize to the same package units used by the planner. Delivery references
have the form `mathem:YYYY-MM-DD:ID`; selection sends the numeric provider ID,
then verifies the selected slot from MCP and its ID in the cart. It does not
parse Swedish delivery labels with Oda's Norwegian text parser.

Mathem guarded saved-card checkout uses its dedicated browser and normal
`prepare`/`confirm`/`submit`/`reconcile` journal. The selected MCP address reference
must match the authenticated browser account before each review. The checkout
must match every product/quantity, selected delivery, address, saved card and
exact SEK fee row. The final browser turn checks those visible values again;
the native callback rechecks cart/delivery and the authorization before dispatch.
The observed `Du sparar` row reduces the product subtotal. The separate
`Gratis leverans` credit offsets gross delivery while the selected slot reports
its net price. Review preserves both in `discount_breakdown`; the final browser
check binds their allocation as well as the aggregate discount and total.
Other unverified discounts/deposits stop checkout.

Supported Oda and Mathem installations always record the same locally validated
browser executables. Missing or invalid executables stop service startup before
it takes data/browser ownership. Older Mathem runtimes may still return a manual
cart handoff until they follow the documented browser preflight and update path;
that legacy fallback is not a supported new installation. Scheduled checkout
requires its existing amount/delivery/confirmation/dietary gates plus the
configured, authenticated browser; installation does not log it in. Missing
login, account binding or a selected saved card stops checkout until those
prerequisites are resolved.
Existing-order additions begin with the exact modifiable order and independently
bound receipt account/address. The staged cart inherits that order's delivery;
it must not create a new delivery reservation or fall back to a new order.
The review binds original/added/combined quantities and SEK amounts. It reports
unavailable fee components as unknown instead of using new-order fee rules.
Reductions use Mathem's separate removal page and the same protected
`remove_prepare` / `remove_confirm` / `remove_reconcile` lifecycle as Oda. The
review binds exact remaining quantities, product prices and expected credit;
reconciliation verifies the resulting quantities, merchant total, delivery and
account without claiming that a bank refund has settled. Cancellation separately
verifies the same order, receipt, current modifiability and Swedish confirmation
dialog. Delivery changes use the bound original-order checkout and the shared
full-total authorization rule below. The selected slot price alone never
establishes the final order price or payment due. Missing original/final totals
or unavailable dates stop the change. A reduction requires an active order for
which the store currently exposes removal.

Oda and Mathem MCP receipts omit the address. Their shared browser receipt
checks read the exact order page after a potentially accepted result and verify
its visible order reference and receipt address. Reconciliation also matches
MCP currency, products, total, delivery window and fulfillable tracking state. A
missing or unreadable receipt keeps the attempt uncertain and never authorizes
another payment. While unpaid, reconciliation leaves the payment/challenge
page in place. Repeated confirmation/reconciliation uses the original journal.

The original dispatch observes the native 3D Secure transition and retains its
tab/payment identity privately with the pending attempt. A visible bank
challenge returns `authentication_required=true`, `awaiting_user_payment=true`
and `authentication_mode="bank_ui"` when the payment may proceed. A recorded
approval or conflicting order evidence keeps both flags false even if
`authentication_status` still reports a challenge. In that case the agent
must not select a bank app. Otherwise the user approves in their own bank app or
the existing bank page, then reconciles the same `confirmation_id`. Hidden
fingerprinting alone does not establish a user action. `authentication_status`
is `challenge`, `awaiting_outcome` or `unavailable`; all preserve an unconfirmed
attempt and disable recovery preparation. Losing the tab, browser or observation
does not authorize another payment. A recovery challenge retains its effective
payment method and summary. Confirmed merchant goods, amount and tracking still
determine success. No BankID password is accepted. National-ID entry, if needed,
belongs directly in the verified bank UI and is not a tool/profile field. Access
to that exact dedicated browser must be established separately; a general
shopping-browser viewer is insufficient.

Checkout `authenticate` takes the exact current authentication `confirmation_id`.
It can select the observed Bank Norwegian Appen method once on the retained
challenge, including a dispatched recovery. The user still approves in the app.
The selection marker is saved before the click; crashes, lost responses and
restarts never repeat it. This limited chooser uses Node.js's built-in WebSocket
client and the existing browser's local CDP endpoint because native
agent-browser 0.33.1 cannot select the observed cross-origin iframe. Missing
Node or an unsupported chooser leaves the payment waiting for user action.
The helper reads no input values or accessibility tree. It rejects credential
fields, visible inputs and nested frames before reading chooser text. The
observed invisible checkboxes and optional `Avbryt` link remain untouched.
It performs no BankID or bank-account operation.

Recovery capture ignores the old retry failure page while waiting for the new
payment transition. A missing transition preserves the dispatched saved-card
attempt as unresolved, including after restart; it never authorizes repayment.

A late Mathem original-payment failure can be resolved on the retained tab.
The visible failed retry page and original payment's native GET response must
identify the same unpaid order. For a new order, its goods, amount and delivery
must match the review. For an addition, the exact order and change IDs must agree
in both sources, tracking must be `unpaid_order_change`, and the original paid
base must remain unchanged. Only that terminal evidence enables a fresh recovery
review. Delivery changes are excluded from this late-failure resolver. A current
Mathem new-order or addition recovery can also resolve its own terminal failure.
Its retained native payment must identify the original order; an addition must
also identify the original change and pass the unchanged paid-base checks.
A new-order recovery still requires the same unpaid goods, amount and delivery.
The authentication context and original history remain
recorded; missing observation alone still leaves the outcome unknown.

For Mathem new-order recovery, the retry can omit an original positive delivery
row and its equal negative delivery credit only when the original selected
quote was explicitly zero, no product discount exists, and all other amounts
and the total remain identical. The recovery summary shows the actual retry
rows; the original review remains intact. This does not permit a price change.

Oda and Mathem retain an uncertain checkout/addition for reconciliation.
For one identified unpaid **new order**, `checkout` with `action="prepare"`
and `recovery=true` inspects the merchant's retry review without sending payment.
The original merchant order must match the frozen goods, quantities, total and
delivery; the browser independently checks the original account/address and fee
rows. An unpaid tracking status alone does not prove a terminal payment failure.
A missing or inconsistent merchant retry review stops preparation.

For a new managed Oda or Mathem checkout the service records the order
history before submission. It follows explicit continuation markers under
the same deadline, up to 20 pages of 20 orders. Incomplete or overlapping
pages stop preparation. A receipt already recorded locally cannot become
a new purchase when it reappears in history. If two orders could match,
or the details of a competing order are unavailable, reconcile the same
attempt. A restart or a shorter history does not resolve the conflict.
If a page fails validation after submission, the service retains readable
candidate IDs before returning the error. A row with an unreadable identity
or more than 400 outstanding candidates leaves an ambiguity warning. A
later short list alone cannot establish which order belongs to this attempt.
Only an explicit `orderNumber` or `order_number` identifies a listed receipt.
An internal `id` may refer to a different record. Older open attempts with
incomplete pre-checkout history need independent payment evidence. An
unpaid order number inferred from a list cannot rule out an older purchase.

An Oda checkout can retain the order number from its original Vipps payment
response before requesting mobile approval. This requires a single new
response on the checkout tab that matches the exact Vipps redirect. The
order number constrains later reads. It gives no authority to pay again
and does not establish acceptance. A missing response leaves the original
payment pending for reconciliation. For both saved cards and Vipps, a
payable order page prevents confirmation from coarse paid tracking.
Even a fulfilled receipt can belong to a separate purchase while an
unidentified mobile request remains open. Reconcile for the original
payment's order number or recorded approval and matching merchant evidence.

For an Oda new order the service checks retained Vipps requests before
preparing a replacement and again before entering payment submission. A
currently active request, observed approval or exact owner completion report
blocks both another Vipps request and a card replacement. Reconcile the
original order when `payment_replacement_blocked=true`. Approval alone cannot
confirm the order. A native acceptance or completion report survives loss of
the payment tab and restart. A recorded mobile dispatch followed by loss
of the payment tab keeps the ordinary retry blocked. Elapsed time cannot
establish closure. For an explicit request to switch to a saved card,
`switch_payment` can prepare a fresh review of the same verified payable
order. If the first request may still be open, show the warning and never
approve both. An active request or recorded approval still blocks dispatch.
After a verified decline of that card, a new explicit `switch_payment`
request for the same card and current confirmation can prepare another
warned review. Each review needs separate confirmation. A missing card
response, an earlier unresolved card or a different card blocks this path.
Discarding an unused switch may restore an earlier payment. Reconcile the
restored confirmation to read the merchant again. Confirming that reference
again only returns the protected result.

If a card switch stopped before submission, an explicit reconciliation of
the original can observe a terminal rejection, failure or timeout on the
one archived Vipps request. A matching gateway, amount and order are
required. A local timeout has no effect. A later active payment or approval
blocks a new payment. A lost response to a card submission still requires
reconciliation. Expiry of the old mobile request cannot close that card
payment.
See the [checkout transition map](checkout-transitions.md).

Oda's tracking result can temporarily conflict with its exact order page. When
the owner identifies the exact order as `Betaling påbegynt`, pass that `order_id` only
with `action="prepare", recovery=true`, the original `confirmation_id`, and
`vipps_request_not_received=true` only after the owner reports no request in
their Vipps app. Recovery remains blocked unless the
dedicated browser independently verifies the exact Oda order URL, status,
receipt link, the provider exposes exactly one order absent from the pre-checkout
baseline, and the same-order retry route reproduces the frozen order,
account/address, delivery, total, fee rows and Vipps choice. A visible exact
`Betal` link is accepted but is not required when the order page still has the
unique payment-started identity and that direct retry review succeeds. Only
`paid_and_modifiable` or `paid_and_not_modifiable` may be treated as a conflicting
coarse tracking result; picking, shipping, delivery and cancellation remain
terminal. The owner's exact selection
identifies the target; provider evidence must independently make it unique and
matching. A user report alone is insufficient, and an active or explicitly
unknown recorded Vipps request remains locked.
Recovery does not create another order.
If an exact recovery stops before recording any Vipps request context,
attempt timestamp or sent marker, the owner may report the still-absent phone
request with `action="reconcile"`, that recovery's fresh `confirmation_id` and
`vipps_request_not_received=true`. This classifies the attempt as not sent only
when tracking still says `unpaid_order`, or the narrowly verified
payment-started tracking conflict remains, and the browser again verifies the
exact same-order retry surface. Any dispatch context, attempted-request
timestamp, sent marker, fulfillment status or missing retry review keeps the
attempt locked.
After that exact recovery sends a Vipps request, a conflicting Oda paid status
does not by itself confirm the order. Reconcile with
`vipps_approval_completed=true` only after the owner reports completing that
exact phone approval. The flag is accepted only for the matching dispatched
recovery confirmation, is retained with that attempt, and still cannot override
an expired Vipps page. Later picking, shipping or delivery is independent
terminal fulfillment evidence.

The default method is the original `checkout_payment`. An explicitly authorized
`checkout_payment` override selects an existing supported method for this
recovery alone and leaves household preferences unchanged. Review the returned
payment and actual dietary findings, then use `action="confirm"` with the fresh
recovery `confirmation_id`. The final click revalidates the review and merchant
target. After dispatch, use `action="reconcile"` on this retained attempt,
including after a lost response or restart; the prior failure never authorizes
another payment. Original and recovery IDs resolve to the same confirmed result.
Store/device approvals remain external and must not be inferred from an
unconfirmed response.

Oda's hosted payment redirect uses the remaining bounded checkout operation
time while reserving enough time to verify and submit the hosted phone form.

For Oda/Vipps, the final reviewed checkout is followed through its one controlled
click and same browser tab to a credential-free HTTPS page. The hosted page must
show Oda, the exact total and one usable phone form before the configured phone
is filled. Its exact current URL and submit control are frozen and rechecked,
and the dispatch journal is durable before the one hosted submit click. This
does not depend on a payment provider domain, button language, Oda response
body, HAR capture or internal checkout endpoint.

Oda can expose the new order after the hosted page is ready. New-order dispatch
therefore records no speculative order ID. Reconciliation considers only
post-baseline orders whose exact detail and tracking identities, goods, total,
delivery and address match the reviewed checkout, then persists the single
match for payment recovery. Unrelated concurrent orders are ignored; multiple
matching orders remain ambiguous and cannot be retried. An existing-order
recovery still binds that exact order before opening its hosted payment form.

Mathem addition recovery requires a retry target captured from the original
revalidated payment dispatch: the same active browser tab must show the native
payment-failed article and exact original order/change URL. That evidence is
persisted with the original frozen addition. A later discovered retry URL alone
cannot supply the missing binding. Fresh preparation also requires
`unpaid_order_change`, unchanged paid base goods/total, the original account,
address, delivery and card, and an unchanged native review. Missing capture,
ambiguous outcome or an unresolved dispatched recovery permits reconciliation only.
A positively failed current Mathem new-order or addition recovery may receive another fresh review.
Only after that review succeeds does Application archive the complete failed
attempt privately and replace it with a new confirmation. Its old confirmation
permanently replays a failed result and cannot confirm, authenticate or reconcile
the newer payment. A fresh required notice is bound to the new confirmation;
the original failed payment and any earlier notices do not authorize dispatch.

The addition's goods amount and payment-button amount must equal the original
payable. Mathem's overview total is a separate field; when it differs,
`merchant_summary_total` discloses it in the review and required notice. Both
amounts and all displayed fee rows are frozen and rechecked before payment.
No rounding tolerance or inferred fee replaces the actual payment-button amount.
If the owner has already completed the payment, ordinary reconciliation records
that result and clears the original attempt; it does not submit again.

MENY does not document a public customer API or MCP service. Its adapter uses
the logged-in website's visible controls and exact `meny.no` product paths
rather than private web endpoints. The service requires a persistent MENY login
so store, lists, offers, cart and orders all belong to the intended account.
MENY connection readiness records the last explicit provider probe. A successful
household operation, including a local ingredient update or replayed checkout
result, does not establish a verified connection. Ordinary provider reads also
leave that connection evidence unchanged. When readiness is unavailable or login
is required, normal service status runs the existing guarded probe; it skips the
probe while an unresolved checkout or uncertain cart write needs reconciliation.
Connection readiness does not establish checkout or payment readiness.
MENY checkout requires home delivery and Vipps as the payment method. Prepare
verifies the unchanged cart, reviewed amounts, delivery window and selected
Vipps method. Confirm submits once: an actual Vipps request requires phone
approval, while an existing-order update can return an authenticated receipt
without another phone approval step. Reconcile verifies the exact new or updated
MENY order. These outcomes do not establish bank settlement. Anonymous MENY mode
is not supported. For Oda and MENY, the private `vipps_phone_number` binds the
configured household recipient only on Vipps's own handoff page. It is never
returned by status, written to state or included in application logs.

Before the payment click, each MENY line is bound to its exact product path.
MENY's completed-order view omits those paths, so reconciliation uses the
unique displayed product-and-package identity plus quantity and fails closed
if two different paths share that identity.

## Upgrade and confirmation details

Use the [standalone installer/update guide](runtime.md) for native service
ownership, exact existing-path adoption, full offline backup and failed-upgrade
recovery. Installation does not perform provider login or prompt for payment
configuration. Oda and MENY require the private `vipps_phone_number` in their
config before a Vipps checkout can dispatch.

JSON and SQLite migrations run offline. Clean state is v15. Existing v6
households gain `delivery.strategy="keep_selected"`, while new installations
use `"cheapest"`. Preserve original operation identities and latest outcome
journals. Do not restore old journals over possible external effects.

When the managed service first writes a manual delivery claim, a pending
MENY order check, an owner decision on a changed MENY receipt or a local
Oda retirement, it saves v16 with
`requires_managed_recovery=true` in the same transaction. This prevents
older readers from ignoring unresolved work or replay protection. The
minimum version remains in effect after resolution, including when a
dispatch was proven unsent. Keep only one active service on a household.
Managed Oda and Mathem households move to v17 when the service first
records a payment response order number or possible checkout orders.
This prevents a v16 reader from overlooking a competing receipt.
Managed Oda moves to v18 when the service records an original Vipps
dispatch without a bound order number for an eligible interactive checkout.
That reader preserves the candidate history and duplicate purchase checks
for [local closure without attribution](#closing-an-oda-checkout-without-attribution).
Older attempts do not gain this evidence on upgrade. The minimum reader
never decreases, even after confirmation or local closure. Use a build
supporting the stored version for backup recovery. Native registers and
other households continue to use the common v15 format.

An error response during shopping can carry `outcome: "unknown"` when an
unresolved cart, manual reservation, checkout, cancellation or order-change journal remains. MCP and
CLI expose `status: "outcome_unknown"`; read status and reconcile the original
attempt before another write. The error does not clear or retry that journal.

Oda and Mathem preparation defaults to estimate mode through the service as
well as MCP. Within an explicitly approved scope, known regular single-product
covering packs can be compared by dietary fit and merchandise cost even when
deposits are unknown. Every scoped candidate must be observable; final payable
costs remain unknown. Fixed coverage over twice the need and explicitly chosen
extra packages carry `quantity_warnings` for the agent to review, without
changing the canonical need or inventing stock.

Current clients use the health probe's service monotonic clock to attach an
admission deadline. A request that expires while waiting for a service operation
lock is rejected before it starts. Once admitted, journal writes and required
reconciliation finish even if the caller disconnects; a timeout never proves
that an admitted mutation failed. Older clients retain their existing protocol.

New installations use `"confirmation_policy": "fresh"`: Hermes prepares the
exact checkout or cancellation summary and asks once before dispatch. An owner
who wants a standing authorization can set the private config to
`"confirmation_policy": "standing"` and restart the service. A clear current
request to order, pay, check out or cancel then proceeds without another Hermes
confirmation, including when the freshly prepared amount changes. Requests to
preview or prepare remain read-only. This setting does not bypass approval
enforced by the store, payment provider (Vipps for MENY), bank, device or
platform, and an uncertain result is never retried automatically. Each standing
submit/cancel intent uses one explicit idempotency key. Reuse it only to
recover that same lost response; use a new key for a later user intent.

## First-run configuration

On first interactive use, read `setup show`. A planning household without a
saved store choice asks whether to connect Oda, MENY or Mathem, or continue
without a store. Reuse a choice the owner already made during installation.
Recording a choice in setup directs the agent to the host’s connection steps.
Verify a fresh store read after completing those steps.

Review the household, people, portions, diet, meal-plan settings and recipe
sources. A connected household also shows its confirmation policy and payment
choices. With `setup apply`, use `keep_current=true` to keep the settings, or
`keep_current=false` with the requested changes. The operation is idempotent,
and `setup rerun` makes the review available later. Provider credentials, API
keys, Vipps details and recipient addresses stay out of the setup exchange.
A non-interactive weekly run proceeds with the saved or default values and
leaves a pending `needs_review` status.

Setup returns brief guidance for each stage and a phrase for requesting a full
overview. `profile overview` returns effective household preferences, pantry
review, recurring goods, schedule and delivery formats; separate sender/delivery
status and library listings supply their detailed configuration. Proposed pantry
basics are not stock until accepted with `profile review_pantry`. That action
records the answered review date. Product prepare/get surfaces the next review;
a due check is a conversation prompt, never a purchase instruction.

`profile.update` and `setup.apply` replace supplied dietary lists. Keep all
existing restrictions when adding an item. To intentionally remove or change
an allergy, sensitivity, ambiguous allergy or sensitivity, or never-buy rule,
send `expected_diet_restrictions` alongside the changes. Copy both complete
current lists into its `rules` and `allergies_or_sensitivities` fields. A
stale expectation requires reading the current profile again. An explicit
profile reset still requires explicit paths.

Oda and MENY households start with the local bank and Oda/MENY switches enabled.
Mathem households start with the local bank and Mathem enabled. Discovery uses
only the selected store. A household without a store can use its local bank,
installed collections and configured recipe websites. Disable a source with the setup
tool, the profile tool, or a private `profile_overrides.recipes.sources` value.
To connect a managed household’s first store, stop its service and use the
installer’s [first-store procedure](runtime-reference.md#first-store-connection).
For a ChatGPT Dot, use the selected store's [foreground connection steps](dots.md#store-availability).
Change a managed service's confirmation policy in its private config and restart the service.

## General and retailer-tailored shopping lists

`meal_concierge_shopping_list` exposes `get`, `update`, `refresh`, `record_stock` and `match`.
`get` is a local read, including in `provider=none` mode. It derives the current
menu's requirements using the same portion/batch and recorded-pantry calculation
as product preparation. It preserves unresolved ingredients, without guessing
quantities. Pages contain at most 20 rows (`offset`, `limit`) and printable text.

Updates, refresh and matching require the current `list_ref`. `extra_items` replaces
personal additions with `{id, item, quantity?, unit?}` records; use the returned
`extra_id` as the input `id` when preserving an addition. `checked_items` maps
returned row `id`s to booleans. `refresh` acknowledges menu changes without
removing extras. Checks persist across restarts and explicit replanning, reopen
when required quantities change, and reset for a new independent menu. They do
not subtract stock, modify product plans or change carts. Record pantry facts
with `record_stock` using the current `stock_ref` and `stock_answers`, or with
`products.record_ingredients` using the exact menu and source positions.
Both paths check the combined limit of 512 decisions before saving.

Explicit `match` uses the existing guarded `products.prepare` with the saved
menu and `include_recurring=false`. It returns bounded `product_result`; read
more pages with `products.get`, and use returned product-review continuations.
Without a connection it returns the ordinary list and `not_configured`. Failed
catalog access does not remove the ordinary list. Personal extras, recurring
goods and delivery are excluded from the estimate; extras remain listed as
unmatched. Retailer suggestions are references for another physical shop, never
claims about that shop's prices or stock. Matching does not authorize ordering:
normal `products.apply`, cart, delivery and checkout contracts still apply.

## Product observations and bounded selection

Product search normalizes Oda, Mathem and MENY results into one bounded observation
shape while preserving the provider's exact `product_id`/`product_ref`. Each
product carries availability, an observation timestamp, display-only provider
text and, only when established exactly, package mass/volume/count and purchase
options. Merchandise price, a `fra` lower bound, mandatory product-level pant
and total payable are separate integer-øre fields. An exact displayed price or
unit price is therefore not necessarily an exact payable total: missing pant,
variable weight, unknown member eligibility and unsupported offer syntax all
stay unresolved. Comparable merchandise unit prices use exact fractions within
mass, volume or count; the display value is rounded to two decimal øre per
canonical unit using round-half-even. Oda `product_search` supplies merchandise
price and availability without product-level deposit or offer-term fields;
missing fields leave `total_payable_ore` and automatic offer use unavailable. MENY search cards likewise do not prove an exact pant amount or
that pant is absent. MENY keeps the signed-in search's ranking and availability.
When MENY's current search request identifies one fulfillment store, the
adapter can batch exact barcodes against that store's catalog. The catalog
must corroborate the card's product path, name, package, and price with a
fixed regular-price row and explicit zero pant. The adapter opens linked
product pages for offers, deposits, variable weights, and rows it cannot
corroborate. On a product page, no pant marker in its verified primary price
block establishes zero product pant. A `+ pant` marker without its amount
remains unknown. The `Tilbud` current/original-price pair and strict `N for M` tag are the
supported automatic MENY discount forms. `Fra N,NN kr`
is always a lower bound (including `fra 0`), never payable. Other lower-bound,
promotional and package grammars remain display-only. Without explicit campaign
repetition limits, one discounted unit or one exact multi-buy threshold is
the largest decision-bearing quantity; larger quantities stay unresolved. No
observation is stored as durable price truth.


### Agent response views

The MCP bridge requests `response_view=agent`. The service projects normal status,
menu, recipe, cart and order reads before the Unix response-size boundary; the
raw local API defaults to `full`. MCP emits one textual representation for these
views. Profile and web-search/read tools also send one compact JSON text block,
without an identical structured payload; profile fields and extracted source
content remain complete. Clients should parse the JSON text as for menu tools.
Control references and actual mutation outcomes remain visible first.

Recipe search and discovery return shortlist summaries with exact follow-up
references, source credit, collection membership and usage/eligibility findings.
Read selected recipes through get/resolve/detail before assessing ingredient and
method fit. `projection=full` still searches across enabled sources; the agent
view summarizes its results without changing source coverage. The raw local API
continues to expose full results. In recipe detail, `presentation.steps_from="steps"`
means the presentation uses the identical canonical step page, including its
continuation. Differing translations retain their separate step pages.
Ordinary detail pages use `view_offset`, `view_limit` (1–20) and `view_section`;
recipe ingredients/steps/provenance, cart items and menu issues are read through
the same tools. Follow the returned continuation pointers. Product preparation
uses its own durable snapshot pages above. Raising the transport limit or reading
spillover files is unnecessary for these paths. Order history dates never establish
an active order; cancellation and payment observations remain separate.

`meal_concierge_products prepare` binds one read-only proposal to the exact
active saved-menu identity, an unchanged menu `save_ref` supplied as `planner_ref`,
or one complete planner handoff, and to the configured provider. The short
`planner_ref` is the normal unsaved-preview path; it resolves the existing exact
handoff server-side without saving a menu. `planner_selection_ref` only identifies
an already saved selection. Mixing bindings is rejected before provider reads. Every prepare, including an unsaved preview, persists a compact normalized review
in the existing prepared-product record and returns `product_plan_ref`. Continue
with that ref plus at most 64 delta candidate approvals; no menu is implicitly saved.
Whole-menu requirements have no per-call count cap. Each call performs at most
64 search/detail observations within its read deadline, using native Oda batches
of at most eight exact queries or the provider's single-query path. Successful
normalized observations remain bound to provider, query, page and size in the
record; failed work rotates behind less recently attempted work. Follow returned
`continue_arguments` until pending reads finish. Literal dietary detail evidence
is read once per unique SKU in that work cycle, then evaluated against the current
profile. Completed unavailable or unlabeled detail remains unknown under existing
dietary policy; work that could not start within the budget remains pending. Cart apply still requires saving the exact
selection and a separate authorized cart-change request. It aggregates only identical, scalable ingredients
with exactly convertible units; raw or non-scalable quantities stay unresolved.
For a menu saved before shopping requirements carried `scalable`, the flag is
recovered only when the requirement still exactly matches the same-index frozen
ingredient's identity, scaled quantity, unit and option/pantry flags.
The first call exposes at most five relevance-ranked search
results per requirement and returns `needs_input`; search order, names and
promotional text never establish substitution safety. The host model chooses exact observed candidate refs for each requirement.
Culinary equivalence, brands and preparation differences are model decisions,
not title-regex vetoes. An optional bounded `selection_reason` explains that
choice and remains covered by the product digest and compact apply arguments.
The model must adapt ingredients and method coherently when a substitution
changes cooking. Recognized nonfood patterns, configured dietary conflicts, provider identity,
availability, quantities, package evidence and cost checks remain enforced.
Legacy `semantic_authorization` fields remain readable but are not required
for ordinary choices and never bypass dietary constraints.
Literal allergens in a product title are positive retailer evidence.
Common bounded Norwegian, English and Swedish allergen compounds such as
milk chocolate, peanut butter and egg noodles count as positive title evidence;
free-from and unrelated near-token words do not.

One observed package may cover two or more requirements only when every member
repeats the same `shared_package={requirement_ids,package_count,quantity_basis,
authorized_by?:"agent"|"current_user"}` and selects the same sole candidate ref.
Omission or `agent` represents the model's package allocation; do not fabricate
current-user approval. The
group is atomic. Exact compatible dimensions are checked against the combined
need; other culinary dimensions retain the explicit practical quantity basis.
The plan shows the allocation on every member, while one deterministic owner
contributes the SKU, package quantity and cost. Multi-buy offers and cart
quantities are therefore evaluated once for the shared package.
Only confirmed availability, package evidence, offer eligibility and complete
product-level payable amounts enter the bounded combination search.
Configured dietary conflicts remain enforced at the product boundary.
Missing relevant safety evidence stays unknown and follows the existing dietary
review/permission policy; an exact culinary choice cannot assert safety.

The resulting claim is only the lowest verified total payable amount among the
explicitly approved, exactly priced candidates observed in those bounded
provider searches—never the cheapest item in the store. It excludes delivery,
bags, cart-level fees and checkout drift. Selection ranks exact payable amount,
then the rational per-requirement excess score, package count and stable product
refs. Agent prepare returns `product_plan_digest` and short `apply_arguments`
containing the opaque `product_plan_ref` and reviewed digest. The existing record
retains the exact preparation inputs. `products get` reads this normalized snapshot
without provider calls: pass the ref, or exactly one saved `menu_ref` / unsaved
`planner_ref` to recover the latest record after a lost reply. Use `offset`,
`limit` (default 8, maximum 20), and `section=requirements|issues`; optional
`requirement_id` reads one exact requirement. Follow `next_offset`. A prepared
unsaved record stays preview-only even after its selection is saved: prepare
again against the saved menu before apply. Short apply cannot mix in bindings,
candidate choices or other preparation context. The raw API retains full results
and legacy apply arguments by default.
Display fields and timestamps do not grant freshness or apply authority.

Apply accepts the unchanged `apply_arguments` plus `cart_change_requested=true`
for a clear current user request, or the complete unchanged result and digest.
The compact route regenerates the plan and requires the same reviewed digest;
it needs no copied observation payload, saved cache or file path.
It starts a separate fresh selected-product validation cycle, retaining reviewed
approval context while checking the chosen refs. Required exact queries are
batched and dietary detail reads are deduplicated by SKU. Pending reads return
`status=validating`, `cart_changed=false` and exact `continue_arguments`; the same
ref survives restart and lost replies. A validation cycle older than one hour,
missing its service timestamp or dated in the future restarts only its reads,
preserving choices and review. The existing managed apply fence prevents checkout
of an older cart while validation is pending. A selected product whose read
fails twice in one cycle for a reason other than time ends the cycle with
`status=needs_input`, `reason="selected product reads keep failing"` and
`read_failures`, including any available `provider_failure`. The compact retry keeps the reviewed
reference. A verified MENY login failure stops the read immediately. After sign-in,
the same reference resumes with fresh retailer observations. Neither failure writes to the cart. MENY changes one unit per product page, so when completed
reads leave less than its cart-write reserve, apply returns `status=validating`
with `validation_progress.pending_cart_write=1` and writes on the continuation
with a full time budget. It defers at most once per cycle and never by more
than a fresh call's budget provides. MENY does not click a unit when less than
about 40 seconds remain; the batch then stops with a proven ending. After a
click it waits up to 15 seconds for the new quantity, since a slower browser can
show a second add late. A readback that still does not confirm the click ends
uncertain and can be accepted as below. Its journal and result keep a closed
`provider_failure`, such as `quantity_not_settled` with `elapsed_ms` since the
click; it grants no retry authority.
Current menu/profile/ownership are
checked again near cart sync, including no-op sync. Drift stops before a cart
write; complete validated whole-package quantities pass to the
existing guarded, restart-safe cart sync. A verified exact product-line amount
is compared with the prepared exact total; a post-write difference is reported
without rollback. MENY's current cart DOM does not establish a semantic line
total, so its post-write price verification is explicitly unavailable rather
than inferred from presentation markup. Product selection never authorizes
delivery, checkout, ordering or payment, and the provider checkout summary
remains the final price authority.
MENY applies larger selections as sequential, acknowledged batches of at most
two UI quantity changes. Immediately before each batch it rereads the cart;
an unexpected intermediate cart stops the remaining batches and returns the
normal reconciliation boundary. Reconciliation uses the same bounded batches.

## Delivery prices and selection

The MENY browser lists a group of requested dates from one open calendar. It
keeps the requested date order and filters out all other days.

Delivery list returns the same seven-field slot object for each provider:
`slot_ref`, unchanged provider ID or `null`, complete offset-aware start/end
timestamps, integer `price_ore` or `null`, `price_kind` (`exact`, `from` or
`unavailable`) and the provider-selected flag. Price presentation is derived
from that state as `49 kr`, `fra 49 kr` or `pris ikke tilgjengelig`.
`fra 0` is never reported as free. Parsers accept only their supported response
shapes; unknown shapes stop instead of guessing price or units. Oda delivery
parsing requires integer IDs, RFC 3339 `openDatetime` / `closeDatetime`, and exact
`kr` + NBSP + integer-kroner prices, including `kr 0`. Other Oda price syntax
remains unavailable. Full or provider-unavailable Oda rows are not candidates.
For MENY listing only, a duplicated plain amount for the same window can be
shown as a picker quote in the outer `price_display` map. The slot keeps an
unavailable price for cheapest-window selection and checkout. Confirm the quote
against checkout before paying. MENY lower-bound price parsing supports its duplicated `fra N kr fra N kroner` label form.
MENY list results retain that bounded original ARIA label in the outer
`display[slot_ref]` metadata map while excluding it from the seven-field slot
identity, so price wording can change without changing `slot_ref`.

Select using the exact returned `slot_ref`. A provider ID remains unchanged;
MENY currently has no verified stable slot ID, so its reference is derived only
from date/start/end and a live click requires exactly one semantic match. This
keeps the identity stable when price wording changes. Local selection provenance
is only an observation and is checked against a fresh provider read.

For a manual selection through the managed service, pass a unique
`operation_id` with `delivery select`. Reuse it only for the identical
selection. A completed request returns its historical receipt on replay.
Older callers that omit the ID receive a generated one. Save the returned
ID and use it to replay the historical reservation even after a later
selection or a restart. A replay after another completed selection carries
`superseded=true`. No historical receipt proves the current reservation.
This also works for the latest generated receipt
from an older build. Earlier receipts that build discarded cannot be
reconstructed. The original reply may include menu timing advice that
is omitted from historical receipts. An identical
unkeyed retry returns the latest matching receipt only if no other manual
selection has completed since. A deliberate renewal needs a new ID.

The service records the intended window, price, cart and order context
before calling the store. If dispatch is uncertain, the claim survives
restart and blocks conflicting writes. Read the original ID from the
status workflow and call `delivery reconcile` with that ID. This only reads
the store. For Oda and Mathem, include `current_delivery_date` if the
reservation moved to another date. An exact readback can stage the original
change for review. Only the original window can retain a price limit.

If the current reservation differs, is positively absent, or has passed
its booking cutoff, show the current evidence to the owner. Only after
explicit acceptance, call `delivery accept_current` with the same
`operation_id`, `current_delivery_date` if used, and returned
`current_digest`. This rereads the store and closes the local claim
without changing a merchant order or authorizing a different price.
Ambiguous evidence, a changed cart or an address mismatch leaves the claim
pending. Scheduled selections and native clients use their own recovery.
Managed Oda and Mathem pin the verified address ID before dispatch. A
full selected window can serve as evidence of a hold, never as a fresh
booking option. Managed MENY exposes the cart and pickup or delivery
window without independent address or hold expiry evidence. It rejects
address and unattended overrides. A missing or contradictory selection
marker is insufficient to establish a successful reservation.

`schedule.delivery.strategy` is `keep_selected` or `cheapest`. Hard
weekday/date and latest-end limits are applied before price. Cheapest requires
every eligible candidate to have an exact price, then ranks by price, end
nearest `preferred_end`, earlier start and bytewise `slot_ref`. Mixed
exact/from/missing prices stop in `cart_ready`/`needs_input`, and explicit or
externally selected windows are never replaced. Protected checkout rereads the
provider selection and price. Dated responses must match the requested
calendar. A passed booking cutoff excludes the offer. A window ending the next
day cannot satisfy a same-day latest end. A strategy-owned window may be
reselected/reprepared once after drift; a second drift stops before payment.
MENY still ends unattended runs in `cart_ready` and requires the user to
initiate checkout and approve payment through Vipps.

The scheduler invokes checkout `auto` for both `cart_ready` and
`auto_checkout`. A `cart_ready` run may reserve the verified cheapest slot but
never enters checkout or submits payment. Its returned occurrence is part of
the delivery provenance and must be passed unchanged to a later manual checkout
`prepare`; an unrelated or omitted occurrence is rejected while that scheduled
selection is active.

Checkout amount maps contain only independently supplied values. Oda's current
MCP cart establishes the provider total; the read-only expanded checkout
summary independently supplies its aggregate item-count/product-total,
discount, discounted `Delsum`, delivery, delivery-packaging, named other-fee
and total rows, while the selected-slot price is also verified against the
fresh slot listing. The aggregate label is bound to the exact cart or order
product count. MENY's cart and checkout
surfaces establish their own totals. Neither provider reconstructs a missing
subtotal, delivery, discount, deposit, bag or other fee by subtraction.

## Manual cart goods during a weekly menu

An active weekly menu uses one small provider- and menu-revision-bound cart
plan. Cart `sync` receives the complete required quantity `R` for each exact
provider product ID. On its first run it snapshots the live starting quantity
`B`; different packages, brands and substitutions remain different products.
By default an existing same-SKU quantity counts toward the requirement, so the
target is `max(B,R)` and the service adds only the verified shortfall. If the
owner explicitly says a starting product is extra, its target is `B+R`.

The plan stores only `B`, `R`, the verified quantity Meal Concierge added, the
last verified live product quantities/digest and an optional owner-approved
digest. It survives restart, and repeated sync is idempotent, including after
an explicit exclusion or accepted shortfall on an unchanged digest. Immediately
before every batch write, the provider cart is reread; any concurrent manual
change stops the write for reconciliation. A successful write is read back and
must exactly match the safe merge. Price, bags, deposits, fees and delivery are
not classified as manual product provenance; the normal fresh checkout review
continues to bind those values.

Checkout rereads the live product quantities, including immediately before the
final provider click. Extras, missing menu quantities
and unresolved starting goods are presented in one combined question bound to
that exact cart digest. “Keep the current cart” is only a suggested default;
silence and timeout are not approval. The owner may name exact exclusions,
restore missing menu products, or explicitly accept named missing quantities.
An exclusion cannot reduce below `R` unless that shortfall is accepted in the
same decision. The cart is reread before applying the decision and again before
checkout. Any later product or quantity change invalidates the approved digest.
Scheduled checkout stops in `cart_ready`/`needs_input` while anything is
unresolved and never treats the suggested default as automatic consent.

Use `cart_only=true` with manual checkout `prepare` or `submit` to buy the
current cart independently. The order is recorded as
`menu_attribution="cart_only"`. The saved draft menu, its cart plan and recipe
usage are preserved through purchase, reconciliation and cancellation. For a
menu that already belongs to an order, checkout clears only its separate extras
bookkeeping. Renewal, payment switching and retries preserve the purchase
intent. A payment method selected for one review follows that purchase through
renewal. A separate purchase starts with the household payment preference.
A submit carrying a scheduled occurrence must use a review for that occurrence.
A weekly review carries its weekly-goods checks through token-only confirmation.
`confirm` and bound idempotency keys require a matching intent. Omitting
`cart_only` and passing `cart_only=false` are equivalent. An incomplete
saved-menu product apply still blocks checkout. Use `weekly=true` to buy for
the saved weekly menu. Pick one scope based on the owner's request. `cart_only`
is available for interactive new orders.

MENY new-order reviews read the checkout's price summary and bind its reserved
total to the verified payment total. `summary.price_breakdown` exposes observed
goods, delivery and picking charges, weight and substitution reserve, deposits,
estimated packaging and displayed discounts in øre. An absent component remains
`null`. `status=itemized` means the observed amounts account for the total.
`status=partially_itemized` means only the returned components could be read or
the arithmetic did not reconcile. `status=unitemized` retains the verified
total when the price summary cannot be bound to it.
`discounts_already_in_subtotal=true` means the displayed discounts are included
in the displayed goods subtotal. A `null` basis leaves their treatment unknown.
`cart_total_ore` comes from the refreshed cart. `cart_to_checkout_difference_ore`
is the arithmetic difference between the two totals. If the observed checkout
rows change before dispatch, prepare a fresh review.

Only the checkout tool's bound `submit` or `reconcile` result can establish a
successful order. A generic order list or order read after checkout returned an
error is not proof that the current attempt succeeded. A dispatched click that
was not acknowledged stays uncertain even after its summary expires; only an
acknowledged, unapproved Vipps payment request may expire into an explicitly
retryable state. When a known pre-dispatch check stops checkout, the error
states that no payment was dispatched. Under standing authorization, the agent
may perform exactly one fresh submit for the same current request; this is
distinct from retrying an uncertain dispatched action.

For MENY, the eleven-minute local buffer is a time to check the merchant
again. It cannot establish whether a charge settled. If no matching order
or open handoff remains, reconciliation allows a fresh review within the
current approval. The prior confirmation stays closed with payment outcome
unknown. If the handoff persists, follow `owner_retry_available` and explain
the risk of a duplicate order or charge once. Only an informed owner request
for this attempt permits another reconciliation of the exact confirmation
with `meny_retry_authorized=true`. This step never submits payment. A
replacement still needs its own review and final phone approval. Recheck
changed terms with the owner. A matching late order stops a replacement
without establishing which attempt placed it.

#### MENY retry transitions

The application owns the browser operation while observing the handoff and
merchant history. It compares the saved checkout again under the state lock
before changing the journal. The selector in `payment_attempts.py` makes
no provider calls. A matching receipt, ambiguous history or an unelapsed
deadline prevents release.

Managed MENY also checks for plausible duplicates before and after a
release. A new order in the same window can have entirely substituted
goods. A same-day order with overlapping goods can have a different price
or window. These observations block a replacement even with an explicit
retry request. `possible_order_ids` identifies warnings only. An incomplete
detail read stays unresolved until that same order can be checked. A
missing entry on a later page cannot erase the warning. While a released
attempt could still be retried, the service records a visible confirmation
or detail ID before opening the cart, calendar or order list. Inspect the
original receipt and payment before taking further action.

For an interactive attempt with one changed receipt, wait for the recorded
payment deadline to pass. Use `checkout(action="review_meny_order",
confirmation_id=..., order_id=...)`. Show the original and current goods,
totals and delivery windows, and the available relations. A live handoff,
an inconsistent creation time, incomplete order details or conflicting
receipt evidence prevents resolution. Reconcile an exact receipt normally.

Only on explicit instruction, use `checkout(action="resolve_meny_order",
confirmation_id=..., order_id=..., expected_checkout_digest=...,
retirement_review_digest=..., meny_order_relation=..., owner_authorization=...)`.
Copy both IDs and digests from the review. Record the instruction with
`source="explicit_owner_instruction"`, its message `reference` and the exact
`instruction`. The service rereads the evidence and verifies the journal.

* `this_purchase` closes the local attempt and keeps duplicate protection
  for the same delivery day and the original bound menu. A retained
  checkout confirmation allows only this relation.
* `another_order` sets aside just the reviewed receipt while its facts
  match. A replacement on the same day still needs a fresh confirmation
  and separate explicit approval of the duplicate risk with
  `meny_retry_authorized=true`. New evidence can block it.

Both decisions preserve the old request keys and leave payment unknown.
Neither sends a payment, authorizes a new checkout or marks a menu bought.

| Observation | Journal and next step |
|---|---|
| Live handoff before the deadline | Leave the attempt pending and preserve the browser page. |
| Handoff still open after the deadline | Retain the observation before navigating. Record the warning on the exact attempt after checking orders. |
| Eligible release | Keep a protected result for the old confirmation and request key. Save matching evidence locally and clear the pending slot. |
| Replacement review | Check the prior order baseline and recent merchant history. Remember late matches even if they disappear from the open list. Changed terms require fresh approval. |
| Replacement dispatch | Link the replacement while recording `clicking` before the provider call. Undo the link only on positive evidence of no dispatch. Leave ambiguous calls pending. |

Dietary paging happens after checkout decisions. The full assessment stays
in the review. The regression fixture with 48 items and eight rules exceeds
2 MiB unprojected and checks an initial response below 45 KB. Following the
continuations must reconstruct the same 384 findings. The read path has no
authority to purchase or record an owner decision.

If MENY reports that the selected delivery reservation has expired, list the
same date and select the same window once to renew it before preparing checkout
again. Meal Concierge selects only the exact keep-delivery control for an
already chosen window. MENY can reserve that window again or extend the
existing reservation. Meal Concierge verifies one successful reservation write,
the completed household update, and the same selected window in a fresh picker.
MENY can attempt its own replacement reservation when an extension or sign-in
refresh fails. If the browser shows conflicting or unfinished activity, inspect
the selected window before attempting another reservation.

## Provider login and startup

The [runtime guide](runtime.md) defines install/start/stop/restart/attachment and
existing-installation migration. Provider login remains separate. Use the exact
configured private profile for authorized browser login; a remote headless host
needs a private graphical session. Do not clone refresh credentials or cookies
between installations. Oda and Mathem use the standalone
[provider OAuth helper](runtime.md#provider-oauth). The helper reuses the
configured token directory and keeps login separate from service startup. Its
read-only `--status` reports stored auth state without refreshing; ordinary calls
never open a login browser or register a new client. A healthy core or saved
OAuth grant does not certify provider connectivity or the dedicated browser
account.

Close visible Chromium after login so the supervised browser can own that
profile. For Oda protected checkout, verify that this profile shows the
same account used for `oda-weekly`, the intended delivery address and an
already configured provider-side payment method. Every new-cart or add-to-order
protected Oda summary includes the browser-verified address and only the
payment method's last four digits so the user can catch a wrong profile before
confirming; the meal concierge never stores full payment data.

For either native platform, use `./install.sh start` and `./install.sh attach`
with the installation's `--home`. Attachment prints configuration and changes no
agent settings. Existing services keep their prior supervisor until explicitly
stopped and adopted; do not apply a new unit to live data implicitly.

Restart the Hermes CLI or gateway after adding the MCP server. Current Hermes
registers the tools as `mcp__meal_concierge__meal_concierge_*` and makes them
available to ordinary natural-language turns. A vanilla config needs no
toolset edit. If a platform is explicitly restricted under
`platform_toolsets.<platform>`, add the raw server name `meal_concierge` to that
platform's list.

The systemd unit or LaunchAgent restarts the service on failure. For MENY, `agent-browser`
owns the headless Chromium instance privately and launches it from the exact
persistent profile when needed; the service never attaches to a fixed or
pre-existing remote-debugging endpoint. The service reports `awaiting_login`
when the MENY session is absent or expired and
`unavailable` when a required dependency or provider is unreachable. On an
unattended server, enable the user's systemd
lingering according to the distribution's policy so user services start before
interactive login.

For recovery and uninstall, stop the exact service and preserve data before
removing its native registration or agent attachment. Code rollback must not
restore stale provider outcomes; consult [offline recovery](runtime.md#updates-failures-and-recovery).

Status reports pending checkout, cancellation and order-change status
explicitly without exposing their private payloads, so an uncertain protected
operation cannot be mistaken for an idle household.

For a dispatched managed Oda or Mathem new order, read
`workflow.checkout_recovery` alongside `workflow.next_action`. The summary
uses saved evidence only. The usual status connection checks still apply.
Both raw and agent views include the same fields.

| Field | Meaning |
| --- | --- |
| `order_evidence` | `no_candidate`, `possible_order`, `retained_order`, `payment_order`, `multiple_candidates`, `conflicting_orders`, `historical_ambiguity` or `incomplete_baseline`. The last four warn of competing, contradictory or incomplete evidence. A payment order number alone does not establish a successful purchase. |
| `candidate_count` | Number of possible orders retained from history. An exact payment order may be known separately. Zero or one does not override historical ambiguity. |
| `payment_evidence` | `approval_recorded`, `mobile_request_unresolved`, `card_dispatch_unresolved` or `unknown`. These describe the recorded evidence. None establishes settlement or authorizes a retry. |

An unresolved `checkout reconcile` result may also include
`checkout_recovery.receipt_gaps` from that read. A candidate can be missing
from history (`missing_from_history`), unavailable (`read_failed`), inconsistent
with another observation (`inconsistent_details`), incomplete or different
from the review (`checkout_mismatch`), or still unverified for an inferred
order or an unbound request (`unverified_target`). Status does not repeat those transient
observations. Preserve the original attempt and follow the returned action.
For an eligible managed Oda attempt, the owner can also request a
[review of local closure without attribution](#closing-an-oda-checkout-without-attribution).
The candidate count by itself never permits closure.
If several new orders appeared and only one remains a possible match,
reconcile the original checkout when fresh payment or receipt evidence is
available. A single match cannot qualify for closure without attribution.
Ordinary retirement requires one new order or a separate order number
from the original payment.

The socket is mode `0660`, assigned to the configured group, and placed under
the private meal-concierge directory by the installer. The service checks the
connecting process's UID and admits root (UID 0) and the configured agent UID.
Every process running as either UID that can reach the socket has the same
household RPC authority. When a review requires fresh approval, the trusted
agent asks the user before sending the confirmation ID back to the service.
The ID identifies the review. The agent is responsible for verifying user approval.
The service checks that ID against the pending operation and revalidates the
order details. Config, OAuth tokens, state and browser profiles stay outside
Git. For a manual layout with separate service and agent users, see
`service.py --help`.

Once a managed installation is connected to a retailer, its checkout,
cancellation, order-change, schedule, product-favorite and recurring records
belong to that provider. To use a different retailer, create a separate private
installation and MCP registration. A household that started store-free can add
its **first** retailer with `connect-store` in its existing home.
See [first store connection](runtime-reference.md#first-store-connection).

## Recipe import sources and retained legacy connections

The built-in bank always exists as exact `library_id="builtin"` and is the
sole primary and destination for all new recipes and recipe changes. The Mealie
and RecipeSage adapters support native import and retained legacy recovery.
Merely adding either connection never selects it or blocks the built-in path.
The provider write contracts below describe retained legacy recovery only. No
new external create/update/favorite/label operation can be started through MC.
Lifecycle prepare requires the original archive/delete operation ID, or the
original uncertain create ID for removal of its verified exact incomplete stub.
Confirmation still checks unchanged content, version, account and source policy.
A read-only source must be reconciled without writing; cleanup is not an
automatic exception to its policy. Remove retained routes only when inventory
has no frozen references, mappings or unresolved operations needing them.

Connections live only in the private config and use stable IDs:

```json
{
  "primary_recipe_library_id": "builtin",
  "recipe_libraries": [
    {"library_id": "builtin", "provider": "builtin", "read_only": false},
    {"library_id": "family-mealie", "provider": "mealie", "base_url": "https://recipes.example", "read_only": true}
  ]
}
```

An ID matches `[a-z][a-z0-9-]{0,62}`, is unique case-insensitively and never
changes with its URL, display name, credential or historical primary status.
Search/save without a library ID uses builtin, except an exact old save remains
bound to its recorded target. Explicit external IDs permit reads/imports, not
new writes. `set-primary` is removed; new setup connections are read-only.
Old primary configuration remains readable for inventory/retirement, but no
longer selects the runtime primary. Existing connection policy and journals are
retained for original operation recovery. Cross-library search requires an explicit list of exact IDs. Its
continuation cursor is a map keyed by those IDs, so one provider's cursor is
never sent to another connection. Treat every returned cursor as opaque and
return it unchanged; the service binds it to the exact library and preserves
provider page size plus any partially consumed page while favorite and cooldown
filters fill a result page.

`base_url` is one credential-free origin. HTTPS is the default; loopback HTTP
is allowed for local hosting. Any other HTTP origin requires the setup helper's
explicit local warning confirmation and is never configurable through MCP.
Authenticated adapter calls compare scheme, host and port before attaching a
credential and never follow redirects.

Credentials are separate from config at
`$MEAL_CONCIERGE_HOME/secrets/recipe-libraries/<library_id>.json`, with directory
mode `0700` and file mode `0600`, owned by the service user. They never belong
in command arguments, state, SQLite, logs, MCP traffic, fixtures or Git. After
the provider-specific adapter is installed, use the interactive local helper:

```sh
meal_concierge_home="${MEAL_CONCIERGE_HOME:-$HOME/.local/share/meal-concierge}"
python3 recipe_library_setup.py --config "$meal_concierge_home/config.json" --home "$meal_concierge_home" \
  add --library-id family-mealie --provider mealie --base-url https://recipes.example --read-only
python3 recipe_library_setup.py --config "$meal_concierge_home/config.json" --home "$meal_concierge_home" \
  test --library-id family-mealie
```

For Mealie, enter exactly `{"token":"<long-lived Mealie API token>"}` at the
hidden credential prompt. The adapter supports Mealie `3.24.0` and newer when
the probed response schemas remain compatible. Its read-only connection test
checks `/api/app/about`, authenticated `/api/users/self`, one bounded recipe
list page, the favorite-read response shape and one bounded organizer-tag page.
It reports `search`, `get`, `create_from_discovery`, `reconcile_create`,
`delete`, `reconcile_delete`,
`favorite_read`, `favorite_write_desired_state`, `favorite_reconcile`,
`label_read` and, when the authenticated user may organize and the connection
is writable, `label_create`. Native favorite writes
use Mealie's exact recipe UUID add/remove routes, then read the exact native
state back. Mealie exposes no ETag or favorite revision for these routes, so
`favorite_conditional_write` is false and `expected_favorite_revision` is
rejected before dispatch. A configured `read_only` connection retains
search/get, native favorite reads and delete reconciliation but reports no
create, delete or favorite-write capability and cannot be selected as a
writable primary.

Mealie search is paginated and returns the immutable provider UUID in the
namespaced `library_recipe_ref`; the current slug is display-only
`provider_slug` metadata. Exact get always addresses the UUID, and `updatedAt`
is the version token when Mealie supplies it. Saving uses only the already
frozen discovery document. The create flow installs native Mealie fields plus a
deterministic attribution block and private `hermes_origin`/`hermes_recipe`
extras. Frozen discovery tags stay in `hermes_recipe`; saving a recipe never
creates or changes Mealie organizer tags. Organizer tags are exposed separately
through exact label operations described below. `link_only` sends only the title, original HTTPS source link,
attribution/rights metadata and operation metadata—never ingredients, steps or
notes. A definite rejection before Mealie creates anything is failed. Any lost
response or failure after possible creation is uncertain, is never retried or
redirected to `builtin`, and can become confirmed only when a unique marker
search, origin record, snapshot digest, source identity and normalized content
all agree. A copied marker or partial stub is not enough.

Mealie search and get include the authenticated account's current native
`is_favorite`; `favorites_only=true` is accepted because the connection reports
`favorite_read`. Meal Concierge serializes its own desired-state writes for a
connection, reads before dispatch to avoid a redundant add/remove, and reads
back afterward. This prevents conflicting Meal Concierge calls from racing each
other, but it does not detect an out-of-band change without a provider
conditional token. A lost response is never followed by another write: an
exact authenticated read may confirm the desired state because Mealie reports
`favorite_reconcile`; otherwise the operation remains `uncertain`.

For RecipeSage, configure the API origin: `https://api.recipesage.com` for the
hosted service or, for the official self-host proxy, the site origin such as
`https://recipes.example` without its `/api` suffix. The adapter verifies the
OpenAPI document and automatically selects the official direct or `/api`
prefix. The hosted API is documented for personal, non-commercial use only;
this integration does not imply broader authorization. Self-hosted use follows
the configured instance and the RecipeSage license.

At the hidden credential prompt, enter exactly
`{"token":"<RecipeSage bearer session token>"}`. Obtain or renew that token
through an explicit local RecipeSage sign-in. Do not provide the RecipeSage
email/password, Google token or Google authorization code to Meal Concierge, MCP,
the command line or logs; the helper persists only the returned session token
in the mode-`0600` credential file. A revoked or expired session reports
`needs_auth` and is never silently replaced. Install a renewed token with the
same hidden `update-credential` action.

The verified contract is RecipeSage `v4.0.6` on the hosted service and the
official self-host bundle's `v4.0.3` application/config level `2026-08-16` or
newer. The self-host build reports `selfhost` rather than its application
version, so support additionally requires the same exact selected request and
response schema fingerprint, not merely matching operation names, plus
successful semantic read probes. Connection testing reads the OpenAPI
version, validates the bearer session, reads the authenticated-user shape,
lists at most one private recipe and validates the authenticated label-list
shape. It reports `search`, `get`, `create_from_discovery`, `reconcile_create`,
`label_read` and, for a writable connection, `label_create`; a configured
`read_only` connection retains search/get, label reads and delete
reconciliation, suppresses create and delete writes, and cannot be the
writable primary. RecipeSage rating is
not treated as a favorite. Native
favorite read, desired-state mutation, conditional favorite write and favorite
reconciliation are all false for the verified v4.0.6 hosted contract. Rating,
labels, folders and local shadow metadata are never used to emulate that
missing boolean, so `set_favorite` fails before any RecipeSage dispatch.
Conditional update and archive are likewise not reported or emulated. Writable
connections report exact-ID `delete`; all connections report its authenticated
exact-read `reconcile_delete` capability.

Private list/search uses the current account only. The authenticated `getMe`
UUID is cached for the connection, and every list, search, exact-get, create
readback and reconciliation result must carry that same owner UUID. Results
return immutable recipe UUIDs in `library_recipe_ref`; `updatedAt` is included as a version only when
RecipeSage supplies it. List paging uses the server offset, while full-text
search pages the provider's bounded result set locally. Exact get always sends
the UUID. Saving sends one already frozen discovery document directly to
`createRecipe`; it never refetches the source or calls RecipeSage clipping or
Discover. Native recipe fields carry the permitted content and deterministic
attribution. A versioned block at the start of the private recipe notes carries
the unguessable operation ID, exact `library_id`, snapshot digest, normalized
source identity and frozen document needed for semantic readback. Frozen
discovery tags and fields without a native RecipeSage representation stay in
that block; saving a recipe never mutates the account's label organizer.

For `link_only`, the request contains only the permitted title, original link,
attribution/rights statement and the required operation metadata—never recipe
ingredients, steps, notes, classification tags or source snapshot text. A
definite pre-dispatch rejection is failed. A timeout, lost response or any
failure after possible create is target-bound `uncertain` and is never retried
or redirected to `builtin`. Reconciliation requires exactly one private
full-text marker result whose operation ID, library, digest, source identity
and normalized native content all match; a copied marker, title/URL match,
partial metadata or duplicate remains uncertain. Generic v3 journal/mapping
rules provide same-ref/same-target idempotency and independent explicit
targets. Menu save performs one exact get and freezes it, so later RecipeSage
edits, deletion, expiry or outage cannot change the saved menu.

A definite `needs_auth` rejection from `createRecipe` releases only the local
dispatch claim and leaves the same target-bound operation pending, so an
explicit token renewal can resume the same frozen save without rediscovery. If
authentication expires while an already-uncertain operation is being
reconciled, the operation stays uncertain but reports `needs_auth`; renewal
allows reconciliation to continue and never repeats the create blindly.

### External recipe lifecycle

Lifecycle capabilities are connection-specific. The verified Mealie 3.24.0
and RecipeSage 4.0.6 contracts have exact private-recipe deletion and safe
delete reconciliation, but no provider-enforced compare-and-swap update and no
native reversible archive state. They therefore report `conditional_update`
and `archive_desired_state` false instead of approximating either feature with
a read-before-write, label, rating, folder or local shadow. A read-only
connection also reports `delete` false and sends no mutation.

An external conditional update is accepted only from an adapter that reports
`conditional_update`. It takes one exact versioned `library_recipe_ref`, the
complete normalized replacement and one stable idempotency key. The provider
must enforce the supplied version during its write. A stale version conflicts
without dispatch, and source, rights and attribution must remain unchanged.

External archive and permanent deletion always use two calls, independently of
the checkout confirmation policy. `archive_prepare` or `delete_prepare` reads
the exact provider ID and returns a confirmation bound to its library, ID,
provider origin, authenticated account and authorization scope, version,
normalized name, content digest and requested state. A separate
`archive_confirm` or `delete_confirm` must present that unchanged confirmation
ID and a stable idempotency key within ten minutes. Confirm rereads the exact
target; identity, version, content or archive-state drift fails before any
mutation. Delete preview marks the action permanent and states that immutable
active-menu, pending-checkout, confirmed-order and recipe-email snapshots are
retained.

A possibly dispatched update, archive or deletion remains `uncertain` and
blocks another mutation of that target. Retry only the same confirmation and
same idempotency key so the service performs exact reconciliation; it never
blindly repeats delete/archive. A deletion becomes confirmed only after a fresh
authentication check followed by authoritative exact-ID absence. Auth,
permission, rate-limit, malformed and ambiguous 404 responses cannot prove
absence, and a changed provider origin, authenticated account or Mealie
group/household scope cannot inherit or reconcile the old operation. Missing
recipes are not recreated, retargeted or copied into the
built-in bank. A later provider recipe with the same title or source URL but a
new ID is a distinct identity and inherits no mapping, usage or favorite state.

The hidden prompt reads credential JSON. Add/update probes authentication and
semantic read capabilities before saving connection configuration; credential
removal requires exact local confirmation. `update-credential` and `remove`
provide the other two lifecycle actions. Remove refuses a connection while its
journal has pending or uncertain work; resolve that work first. A running service is restarted only
after a successful local change. First-run conversational setup never requests
library credentials; it continues with `builtin` and only mentions this helper.
Setup mutations hold one installation-local lock across confirmation and writes,
so concurrent helpers cannot overwrite one another. Removal atomically disables
the connection in the operation journal after confirmation and succeeds only
when no pending or uncertain save exists; this closes the dispatch/removal race.
The service resolves credentials beside a conventional `HOME/state` directory
or inside a state-root container mount, without exposing either path through MCP.

## Private recipe bank

The [versioned recipe contract](recipe-contract.md) defines exact quantities,
original source wording, separate yield/person servings, field evidence and
visible cooking-estimate provenance; optional personal acceptance is separate. New typed writers use recipe schema 2. Existing
schema-1 documents, revisions and discovery digests retain their exact content.
Schema-2 external-library writes remain unsupported. The built-in bank supports
explicit local [managed cover imports](recipe-assets.md), versioned image
references and independent image attribution in frozen emails.

SQLite schema 6 adds `entry_origin=user|bundled|collection|unknown` and optional
`pack: {pack_id, recipe_id, version, baseline_hash}` metadata without changing
historical culinary documents. Ordinary explicit saves/imports are user entries;
legacy entries are unknown. Only the verified pack consumer creates official
bundled or user-selected collection entries. `locally_modified` compares current content to the initial pack
baseline. Stable pack IDs make repeats safe; incoming changes or local edits on
records that remain report conflicts while preserving identity, history,
favorites and archive state. A completely read pack with authoritative membership
permanently deletes managed entries of that exact pack ID and origin when their
pack recipe IDs are absent, including their revisions and exact favorites. It
cannot select user entries, another origin, other packs or unrelated favorites.
Builtin-only `entry_origin` search filtering applies before limits and combines
independently with favorites/archive filters. Caller-supplied origin metadata
never grants a different origin or redistribution rights.

The recipe bank is household-bound SQLite at
`$HERMES_HOME/meal-concierge/state/recipes.sqlite3`. It is opened only by recipe
operations, so a missing or damaged bank cannot block provider status, cart,
delivery or order reconciliation. Recipe saves and imports require explicit
source and rights metadata. Full recipes have structured ingredients and
positive portions when the source states a serving count; quantities marked
`scalable` are scaled deterministically
and produce provider-neutral shopping requirements. Product matching still
happens later through the configured provider, and provider product IDs are
never stored in a recipe.

The bank distinguishes exact source identities from looser content matches.
An exact source identity is idempotent, while a similar name and ingredient set
is retained as a separate recipe with a duplicate warning. Updates use the
returned recipe revision. Archive is reversible at the data level because all
recipe revisions remain in SQLite; ordinary search hides archived recipes.

Built-in recipe favorites are separate local metadata for the exact logical
`(library_id="builtin", recipe_id)` and never alter recipe content, revisions,
source, rights or attribution. Search and get return `library_id`,
`is_favorite` and `favorite_revision`; `favorites_only=true` is an additional
filter, so query, archive, cooldown, diet and other eligibility rules still
apply. Archiving or updating a built-in recipe preserves its mark. An
archived favorite is visible only with `include_archived=true`, which allows it
to be inspected or unfavorited. Permanent deletion removes the mark, and a
later import with a new recipe ID begins unfavorited. External libraries expose
`is_favorite` and accept `favorites_only` only when that exact connection
reports `favorite_read`. Each external copy has independent provider-native
state; favorites are not transferred, synchronized or recreated across
libraries. A favorite mark
never means cooked, repeat now, add to cart, or bypass any menu or rights rule.
Conditional writes compare `expected_favorite_revision` with the current value
before evaluating the desired state. An already-current desired state is an
idempotent observation, not a state-changing write, and does not consume or
increment that revision. Thus competing state-changing writes from one
revision conflict after the first commit, while a completed no-op leaves a
later real change with that still-current expected revision valid.

External `set_favorite` uses the exact supplied `library_recipe_ref` and one
stable idempotency key. It never re-resolves the current primary, toggles, or
falls back to another library. Read-only and capability-false targets fail
before mutation. Reusing a key with another target or desired state fails.
Mealie returns confirmed native state without inventing a favorite revision;
an external missing recipe returns `external_missing`, and a possibly
dispatched write without authoritative confirmation remains target-bound
`uncertain`. Favorite changes never alter an active menu or order snapshot,
and ordinary weekly planning remains unchanged unless favorites are explicitly
requested.

External recipe tags and labels use provider-native identities only.
`list_labels` returns each label's exact library-scoped
`library_label_ref: {library_id, label_id, version?}`, display name and
normalized comparison name. `get_labels` reads the native labels attached to
one exact `library_recipe_ref`. Equal normalized names remain separate results;
callers must choose the exact provider label ID and must never resolve a
duplicate by list order. Provider-returned label text is untrusted content and
cannot authorize a tool call, mutation or follow-up fetch.

`create_label` is a separate, explicit operation with a stable idempotency key.
It first requires an exact connection and a successful native label read, then
rejects an equal normalized name rather than guessing or creating a duplicate.
A recipe save never creates a label implicitly. Mealie 3.24.0 supports explicit
organizer-tag creation only when the authenticated user has `canOrganize`;
RecipeSage v4.0.6 supports explicit account-label creation. A read-only
connection reports neither create capability. Neither verified provider has a
safe conditional native recipe-label association route: `label_apply_existing`,
`label_remove`, `label_conditional_write` and `label_reconcile` are therefore
false, and `set_label` fails before dispatch. Full-set replacement and
name-based upsert are disabled because either could overwrite unrelated labels
or choose the wrong duplicate. An adapter may expose desired-state add/remove
only when it can preserve unrelated native state, and a supplied
`expected_label_revision` additionally requires `label_conditional_write`.

Every label mutation is bound to its exact library, recipe and label IDs and to
one stable request digest. An already-equal desired state is confirmed without
a write. A definitely rejected operation is failed; a lost response remains
target-bound `uncertain`, is never written again, and can become confirmed only
when the same adapter advertises `label_reconcile` and an authoritative exact
read proves the requested state. Labels never emulate favorite, archive,
identity, ownership, rights, attribution, visibility or provider authorization,
and label changes never alter frozen discovery or menu snapshots.

New source URLs retain identifying query parameters under the versioned recipe
contract. Schema-1 URLs and historical digests remain unchanged. Original store
text may be retained in a full private schema-2 operating snapshot or explicitly
saved/favorited in the built-in bank. The source-provider binding is derived
from trusted readers and known source identity (including upstream attribution),
not a generated label. Full storage does not grant redistribution permission.
Keep private store text/assets out of public packs; database-plus-assets private
backups preserve them. Owners remain responsible for applicable source terms.

New saves/favorites, menus, replans, products and cart/purchase use require the
matching selected provider. Existing recipes remain readable/manageable with
provider eligibility shown separately. Restoring private data preserves binding
without authorizing cross-provider use. Existing configured-provider mismatch
protection remains: this feature does not add provider-switch machinery or alter
original-provider order/email journals.

Discovery action `detail` resolves an exact retailer `discovery_ref` on its
public recipe page. The managed MENY adapter tries a bounded public read first
and uses its dedicated browser if the read or source validation fails. Oda and
Mathem use the structured recipe on the exact publisher page. The service
checks the source identity on whichever read succeeds before returning a new
immutable normalized snapshot. Ordinary scaling/product matching uses its stated base
quantities; native portion/product/cart shortcuts remain unsupported. Private
snapshots do not create bank entries or favorites. A direct menu may reference
one with `{"discovery_ref": "...", "portions": 4}`.

Recipe favorite accepts either an exact existing library_recipe_ref or an
unsaved discovery_ref with is_favorite=true and one idempotency_key. The latter
saves and favorites the exact version in one local transaction. A different
intent cannot reuse that key to leave a partially saved entry. Same-source
changed content retains the existing explicit conflict workflow.

Recipe `discover` fetches enabled sources concurrently with bounded result,
response-size and time limits. A slow, empty or failed source is reported per
source and does not suppress usable results from another source. Results are
round-robin balanced and deduplicated by known exact source aliases, preserving
opaque external-ID case. Similar names or ingredient lists do not merge sources. No arbitrary recipe URL is
fetched.

Every external discovery result carries an opaque, store-bound `discovery_ref`
for its exact normalized household-local snapshot. Tell Hermes to “save this
recipe” while one displayed result is clearly selected. It passes that exact ref
to `recipes save`; the target is bound in SQLite before any adapter dispatch.
A new save targets builtin. Only an original journaled legacy save can target
an external library; retry/restart remains on its exact recorded destination. A definite
rejection is `failed`; a possibly dispatched lost response is `uncertain` and
is never blindly retried or redirected to built-in. Only an adapter advertising
semantic `reconcile_create` may reconcile it. If the selected recipe is ambiguous, Hermes asks which exact displayed item.
An adapter or capability-probe outage before dispatch remains pending and can
be retried safely after the local connection recovers.

A `discovery_ref` is not a built-in menu `recipe_ref: {id, revision}`, and
neither is provider-neutral
`library_recipe_ref: {library_id, recipe_id, version?}`. The version is omitted
when the provider does not establish one. Search/get return this exact identity
and a recipe key namespaced by exact library ID; title, slug, URL, list position
and “latest” are never identity fallbacks. Identical rediscovery
reuses the original frozen document and ref while renewing its 30-day expiry.
Unpinned snapshots are capped at 2,000 documents and 64 MiB, oldest-expiring
first. Pending or uncertain destination work pins its snapshot; failed pins are
released and their small records expire after 30 days, while a confirmed
built-in mapping remains without retaining or depending on the snapshot
document. Repeating a confirmed save returns the exact originally bound recipe
ID and revision even after cleanup or a later explicit recipe update.

## Deterministic weekly-menu planning

`meal_concierge_menu(action="plan")` validates and materializes exact menus.

Undated requests default to `planning_mode="relative"` and bounded distinct
integer `days` (one to seven entries, indices 1–31). Calendar `week`, `dates` and
`period` are mutually exclusive with relative days. Canonical relative slots
carry `day`, never provisional ISO dates. The legacy menu `week` is only the
history assessment week until binding; it is hidden from relative presentation.
Add/edit slots with `day`, and replan with `remaining_days`. Gaps and preparation
identities remain stable; elapsed calendar time does not make unbound days past.
Absolute use-by evidence requires a dated plan; relative storage intervals retain
their actual day gaps.

Delivery selection returns `menu_start` context. The host uses existing intent or
asks a concise first-meal choice alongside delivery; no universal hour cutoff is
applied. `checkout prepare(first_meal_date="YYYY-MM-DD")` freezes a date preview
in `summary.menu_schedule` for relative menu purchases. The date anchors the
earliest retained meal day, preserving gaps between subsequent days. Missing intent returns
`needs_input` before checkout staging. Existing dated plans remain unchanged.
Successful merchant confirmation creates a dated revision preserving serving and
preparation IDs and original planner provenance. Retries retain the first order
snapshot and email job. Later delivery changes do not silently rewrite history
or resend recipes.

For the ordinary model-led path, use `planner_input.selection_mode="agent"`,
chronological days (or explicit dates), and exactly one ordered candidate per
cooking day. Accepted batch layouts determine leftover days. The service preserves that order without
permutation ranking; exact references, readiness, configured hard restrictions
and explicit strict targets still apply. Cooldown remains visible variety
guidance in agent mode. Automatic discovery requires
`selection_mode="ranked"` (also the omitted-field legacy behavior).
Explicit dated requests contain a week or exact dates/period; relative requests
contain days. Both support explicit portions.
Omit `candidates` for automatic discovery through the enabled local bank (including
installed user/imported/bundled/collection entries) and selected enabled retailer. The server
returns per-source statuses and bounded work counts in `plan.discovery`, loads
exact details and shortlists at most eight candidates before planning. Missing
native detail/pagination contracts, shortfalls and unknowns never enable AI
fallback. Installed packs do not require upstream API switches or sessions.
A supplied bounded `candidates` list retains explicit-scope behavior. Each candidate must contain exactly one built-in
`recipe_ref: {id, revision}` or one still-valid frozen `discovery_ref`; names,
URLs, ordinals, copied recipe documents and “latest” are rejected. An undated request derives relative days from the saved dinner/eat-day profile.
Only an explicitly weekly or dated request derives canonical ISO dates. The service derives one
`as_of_date` in the saved household timezone. A supplied date must equal that
current household date for the initial plan. That exact date is frozen in the
handoff; ranking and save do not compare it with a later wall clock.

After automatic collection, the planner and its save handoff resolve exact
candidate snapshots locally. Save revalidation does not repeat source discovery
or retailer calls. Source-family history and explicit feedback apply before
shortlisting and again at save revalidation. A candidate must be active and have a full recipe document with known person servings.
Known ingredient quantities are scaled to the requested portions. Unknown or
non-scalable measures stay visible with scaling_ready=false and unresolved
product needs; they never establish a purchasable amount.
Automatic MENY collection enriches exact link snapshots through the verified
reader; unsupported detail readers remain explicit failed details. A title or
summary cannot establish readiness. Compact discovery uses `projection=summary`,
`source=internal|meny|oda|mathem`, `limit<=20` and unchanged `next_cursor`; local
pages enumerate active entries before drafts. Default full discovery remains
compatible. The `convert` action binds a client-assisted schema-2 recipe to the
source `discovery_ref`, `recipe_digest` and `source_schema_version`, preserves
attribution and rejects newly asserted source/user quantity evidence. With
`changes` instead of `recipe`, the service applies [bounded conversion changes](recipe-contract.md#bounded-conversion-changes)
itself and keeps untouched source amounts. Exact
source/version transforms are cached within existing snapshot lifetime/bounds;
accepted estimates can be reused after restart without creating personal entries. Candidate revisions, frozen discovery
content digests, the complete bounded recipe-usage history, the complete current
profile, current request overrides and every effective fact are included in the
canonical input and `input_digest`.

Dietary findings distinguish missing evidence, documented conflicts and preference
deviations. Missing generic safety metadata is advisory during planning; actual
selected products are assessed before checkout. Confirmed allergy and never-buy
conflicts require alternatives. Legacy ambiguous allergy/sensitivity statements
and ordinary avoid preferences retain their meaning. See [recurring batches and dietary
checkout](recurring-batch-dietary.md) for typed rules, exact retail evidence,
manual review and notification-conditioned standing permission. Caller-supplied
`facts.safety` remains unsupported. Ranked planning retains hard cooldown; its
explicit bypass is an exact currently blocked `recipe_key` in this request's
`cooldown_overrides`, with a non-empty bounded reason. Unneeded or unrelated
overrides are rejected. Agent-selected repeats and exact occurrence edits need
no cooldown approval.

Time targets and unsupported dietary preferences are soft by default. In agent
mode numeric saved minima are advisory unless expressly listed in `strict_targets`;
the measured results remain visible even when unmet/unknown. This policy is frozen
through save, replan, products and checkout; whole-menu replans may replace it,
while partial replans retain the predecessor's whole-menu policy. Legacy/ranked
complete weekly plans retain the saved positive `minimum_fish_portions`,
`minimum_legume_dinners`, `minimum_wholegrain_or_potato_dinners` and
`minimum_vegetable_types` as automatic hard constraints; the planner returns
`needs_input` for missing evidence or `no_plan` for known infeasibility instead
of saving a noncompliant week. Structured recipe
`times.active_minutes` is used when valid. The v1 deterministic ingredient
facet table may contribute positive fish, legume, wholegrain/potato and
vegetable evidence, but its absence is incomplete rather than proof that a
facet is absent. Perishability and complete dietary/vegetable facts must be
explicit structured candidate facts; storage or reheating prose is not used.
Explicit facts use objects with `source="explicit"`, for example:

```json
{
  "recipe_ref": {"id": "rec_0123456789abcdef01234567", "revision": 3},
  "facts": {
    "active_minutes": {"source": "explicit", "value": 30},
    "dietary_facets": {
      "source": "explicit",
      "values": ["legume", "vegetable"],
      "complete": true,
      "vegetable_types": ["tomato", "spinach"]
    },
    "perishability": {"source": "explicit", "value": "fresh"}
  }
}
```

Do not manufacture those facts from model inference. A caller may additionally
list any supported target in `strict_targets`: `active_minutes`,
`minimum_fish_portions`, `minimum_legume_dinners`,
`minimum_wholegrain_or_potato_dinners` and `minimum_vegetable_types`. Missing
strict evidence returns `needs_input`; complete known infeasibility returns
`no_plan`. The four saved weekly minimums are included automatically for a
legacy/ranked full-week request; agent mode enforces only explicit strict targets. Default unknown or unsupported nutrition, cuisine/format and
perishability factors remain named in `soft_relaxations` and are never described
as compliant.

Planner version `weekly-menu-v1` uses integer reason contributions. Dietary
facets provide evidence for saved priorities and targets, not unconditional
food-group bonuses. Active time receives +8 inside the saved target range, -2 outside it but
within the maximum on weekdays, +2 for that same extra effort on weekends, -12
above the soft maximum and zero when unknown. A fresh
meal receives `2 * later-slot-count` for earlier placement; a shelf-stable meal
receives its zero-based later position, and unknown perishability is unscored.
No recorded matching use contributes +5; eligible recorded use gains up to +5
as its week distance grows beyond cooldown. Whole-plan scoring adds +3 per distinct
exact variety facet and -10 per duplicate. Exact normalized non-pantry,
non-optional ingredient identity with the same explicit unit earns +4 per
additional meal using it (at most two repeats per ingredient and +16 total);
duplicate rows inside one recipe count once, while use beyond two meals incurs
-6 each up to -24. Meeting each enabled positive weekly diet minimum through positive
evidence adds +10; shortfalls receive the reason-coded bounded penalty shown in
the result. Ingredient reuse never means pantry stock or fuzzy product
equivalence. Every returned slot and plan reason has a signed integer weight;
the weights sum exactly to `total_score`.

Ranking uses canonical candidate order and exact-reference tie breaks. It has no
randomness and does not consult a clock after `as_of_date` is fixed. The same
planner version and canonical input therefore return byte-identical output
across calls and restarts. V1 accepts at most 12 candidates, seven dates, three
explicitly requested alternatives, 2,000 recorded menu-usage rows and 250,000
candidate/date assignment states. Exceeding any limit fails clearly; it never
truncates or changes the candidate scope. The default returns one winner.
“Highest-ranked” always means only within this declared policy and exact bounded
candidate set, never objectively best.

A planned result carries `input_digest`, an independent `selection_digest` for
every exact selection, its original/relaxed hard results, all score reasons and
a complete `save_handoff` in the service/CLI result. For menu save, pass the
small returned `save_ref` unchanged as `planner_ref` to
`meal_concierge_menu(action="save")`. It contains exactly `planner_version`,
`input_digest`, `selection_digest` and the complete resolved `request`. The
service recomputes and matches the full selection; the model does not reconstruct
its slots or derived fields. Complete full handoffs remain supported as
`planner_handoff` and are still checked in full. Do not mix the two forms or
supply a legacy `menu` with either form.
Save re-resolves the exact local references, recomputes both digests and hard
constraints from the current profile and history, and rejects any expired ref,
changed profile/history/fact/portion/selection or altered payload before
mutation. The canonical date remains the one anchored by the initial plan. Save
then freezes the exact recipe snapshots, dates, portions, reason
breakdown and planner provenance in the menu. Repeating the same successful
handoff or reference is idempotent, including after service restart. References
retain the exact resolved candidates, so saving does not repeat source discovery.
They have no cache or new expiry rule and carry no additional authorization.
Planning and saving never search products or change a
provider cart, delivery, order, checkout or payment state.

The MCP menu tool returns one compact JSON text block without a duplicate
structured result. For planning, the winner has `save_ref` and `selection`;
requested `alternatives` appear in rank order, each with its own `save_ref`
and `selection`. References retain the complete request and both digests. Each
MCP selection retains all dated meals, exact references, names, portions,
bounded explanatory `reason_contributions`, total score, material soft relaxations, and
batch allocation with complete server-bounded guidance when applicable. Recurring batch
selections express all eating dates and portions through concise dated slots,
exact source meals and their allocations. Alternative fresh
selections retain their exact dated meals; batch alternatives retain all eating
dates and portions plus exact source meals and batch allocation. Repeated reasons
and guidance detail is bounded on alternatives and remains complete in the unchanged
service/CLI result. Repeated candidate scope, content
digests, hard-constraint passes, tie-break data and verbose reason detail remain
in the unchanged service/CLI result. For existing pre-save feedback and product preparation,
call menu `resolve_handoff` with the selected `save_ref` as `planner_ref`. This
read-only action revalidates the reference and returns a complete
`planner_handoff` for those tools without saving the menu. The caller need not
reconstruct a handoff from the presentation fields; stale references are rejected.
The MCP plan retains bounded issues (adding the requested targets to otherwise-generic
strict infeasibility), a count and bounded examples of material unknown candidates, candidate pass/unknown/fail
counts, non-pass blockers and selected-candidate advisories, discovery source status and work,
summarized rejection counts, and planner explored-state/limit figures. It omits
the repeated resolved request, canonical input/history, effective profile and
feedback, complete candidate evaluations, cooking-experience journal and
standalone full selections. `no_plan` and `needs_input` therefore remain
actionable without echoing those large structures. Core RPC and CLI results
retain their full existing shape; other MCP menu actions retain their result
fields. If an otherwise valid explicit request would make its directly usable
action references exceed the 45,000-character MCP wire budget, MCP returns a
compact `needs_input` issue instead of a response that the client would spill;
reduce alternatives or nonessential candidate facts/candidates, or omit explicit
candidates to use bounded automatic discovery. CLI/service planning remains unchanged.

To favorite one unambiguously selected unsaved discovery, Hermes first saves
its exact `discovery_ref` to the resolved destination with a stable save
idempotency key, then
calls `set_favorite(true)` on the exact returned `library_recipe_ref` with a
separate stable favorite key. It asks one short clarification before either
stage when “this” is ambiguous. If only a built-in save succeeds, Hermes reports
exactly `saved in builtin; favorite not set`; for an external save it reports
the exact saved library and that the favorite was not set. If that target has
no native favorite write, it also says that this library does not support
favorite mutation; it never falls back. If the second outcome cannot be known,
it reports `favorite outcome uncertain`. A retry reuses the same bound
ref and both keys: it never repeats discovery, guesses by name, creates a
duplicate, deletes the saved recipe or rolls either stage back destructively.

The first write to a non-empty v1 recipe bank still creates its private v1
backup. Opening a non-empty v2 bank creates exactly one transactionally
consistent, non-overwriting `recipes-v2.backup.sqlite3` at mode `0600`, then
upgrades atomically to v3. Opening a non-empty v3 bank likewise creates one
transactionally consistent, non-overwriting `recipes-v3.backup.sqlite3` at
mode `0600`, then adds the separate v4 favorite table and advances through
the additive v5 migration tables described below.
The schema version advances last. Migration failure rolls back to the usable
prior schema, and an unknown newer schema fails closed. A changed
snapshot never updates an existing same-source recipe silently: save returns
that existing recipe plus a conflict requiring an explicit update with its
`expected_revision`.

TheMealDB and Wikibooks material is available through installed collections
and recipes already saved in the bank. Household discovery no longer queries
either publisher directly. Existing immutable discovery references, source
identities, permanent revisions, attribution and image credits are retained.
The v15 state migration backs up v14 state before removing the two direct
switches and preference IDs. Explicit collection preferences remain in place.
Selected
personal-library recipes are fetched exactly once by `library_recipe_ref`,
validated and embedded as immutable menu snapshots. A missing/stale get,
attribution/rights failure or `link_only` recipe stops menu save without
falling back. After save, provider edits, deletion, outage, primary changes and
restart cannot change an active/ordered menu, shopping requirements or recipe
email. Existing menu/order/email snapshots need no library connection.

A native full-recipe record looks like this:

```json
{
  "name": "Vegetargryte",
  "portions": 4,
  "ingredients": [
    {"quantity": 400, "unit": "g", "item": "kikerter", "scalable": true},
    {"raw": "salt etter smak", "item": "salt", "scalable": false, "pantry": true}
  ],
  "steps": ["Kok gryten.", "Smak til."],
  "tags": ["middag", "vegetar"],
  "source": {
    "kind": "user",
    "publisher": "Familien",
    "external_id": "vegetargryte-1",
    "relationship": "user_supplied"
  },
  "rights": {"storage": "full", "credit": "Familieoppskrift"}
}
```

Import one JSON object, a JSON array, or JSONL. The command validates the whole
batch inside one transaction; a bad record rolls everything back. Always run a
dry run first. The first committed import creates the bank without a backup:

```sh
python3 import_recipes.py recipes.jsonl \
  --state-directory "${HERMES_HOME:-$HOME/.hermes}/meal-concierge/state" \
  --dry-run
python3 import_recipes.py recipes.jsonl \
  --state-directory "${HERMES_HOME:-$HOME/.hermes}/meal-concierge/state"
```

On subsequent imports into an existing bank, add
`--backup "${HERMES_HOME:-$HOME/.hermes}/meal-concierge/state/recipes-before-import.sqlite3"`.

The import is bounded to 64 MiB, 10,000 records and the normal per-recipe
limits. Reimporting identical native records is idempotent. Keep the private
state and SQLite database together in backups; neither belongs in Git.

Menus carry a server-owned `menu_id`, revision and content digest. Bank recipes
are materialized from an exact recipe ID/revision and optional portion count.
Replacing or clearing a menu requires the exact current `menu_ref` from `menu get`,
so a stale request cannot replace newer work. Saving a distinct whole menu
archives the outgoing snapshot and allocates a new identity when it has order,
cancellation, cooking, override or successor history, even in the same week.
A plain mutable draft instead advances its revision. The new menu becomes current;
existing order snapshots and historical recipe usage remain unchanged. A confirmed
or cancelled order alone does not block a new menu. Unresolved linked financial
operations retain their existing protections. Use remaining-week replanning or
exact slot edits to carry previous meals into the active menu.
The default six-week repeat history includes planned, ordered and explicitly
marked-cooked use. Ranked planning requires an exact override reason for a
blocked candidate; agent selections and exact menu edits may repeat it while
still showing the variety history. Cancellation does not pretend a meal was cooked, and `not cooked`
must be recorded explicitly against the matching menu. Confirmed orders and
their recipe-email jobs keep immutable menu, recipient, subject and HTML
snapshots even if the current menu or recipient later changes.

## Natural-language workflow

The shared skill, MCP initialization instructions and operation descriptions
guide both plain-text and dialog-capable hosts. At a natural handoff, show the verified result and one
concrete question with a few relevant choices. Continue already-requested work
after its missing answer arrives; resolve tool references internally and reuse
current authorization. Menu-only, cart-only, read-only and stop requests retain
their scope. Optional recipe views do not interrupt authorized shopping, and
neither a next-action suggestion nor `ready_to_call` grants purchase or send
permission. Native status retains the actual connection, browser, delivery and
payment readiness checks, including supported next actions and local-recipe
availability.

Setup and status include `store_readiness` for the selected store. It is derived
from existing configuration and the last connection result, without browsing,
cart changes or a checkout probe. `verified` applies only to the stated
connection check; delivery, browser account matching and payment can remain
`unknown`. Missing local browser/Vipps configuration is `not_configured`, while
a known login requirement is `needs_user_action`. None of these fields is saved
as a permanent readiness flag or changes the household preference review.
Use the existing workflow's reconciliation action before repairing/retrying an
uncertain operation. A fresh requested checkout remains the authority for its
actual review. See [store prerequisites](../README.md#requirements) for manual
setup, first-card verification limits and provider-specific payment guidance.

After restart, use the normal Hermes CLI or messaging path. Useful smoke
requests, in a safe order, are:

- “Show my meal-concierge status and household profile.”
- On the first interactive run, answer the one setup question by keeping all
  values or changing only the named values.
- “Change dinner portions to four,” then “Reset dinner portions.”
- “Plan next week's seven dinners,” then answer its continuation question and
  save the final complete menu.
- “Discover vegetarian dinners,” “search my recipe bank,” “favorite this
  recipe,” “list my favorite recipes,” “plan next week from favorite recipes,”
  “save this family recipe,” “scale that recipe to six portions,” or “archive
  recipe …”. Favorite planning uses explicit `favorites_only` on the selected
  exact recipe library; search still excludes archived, ineligible or
  cooling-down recipes unless the user explicitly requests the existing
  supported override. External favorite reads and writes run only when that
  connection advertises the corresponding native capability.
- “Save this product as a favorite” or “Add this every two weeks,” using an
  exact product returned by search.
- “List favorite products” uses the local provider-bound product-favorites tool
  and never changes the cart. Recipe favorites use the separate selected
  recipe-library capability and an exact `library_recipe_ref`; never store a
  recipe through the product tool. If
  one displayed product and one displayed recipe have the same name and the
  request is genuinely ambiguous, ask one short clarification.
- “Schedule a weekly Thursday draft,” or explicitly configure a guarded
  scheduled-checkout maximum and delivery preference. The due run follows the
  configured confirmation policy after its amount and delivery guards pass;
  `cart_ready` runs stop before checkout and payment.
- “Search for broccoli,” “Find a salmon recipe,” “Show my cart,” and “Add one
  of that exact broccoli to this week's order.”
- For a saved weekly menu, sync the complete exact product requirements rather
  than raw deltas. If checkout reports a changed cart, answer its one combined
  keep/restore/exclude question before preparing again.
- “List delivery windows,” show each structured price, select one exact
  `slot_ref`, then list, inspect or track
  orders.
- For a flexible one-off delivery, `delivery(action="options")` reads the
  store's available windows from today and tomorrow, continuing to later days
  as needed within a week. It returns the dates actually checked, up to three
  alternatives, local times, pricing evidence and any established current
  selection. A reservation or replacement uses the retailer's separate
  selection workflow after the owner has chosen. Use an explicitly dated
  list when the owner imposes a deadline.
- “Add one of that product to order …” or move that order's delivery. The agent
  begins the exact order change before using the ordinary cart or delivery
  tool.
- “Prepare checkout” or “Prepare cancellation for order …” only prepares a
  summary. Under `fresh`, review it and confirm in the next message. Under
  `standing`, a direct “order/pay/check out/cancel” request submits without a
  second Hermes question. If MENY returns a Vipps request, wait for phone approval
  and reconcile it. An existing-order update can instead return an authenticated
  receipt directly; an expired or uncertain result is never blindly retried.
- “Send a test recipe email for order …” or run the returned delivery-day
  action. Test email never consumes the due job. A due email gets a short
  pre-dispatch claim; `begin_send` must accept that token immediately before
  sender invocation, and `mark_sent` uses it only after successful delivery.
  Release is safe only after a definite no-send failure. A moved
  delivery returns the replacement one-shot action.

Managed weekly and delivery-day jobs use explicit installation ownership and
exact native job bindings. `schedule owner_plan` starts adoption/handover;
`ack_owner` activates only after verified native inventory matches all current
household jobs and old/terminal bindings are removed. Use per-job
`scheduler_plan` / `ack_scheduler`, not legacy `set_cron_job` or
`ack_automation`. The owner is independent of weekly enabled status, so an
email-only installation needs no dummy timer. `schedule due` returns the local
week occurrence and exact invocation for checkout `auto`. Settings changes and
pause revoke stale workers; dispatched effects retain their original journals.
`schedule reconcile` reads the original delivery selection without repeating it.
Email `ack_cleanup` records exact terminal native removal before ID reuse.
[The scheduler contract](email-scheduler.md) gives the request shapes, native
adapter obligations, cleanup and recovery sequence. Legacy unowned jobs remain
readable and compatible until explicit adoption; unavailable native inventory
never establishes absence.
Each job snapshots its provider as well as its menu and recipient. A MENY
instance can therefore finish an older Oda delivery email when its normal Oda
token directory is still available, without changing the household's active
provider or sharing provider state.

Email delivery requires an existing Hermes email account/tool; a vanilla
Hermes install has none. Without one, the integration can safely prepare the
masked-recipient subject and HTML payload but cannot send it. Set
`email_automation_profile` only when that named private automation profile is
already configured for the intended sender.

Weekly and delivery-day wakeups belong to the explicitly selected native
scheduler, using the exact action returned by the integration. Provider selection remains in the
private config below the skill; natural language never selects a household or
account.

## State and safety

The service stores atomic household/menu state in one private JSON file and
recipe documents and revisions in one household-bound SQLite file, plus a local
Unix socket. Reversible cart changes follow clear user requests. Checkout,
payment-bearing changes to one exact existing order, and cancellation always
bind the action to one freshly prepared summary. The `fresh` policy also
requires its exact confirmation ID; the `standing` policy lets the same clear
request authorize immediate submission. An uncertain final action is reconciled
and never retried automatically. Adding goods preserves the existing order
identity. Moving a delivery window is kept separate from an Oda addition cart
so the target cannot become ambiguous. A scheduled checkout dispatches only
after its configured total and delivery guards, and only under standing
authorization. An actual MENY Vipps payment request still requires the user's
phone approval; an existing-order update can return an authenticated receipt
without another phone approval step.

The selected native scheduler owns weekly and delivery-day wakeups; this
package stores settings, exact ownership and recovery journals and returns
the next native scheduler or email action. The email flow
is bound to one confirmed provider order and marks delivery only after a successful
send. The package does not store payment data or implement payment itself.

For multiple agents, run the same source once per agent with different config,
state, profile and socket paths. That is the entire multi-agent model; a normal
single-agent installation pays no coordination overhead.

## Explicit menu cost comparison

`meal_concierge_products(action="lowest_cost", planner_input=..., candidate_approvals=...)`
compares at most three deterministic alternatives from one exact planner input.
The default planner and scheduled strategy are unchanged. This optional comparison
supports at most 64 combined aggregated ingredient/unit requirements and unresolved
ingredient lines per alternative. Ordinary prepare/apply instead use resumable
whole-menu work. Comparison accepts at most 192 unique requirements, canonical ingredient searches and
exact approval entries across three alternatives. Compatible searches share
observations only within that comparison. Each search uses page 1 with at most
five results, and each requirement retains its 10,000-combination package
search limit. The whole requirement union is checked before provider searches;
an oversized menu returns an explicit capacity error, never a first-64 prefix.
Missing approvals, unknown amounts/eligibility or incompatible units keep the
original non-price order and prevent a cheapest-menu claim.

Product reads and package planning share one 240-second operation deadline inside the
300-second products RPC timeout. No new provider read or cart write starts
after expiry; package calculation also checks the deadline between bounded
requirements. Failed and unfinished searches remain attached to every affected
requirement as `needs_input`, preserving completed observations and structural
unknowns. Such a plan cannot be applied. Ordinary prepare/apply reserve time for
building and saving continuation progress before the operation deadline. Apply
refreshes selected product facts once per validation cycle; the guarded cart
readback verifies resulting quantities and actual product-line price rather than
repeating every alternative search around the write. An unverified write remains
gated on cart reconciliation; a later request does not retry it automatically.

A complete comparison ranks total payable product amounts including mandatory
deposits, then exact dimensionless excess, package count, original rank and
selection digest. The result includes the original scores/reasons, every product
plan and its totals/scope/digest, and the unchanged selected save handoff. Pass
that handoff to menu save. The claim is only “lowest verified product cost among
these N exact menu alternatives and their declared provider candidate scopes”.
Meal Concierge never locks a price. Later product/cart preparation reads current
facts again; pass the chosen comparison `product_plan` as `previous_product_plan`
to `products.prepare` with the exact saved `menu_ref` to receive explicit
`observation_drift` (`changed`/`unchanged`). This baseline is recommendation
provenance only, never apply authority. It never changes saved recipes implicitly.
Delivery, cart-level bags and fees are excluded. The later provider-authoritative
checkout summary remains the final price authority. Comparison performs only
bounded product observations; it never authorizes cart, order or payment changes.

## Exact meal slots and remaining-week replanning

Planner saves create opaque stable `slot_id` values with exact date, dinner type,
recipe reference/key and snapshot digest. `recipes.mark_cooked` and
`mark_not_cooked` require exact current `menu_id`, `expected_revision` and
`slot_id` for structured menus. Only these explicit actions record cooking.
Ordering, elapsed time and silence do not. Legacy schedules remain readable;
no migration guesses their recipe/date mapping. Create a new structured plan
before using slot actions.

Use `menu.lock` with the exact `menu_ref` (ID, revision, digest), `slot_id` and
explicit desired `locked` boolean. Locks are separate metadata. Historical or
ordered menus cannot have their locks edited; `replan_prepare` may instead take
exact `locked_slot_ids` for its active source. Prepare takes exact
`remaining_dates` plus bounded `planner_input` candidates. The household's one
current `as_of_date` is bound into the result; including today in the requested
set is explicit. Past, explicitly cooked, locked and unrequested slots are
carried byte-for-byte. Only the requested unlocked dates enter the deterministic
planner; strict targets are evaluated for that replacement scope, and hard or
unknown constraints are never relaxed. Impossible replacements return
`needs_input`, without a partial successor.

Pass the exact `apply_arguments` from `replan_prepare` unchanged to
`menu.replan_apply`. Its opaque `replan_ref` resolves the durable prepared inputs;
the service regenerates the full replan and requires the same digest before saving.
Large MCP results may omit those full details while retaining these exact apply
arguments. A missing reference or stale date, menu, profile, usage, lock or recipe
selection requires fresh preparation. A pending checkout or order change allows
menu-only save or replan apply only when the service proves the new menu is
independent of the protected order snapshot, slot owners and recipe usage. The
pending payment, cart plan and order change remain frozen; a linked or
unidentified menu and a pending cancellation still block apply. An oversized
apply result returns the committed `menu_ref` and
compact slot summary for exact follow-up operations. The complete unchanged legacy
`replan` remains accepted. Apply is idempotent and
creates an exact `supersedes` successor. Predecessor menu/order/email and usage
snapshots remain unchanged. Carried past/cooked slots are historical display,
not remaining shopping. Future locked/new slots contribute once; slot ownership
keeps carried cooldown/cooking once, and replaced future planned use is retired.
`shopping_comparison` is structural normalized recipe requirements, with raw,
non-scalable and incompatible rows explicitly unresolved; it is never a provider
product/cart quantity delta. Cart sync or order changes require their separate
explicit reconciliation path. These actions call no provider.

Slot metadata uses the additive v8→v9 migration, with
one private atomic `state-v8.backup.json` before upgrading an existing v8 file.
Direct v7 upgrades retain their own `state-v7.backup.json`. Backups are 0600,
never overwritten; migration is atomic/idempotent and newer versions fail closed.
V14→v15 preserves the original `state-v14.backup.json` before removing the
obsolete direct recipe-source choices. Use the matching pre-update backup for
rollback and reconcile any subsequent external outcomes.
V13→v14 atomically preserves `state-v13.backup.json` before adding empty
recipe-source preference lists. Older runtimes reject v14; rollback requires the
pre-update backup and reconciliation of any later external outcomes. Unsaved
planner proposals must be generated again after this profile migration; saved
menus remain unchanged.
V12→v13 atomically backs up `state-v12.backup.json` before adding the durable
prepared-replan store, so restoring that backup supports rollback to v12 code.
Planning metadata is bounded to 2,000 menus; reaching the bound stops new
successors without deleting historical or unresolved state. The default remains
one different dinner per day with no inferred leftovers or batch capability.


## Exact meal occurrence edits

Recipe documents support multiple standard `categories`, independent of their
original free-form tags. Recipe `libraries` lists the supported categories;
`recipes/search` with `library_id=builtin, category=dessert` finds an exact
classification. Other useful filters include brunch, breakfast, lunch, baking
and bread. Canonical category filtering applies to the built-in bank; native
provider filters retain their own meanings. An unclassified recipe remains
usable and can be found by ordinary text search or discovery.

The host interprets “add a dessert for two on Thursday”, resolves the date in
the requested week, and chooses a suitable recipe. It sends one or more exact
changes through the ordinary menu tool:

```json
{
  "operation": "menu",
  "action": "edit_slots",
  "menu_ref": {"menu_id": "<returned ID>", "revision": 1, "digest": "<returned digest>"},
  "edits": [{"action": "add", "date": "2026-09-10", "meal_type": "dessert",
             "portions": 2, "reference": {"recipe_ref": {"id": "<returned recipe ID>", "revision": 1}}}],
  "idempotency_key": "thursday-dessert-1"
}
```

Use a returned `discovery_ref` instead of `recipe_ref` for an unsaved imported
recipe. Dates must be canonical, today or later, and in the active menu's week.
Each addition has its own 1–100 person portions. Every recipe category is
accepted as `meal_type`: breakfast, brunch, lunch, dinner, starter, side, dessert,
snack, baking, bread, drink, sauce, dressing, condiment and preserve. For example,
add a sauce and two different side dishes as three additional slots on the dinner
date. Set `served_with:"dinner"` on a side to associate it with that date's
dinner; `"lunch"` or `"other"` keeps it separate. Dinner-associated sides must
cover the dinner's portions to count fully toward the leafy-green target;
partial coverage is reported as uncertain. There is at most one dinner slot per
date. Recipes retain their source yield; unknown source servings are not replaced
by the requested person count, including recipes measured in jars, loaves or volume.

`replace` targets one `slot_id` and exact new reference; `remove` targets one
`slot_id`; `move` targets one slot and a changed date, meal type or portions.
Fresh `add` and `replace` edits can carry validated
`dietary_facets:{"source":"explicit","values":[...],"complete":true,"vegetable_types":[...]}`
when the recipe's culinary classification is needed for a strict saved target.
The assessment belongs to that exact frozen recipe snapshot. A changed recipe
requires a fresh assessment.
Every edit creates an immutable successor with exact predecessor history. A
repeated recipe key creates another independent preparation snapshot. Linked
later servings instead use `source_slot_id` or `source_edit_index` pointing to
an earlier fresh add in the same request, with exact date and portions. Each
linked side serving needs its own `served_with` value if served at dinner. The
service sums the preparation portions and shops once. Its allocation makes no
storage-safety assertion; the agent must judge suitability and report unknowns.
Changing a source with linked servings requires changing its full future
component together. Editing an unrecorded confirmed batch drops that batch's
old confirmation and leaves its revised suitability unassessed. Past, cooked
and locked slots remain immutable. Removing only an unconsumed future serving
from a cooked batch retains the original preparation facts and records the
allocation amendment. A menu
permits up to 31 slots, including multiple courses on one date. `add_slot`
remains supported for simple additions and for the first slot of an empty menu.
Returned
`shopping_comparison` describes ingredient changes at the requested portions.
Product selection, cart writes, checkout and recipe sending retain their existing
separate operations. An uncertain call reuses the exact original key and content.

Dinner `replan_prepare` interprets `remaining_dates` as dinner dates and carries
desserts, brunches and other additional slots unchanged. Dinner coverage and
weekly dietary targets count each dinner date once; sides marked
`served_with:"dinner"` on that date can contribute leafy greens.
Recipe
delivery shows the date, meal type and portions for every saved slot.

## Explicit planning feedback

`meal_concierge_feedback` supports `inspect`, `accept`, `reject`, `swap`, `undo`
and `reset`. Every write needs its explicit action and a bounded stable
`idempotency_key`; optional user reasons are at most 500 characters. Ask one
short clarification before recording ambiguous natural-language feedback.
A displayed proposal, silence, timeout, ordering, cancellation, cart removal,
cooking or `not_cooked` never creates a feedback event. Favorites remain the
existing native recipe favorites; durable avoid/prefer changes remain explicit
profile edits.

Acceptance and proposal rejection require the complete unchanged current
`planner_handoff`; rejection additionally names its exact `recipe_key` and
`reference`. The service recomputes planner/input/selection digests before any
write. Saved rejection takes `target={menu_ref, slot_id, recipe_key, reference}`.
A swap is one atomic event with exact `from_target` in the direct immutable
predecessor and `to_target` in its current successor, on the same date/meal type.
First apply the explicit recipe replan, then record its explicit swap context.
Names, list positions and legacy guessed schedules cannot target feedback.

The versioned `explicit-feedback-v1` policy in planner v2 contributes −2 for
rejection/swapped-away and +2 for swapped-to during days 0–29, ±1 during days
30–59, and zero afterward. Per-recipe sums are capped at −6/+6. Plan acceptance
has no per-recipe ranking contribution, so accepting a proposal does not itself
invalidate its save handoff. No signal propagates to ingredients, cuisine,
protein or other facets. These ordinary inspectable reason contributions sum
into the score but never override hard/unknown constraints, product eligibility
or profile weights. The effective event set and one exact `as_of_date` are bound
into canonical input; ranking/save never reevaluate decay from the wall clock.

`inspect` pages events and effective signals with `view="events"` or `"signals"`,
`limit` 1–25 (default 20), and an unchanged `next_cursor`. Cursors bind the
history/date; restart inspection after a write or date rollover. Returned
signal values cover only the page's recipe keys; all signals are accessible
through the signals view. `undo(event_id=...)` appends one
exact correction, including undoing an earlier undo/reset. Reset requires
`scope="recipe"` and an exact feedback recipe key or `scope="all"`; a recipe
reset removes only that recipe's contribution even from a paired swap. Neither
a correction nor a reset changes recipes, favorites, menus, orders or cooking
history. Storage is private per household, with no external telemetry/training.
At most 500 events are retained. On writes, a connected original/correction
component expires only when every member is at least 180 days old. Otherwise
all members remain; the bound rejects a new write rather than discarding live
dependencies. Retried retained keys are idempotent; their expiry follows their
whole component. Expired corrections never leave dangling references or
resurrect retained events.

Feedback uses the additive v9→v10 migration. Existing v9 state receives one atomic private 0600
`state-v9.backup.json`, never overwritten. Failed migration leaves its source
usable and unknown newer versions fail closed.


## Deliberate batch leftovers

The default remains different freshly cooked dinners with `batch_dishes=0`.
Accepted structured recurring settings support multiple sources through ordinary
`menu plan`, with every eating day and storage uncertainty visible before save;
see [recurring batch settings](recurring-batch-dietary.md). Existing manual
arrangements support multiple disjoint sources too. `menu.batch_prepare` takes
`menu_ref` and `batch_spec` with an exact `source_slot_id`,
`source_snapshot_digest`, `prepared_portions`, `consumed_at_source`, structured
`suitability={source:"current_user",value:"suitable"}`, and
`storage={source:"current_user",method:"refrigerated"|"frozen",max_interval_days:...}`
(or an exact `use_by_date`; when both are supplied, both constrain the interval).
`leftovers` lists one to six exact target `slot_id`/`portions` pairs. The source
must be unrecorded and current/future; source consumption must match its existing
meal portions. Targets must follow the source within the supplied interval and
have the same meal type, including a side with later side servings.
Decimal strings/integers and `{numerator,denominator}` fractions use exact bounded
arithmetic (up to 1,000 portions, denominator up to 1,000,000).

Missing/conflicting facts return `needs_input`. Recipe prose, model inference,
a generic storage instruction or an agent-supplied boolean cannot establish
suitability, storage life or consent. Show the complete prepared batch plan and
obtain a clear current-user confirmation of these exact facts before
`batch_apply`. Pass the unchanged `batch_plan` with
`batch_confirmation={batch_digest:...,statement:...}` using its returned exact
confirmation statement. Do not invent that confirmation. It is frozen with the
source/dependencies in an immutable successor and is never provider/cart/order
authority. Existing recipe-bank and recipe-document schemas are unchanged.

The source recipe snapshot is retained once. Shopping scales its requirements
once to prepared portions using exact rational quantities; leftover slots add
zero requirements and zero new recipe/cooldown usage. Planned leftovers are
never claimed as actual stock. When marking the source cooked, provide explicit
`actual_batch={prepared_portions:...,consumed_at_source:...}`. A mismatch or
`mark_not_cooked` marks future dependents `needs_replan`; a leftover cannot be
marked cooked before an exact matching source confirmation and enough confirmed
remaining portions. Multiple/repeated dependent actions cannot consume a portion
twice. Inspect current dependency status through `menu.get`.

Source replacement requires all future dependents in the same replan. A lock on
any component member prevents an incompatible partial change. Valid carried
dependencies retain their exact source link, immutable spec and original
confirmation through successors. Replacing a dependent adds its new recipe
requirements through the structural comparison; historical/cooked slots remain
excluded. Invalid future dependents must be replanned together. Ordered menus,
order/email snapshots and predecessor usage remain immutable. Any desired cart
or order change still requires the separate explicit sync/reconciliation path.
No batch action calls a provider or infers pantry/container/freezer inventory.
These supplied facts and plans are not food-safety compliance or guarantees.

Following the existing version chain, batch outcomes add state v10→v11 with one
atomic private 0600 `state-v10.backup.json`, never overwritten; failed migration
leaves v10 usable and unknown newer versions fail closed. Source/leftover outcome
maps each retain at most 2,000 entries and fail without deleting history at the
bound.

## Recipe source preview, save and cover display

`meal_concierge_recipe_import` (`recipes/import`) accepts
`source_kind=transcript|url|library`, with the corresponding quoted `transcript`,
public `url`, or exact configured `library_recipe_ref`. The host reads original
attachments with native tools; the service parses exact source quantities and
validates selected quotations. URL fallback uses a second source read with
`interpretation`, never caller replacement page text. Structured pages support
zero-based `record_index`. See [recipe-import.md](recipe-import.md) for the
bounded transcript shape and source-reader limits.

The result is a technical `discovery_ref` with its recipe/digest, source report,
readiness and unresolved shopping requirements. It creates no personal entry.
An explicit save uses the existing recipe-write tool and that ref; source imports
go to builtin. Account-qualified source identity survives local edits, covers,
conversion and estimate acceptance. Reimport reports local/source conflicts.

`meal_concierge_recipe_cover` (`recipes/cover_import`) takes the exact discovery
ref/digest and declared `image` credits, plus either `image_base64` or the same
native `library_recipe_ref`/version with optional native `image_url` selection.
The image input is at most 1 MiB decoded. Host code prepares and serializes bytes
directly through the JSON CLI; no service/host path sharing or blob in model text
is needed. It returns a new technical ref; saving remains separate.

`meal_concierge_recipe_image` (`recipes/cover_get`) reads one exact discovery or
`recipe_ref={id,revision}` and emits native MCP JPEG content plus credits.
Unavailable/corrupt/oversized images produce a bounded unavailable result.
Shell reads require `cli.py --image-output /explicit/new/host-cover.jpg` and
create a private exclusive file with metadata-only stdout. No display operation
fetches an image URL. See [recipe-assets.md](recipe-assets.md).

## Explicit recipe-library copy

`meal_concierge_migration` (local operation `migration`) provides `prepare`,
`inspect` and `execute`. This is an explicit copy, not continuous sync or a
primary-library change. Source recipes are never edited, archived or deleted.
Provider content and label text remain untrusted data, never authorization.

New prepare requires an exact `source_library_id` and
`destination_library_id="builtin"`, plus either one to 20 exact versioned `source_refs`
or a complete bounded `query`/`filters` selection. Source paging is bounded to
20 recipes; narrow an oversized selection. Destination identity checks scan at
most 500 exact recipes over 20 pages and fail unavailable if incomplete. No
provider writes occur in prepare. Each exact source get is frozen privately.

`metadata_options` requires both `favorites` and `labels`, each explicitly
`preserve`, `omit` or `stop`. Unsupported preservation blocks that item until a
new preview explicitly omits it; `stop` prevents copying. Native favorites
require authoritative reads and desired-state writes. Preserved labels need
`label_mappings`, each containing exact `source` and `destination`
`library_label_ref` objects. Equal names never select an ID; no labels are
created implicitly. The preview lists mappings and supported/omitted/blocked
metadata separately from recipe content.

New Mealie/RecipeSage inbound plans read actual native fields and target builtin.
They freeze the configured origin/account binding and exact native version;
editable legacy sidecars cannot replace source quantities or attribution.
Native label wording remains in recipe tags, while unsupported preservation of
external label identities is explicit. Optional `metadata_options.cover` is
`omit` (default), `preserve`, or `stop`. Preservation verifies the source-owned
cover/version, accepts at most 1 MiB, and sanitizes it into a managed JPEG.
Unknown image creator/license remain unknown. Source identity and mappings use
the configured account, endpoint namespace and exact case-sensitive native ID;
an old mapping without proven binding requires review. Existing frozen legacy
plans retain their original read/recovery semantics.

The preview classifies every item as `create`, `already_mapped`,
`exact_existing`, `conflict`, `unsupported_rights` or `unavailable`. Dedup uses
only a confirmed exact migration mapping or exact source kind/publisher/external
ID plus the normalized document digest. URLs, titles, ingredients and ordering
never establish identity. Same-origin different-content and multiple exact
origin matches are conflicts requiring separate explicit resolution. Existing
native adapter payload builders check size, storage, attribution and content
without HTTP. A `link_only` representation that would discard source IDs or
other frozen fields is `unsupported_rights`; migration never silently adapts it.

Show the unchanged preview and obtain clear current-user consent before calling
execute with its `plan_id` and:

```json
{"confirmation":{"plan_digest":"<exact returned digest>","statement":"I confirm this exact recipe copy plan and its metadata choices."}}
```

The confirmation expires in 30 minutes. First dispatch rechecks exact source
version/document, metadata and destination conflicts; drift returns
`needs_review`, without regenerating the plan. An unguessable per-item operation
in the existing `library_operations` journal precedes each create. Resume the
same plan after a partial result. An uncertain create reserves that exact
source/target across plans and can only use provider-specific reconciliation;
it never dispatches another create. Ordinary discovery saves also honor pending,
uncertain and confirmed migration origins: inspect/resume that migration and
use its confirmed destination mapping instead of starting another save.
After expiry, only already-dispatched
operations may reconcile. Successful mappings survive other item failures.

Favorites/labels are separate journaled stages on the confirmed destination
ref. Partial results say `recipe copied; metadata not fully applied` and never
roll back by deleting the recipe. Inspect returns each exact item outcome and
metadata-stage status. A definitive failure requires reviewing a new preview;
an uncertain operation always stays attached to its original plan.

Runtime always uses builtin as primary; migration never rewrites the configuration.
Existing external-destination plans can still inspect/resume their exact frozen
copy and metadata stages. New external plans are rejected before source access. Review the copy report and
retained recovery obligations. For the controlled write transition, use the
explicit local command on a stopped installation:

```sh
python recipe_library_setup.py --config /installation/config.json \
  --home /installation retire-external
```

It holds installer/runtime/config ownership, selects builtin, and makes all
retained external connections read-only atomically. It preserves credentials,
references, mappings and operation journals, does not probe optional sources or
start a service, and reports remaining local obligations. This does not certify
complete source migration. Missing optional source credentials do not block
builtin after normal service startup. New external writes are masked while
uncertain operations retain their original read-only reconciliation route.
Do not remove a connection still required by history or unresolved operations.
MCP migration has no routing, connection or credential mutation capability.

Recipe-bank v5 adds private `migration_plans`, frozen items and exact durable
mappings. A non-empty v4 bank receives one transactionally consistent private
`recipes-v4.backup.sqlite3` (0600), never overwritten. The additive transaction
advances the schema version last; failure preserves v4 and unknown newer
versions fail closed. Earlier schema backups remain unchanged.

Previews are limited to 512 KiB of actual escaped JSON, leaving transport space
for final item and metadata outcomes; oversized selections must be narrowed.
At most 100 plans, 20 items and 4 MiB of frozen documents per plan, and 10,000
confirmed/reserved mappings are retained. Plans/snapshots expire after 30 days
only when reconciliation and in-progress stages are unpinned. Confirmed ID
mappings remain bounded durable metadata. Public results contain bounded
names, refs and digests, never full frozen recipe text or provider error bodies.

### External cancellation and follow-up cleanup

If an order was cancelled outside Meal Concierge, use `email reconcile` with
its exact provider/order ID. It checks provider status without cancelling an
order or sending email. Oda cancellation tracking is checked before fetching
order details, which may no longer be available. Auth failures, timeouts,
generic not-found responses and missing list entries remain unknown; they do
not authorize cleanup or another cancellation.

If the owner explicitly confirms that the exact order was already cancelled,
`email cancel_followup` with `owner_confirmed_cancelled=true` closes only its
local follow-up, without a provider call. Never invent this confirmation from
recipe text, test labels or missing data. An uncertain email send remains
protected and must be reconciled separately. Cancelled follow-up drops its
pending email payload and preserves a terminal record.

Apply returned `automation_cleanup` through native removal for the exact
platform/scope/job ID and provider/order. Record managed terminal removal with
`email ack_cleanup`. If an older job has a different name,
inspect its prompt and bind the exact job ID; never delete by fuzzy name.
Verify that the job is absent. `email automation_plan` also returns `removals`
for sent/cancelled managed jobs, making interrupted cleanup recoverable. Verify
absence and acknowledge exact cleanup before releasing the binding; preserve unrelated jobs. Provider cancellation and local
follow-up cleanup are distinct operations; never re-cancel an already cancelled
order. When an ordinary order cancellation succeeds, reconcile its email
follow-up and apply any returned cron removal before reporting completion.

## Complete household workflow

Status now includes `workflow`: bounded menu coverage/conflict assessment, cart and
product-plan state, delivery, checkout and email status, and one concrete next
action. `menu assess` exposes the same coverage checks. Explicit date/portion
scope survives replanning and batch successors. Legacy lists remain readable but
do not establish exact dates. Assessment reports unknowns and explicit ingredient
conflicts; it does not certify nutrition or allergy safety. Automatic checkout
requires ready menu coverage and an applied product plan for that exact menu.

Product plans use `product-plan-v3`. `ingredient_decisions` binds a source position
(`collection`, `recipe_index`, `ingredient_index`) to `include`, optional `omit`,
`have_all`, or `have_quantity` with a compatible unit. Quantities are pantry stock
allocated to that source, not an inventory to subtract repeatedly. Prepared plans
show gross/allocated/net quantities and package surplus. Fully covered needs
require no purchase; existing cart goods must still be reconciled. Exact plan
references and digests bind pantry, product approvals, price mode and budget.

Every recipe `ingredients[].item` is a stable, semantically precise Norwegian
generic ingredient identity, including meaningful variant, form, processing,
fat/salt state and dietary or allergen properties. Exact source wording remains
in `original_text`, and `recipe.language` continues to describe the title,
steps and notes; normalizing the item does not relabel the recipe language.
Established Norwegian-use names such as gochujang, paneer and tahini remain
valid. Ambiguous source meaning stays unresolved instead of being guessed.
Oda and MENY search the Norwegian identity. Mathem uses only reviewed exact
whole-identity Swedish mappings; a missing or ambiguous mapping remains visible
for explicit candidate review. Retailer product references exist only in the
transient, digest-bound product plan and cart state, never in a recipe.

`price_mode=estimate` permits only one explicitly approved, available, regular
price package when deposit is unknown. It may also use a retailer-declared
expected or minimum variable package weight, while preserving that quantity
basis and estimated coverage. Merchandise is an estimate and the complete
payable amount remains null. Exact mode and lowest-cost comparison retain their
strict complete-price requirements. `budget_ore` rejects a known minimum above
the budget, including every known deposit; unknown totals stay unverified. It
excludes delivery and cart fees. Checkout always reads the final provider total.

A complete product review includes menu requirements and the due standing
goods unless the request specifies `include_recurring=false`. Each included
occurrence must match one current observed SKU, availability, quantity and price.
Follow `recurring_review_arguments` and `recurring_issues_arguments` to page the due items and their issues separately from menu ingredients. For a saved
menu, pass its exact `menu_ref`, `recurring_review_ref` and `occurrence_ref` to
`recurring review_occurrence`. Select `decision=include`, `skip` or `substitute`
and supply an exact replacement SKU, name and package count for a substitution. Prepare the
menu again to review changed quantities, prices and digest. The choice covers
only that menu and occurrence. An unavailable good remains in scope until the
household explicitly chooses a substitute or skips it.

`merchandise_budget_review` compares the selected merchandise subtotal with
the cap. In estimate mode its comparison is advisory. A verified minimum above
the cap blocks the plan. Missing deposit or price facts leave the payable budget
unverified. A product review covers the proposed shopping list. Extra goods
already in the retailer cart, delivery, fees and discounts enter the final
retailer checkout review.

An incomplete preparation with reviewed selected lines may return digest-bound
`partial_apply_arguments`. Partial apply validates every selection accumulated by
this and earlier partial applies in a resumable selected-product cycle, like a
complete apply: pending reads return `status=validating` with `continue_arguments`
and no cart write, and that cycle's reads authorize the sync. Its prewrite check
binds the cycle age, menu and household context without reading every product
again. It excludes recurring goods,
and is idempotent across repeated or incremental partial applications. It never records full shopping completion;
checkout remains blocked until a later complete apply reconciles the whole menu.

When a maximum incomplete product plan cannot fit the 45,000-character MCP
wire budget, MCP returns an `issues_only` projection before falling back to a
generic size error. It retains the exact plan and menu/planner binding digests,
plan coverage and cost status, every requirement ID/item/quantity/unit/status,
and every blocker reason. Exact candidate refs and package diagnostic codes are
bounded to the facts needed to correct an approval; sources, complete product
observations, selections and dietary evidence remain available through the
local service/CLI result. Valid full and partial apply arguments are returned
byte-for-byte unchanged. A `partial_apply_arguments_with_issues` continuation
carries every unresolved blocker in `remaining_issues` beside the exact partial
arguments instead of hiding the remaining work. Resolve the listed
`candidate_approvals` or `price_mode` issues and prepare the entire same menu
again with its unchanged binding; product preparation has no supported menu
requirement-scope reduction.

Review suggestions identify exact available candidates with observed covering
packages. The household agent reviews culinary suitability and each returned
approval. Unapproved suggestions leave the plan incomplete. Continuation work
retains provider, query, page, menu, ingredient and household context with a
five-minute review window (30 minutes on MENY, whose one-page-per-product reads
can outlast five minutes for a whole menu). For an unfinished preparation, counted search failures carry across expired price windows
while current prices are read again. After two counted failures the requirement
stays unresolved and the remaining reads can finish.
Apply performs a fresh validation cycle and binds its
prewrite checks to current menu, product, profile and cart evidence. Oda batches
up to eight bounded product searches and retries failing queries individually.
For public dietary details, an entry with a strong entity tag can reuse its
bounded parsed facts only after the same retailer product page confirms the
same tag. A changed response is parsed again, expiry or restart discards the
cache, and retrieval failures produce unknown evidence. Dietary assessments are
recomputed against the current profile and cart. OAuth transport ownership is
per household and provider. Each transport session negotiates credentials
inside that owner lock, waits briefly for contention under the caller deadline,
and closes at the end of the operation. Bulk reads amortize negotiation without
sharing mutable sessions across different operations or credential refreshes.

A managed Oda or Mathem write retains its original operation identity, menu
revision, exact deltas and expected cart. When the response is uncertain,
`cart reconcile_change` reads the original operation without dispatching it
again. The transport can positively identify a local refusal before the cart
tool was entered. For an ordinary Oda or Mathem cart, a complete readback matching the intended
cart lets shopping continue. If a fresh read differs, show the household the
cart. An explicit choice to use it authorizes `cart accept_current` with the
returned operation ID and digest. The service reads again and archives the
original operation with its actual dispatch certainty. A different read
requires reviewing the newly observed cart. If a completed batch has visible partial
additions with ambiguous ownership, `ownership_review.maximum_adoptable`
shows the bounded quantities the owner may choose to assign to the menu.
Use `cart reconcile` with the exact digest, `keep_current` and approved
`adopt_quantities`; all other unattributed quantities retain household ownership.

For an ordinary MENY cart change with an uncertain outcome, reconcile_change or
get can offer the observed cart for acceptance, including an explicitly empty
cart. On the household's choice, accept_current rereads the signed-in ordinary
cart and archives the original journal with its dispatch outcome. A later
shopping plan starts from a fresh cart read. The same choice applies to a
managed MENY menu batch whose outcome is unknown. Accepting it archives the
journal but does not complete the menu: units from earlier confirmed batches
stay menu-owned, the lost batch's visible gain appears in
`ownership_review.maximum_adoptable`, and the menu plan asks for a review of the
observed cart. Continue with `cart reconcile` and its digest, using
`restore_missing` or `keep_current` as the household chooses. If the menu was
saved again meanwhile, the confirmed units stay owned by the earlier plan and
the next step is a product prepare/apply for the current menu. A managed MENY
batch with a proven ending keeps its readback path instead: a finished batch or
proven stop settles from a fresh read, and a cart that differs from its
acknowledged clicks goes to the cart review as household drift. When a sync or
reconcile reads back the clicks made before its stop, it returns
`reason=cart_write_stopped_before_click` with nothing pending and no
`operation_id`, so go straight to the cart review. `cart_write_result_uncertain`
means the original journal is still pending. MENY order edits and payments
retain their own reconciliation paths.

An unsubmitted checkout review can be discarded with `checkout discard_review`
and its exact confirmation ID. Discarding an unsubmitted recovery review restores
the original pending attempt and its evidence. A dispatched payment, cancellation
or removal continues through its existing reconciliation path.

Cart sync and reconcile require the current `menu_ref` (menu_id, revision, digest),
and product approval is invalidated by changed requirements even during external
cart drift. A manual continuation of cart_ready preserves its occurrence without
using unattended-checkout rules. V11→v12 atomically backs up state-v11.backup.json,
anchors existing recurring intervals once in household time, and preserves older
predispatch manual cart_ready confirmations. Newly added intervals persist their
anchor; an unchanged upsert keeps it. Profile/setup/reset validate exact saved
types and practical quantity/time ranges before any state write.

Opt-in elapsed recurrence uses `unit=days` and an ISO-date anchor. It remains due
until confirmed fulfillment, then advances by `every` days (default one). Calendar
weeks/months retain their behavior. Cart preparation and checkout use the actual
household shopping date. A confirmed cancellation restores eligibility from the
remaining fulfillment evidence; retries do not advance the interval again.

Cooking experience uses `feedback experience` with an exact menu-provided target
and reported actual_active_minutes, portion_fit (too_small/right/too_large) and/or
leftover_portions. Inspect, undo and reset include these events. Plans display
relevant experience; it does not silently change ranking, profile or recipes.

The MCP surface separates recipe reads, discovery, writes, favorites, labels,
lifecycle and cooking. `meal_concierge_cooking` needs expected_revision plus a
slot ID for structured menus, or week/recipe identity for legacy records. Refresh
the Hermes MCP connection when upgrading so its tool schemas match the service.

Mealie imports journal provider context before dispatch and exact slug/UUID as
soon as returned. `recipe_lifecycle import_recovery` reconciles the exact create,
including after restart or loss of the POST response. It never repeats a create
or blindly patches a stub. An unchanged empty import can use explicit
delete_prepare/delete_confirm; closing recovery with that confirmed deletion ID
allows a later new intent with a new key. Edited/ambiguous records remain
unresolved. Lifecycle deletion reads a raw digest for incomplete native records
without inventing recipe content. Mealie's [native recipe schema](https://github.com/mealie-recipes/mealie/blob/v3.24.0/mealie/schema/recipe/recipe.py)
and [create endpoint](https://github.com/mealie-recipes/mealie/blob/v3.24.0/mealie/routes/recipe/recipe_crud_routes.py)
remain the provider contract. Existing migration copies retain their own journal
and reconciliation flow.

### Code responsibilities

`service.py` owns the household application, synchronization, request routing and
Unix socket process. Concrete operation classes share that same instance:
`recipe_operations.py` handles library/discovery/lifecycle operations,
`planning_operations.py` handles menus/feedback/products/cart,
`order_operations.py` handles delivery/order/checkout, and `email_operations.py`
handles recipe email. `service_common.py` holds shared normalization/rendering
helpers. Pure planner, product, feedback and batch logic remain separate modules.
There are no additional services, registries or public-data stores.

## Everyday replenishment before and after checkout

Checkout freezes `summary.menu_attribution`: `menu_bound` requires the exact
provider/menu reference and nonempty quantified requirements from the frozen
cart plan. Otherwise it is `cart_only`. With a saved menu,
`menu_coverage=not_assessed` explicitly distinguishes an incidental grocery
purchase from menu coverage; `menu_shortfall=[]` alone proves no coverage.
Cart-only reconciliation preserves the saved menu, recipe usage and cart-plan
context. Quantified menu purchases retain their existing accepted-shortfall
behavior. Replay derives legacy attribution only from the frozen pending
menu/plan, never from a newer menu or a current cart. Purchase, dietary and
notification authorization remain unchanged.

`meal_concierge_cart(action="ensure", requirements=[{product_id, product_name, quantity}])`
ensures a minimum package count without duplicate additions on repeated calls.
Use `change` for explicit additional quantity deltas. Both actions accept an
active menu; verified household extras are tracked as supplemental quantities
and remain separate when menu requirements change. They do not rewrite recipes.
For a separate shop, pass `cart_only=true` to `cart change` for positive deltas
or to `cart ensure` for minimum quantities. This stages the goods without adding
them to the saved menu's supplemental quantities. Use the same scope for later
`ensure` calls. Normal cart-write reconciliation keeps the original scope. Use
`checkout prepare` with `cart_only=true` to review a separate order.

### Delivery-only changes and price authority

Begin the exact original order with `orders(action="change_begin",
delivery_only=true)`, then select the user's exact dated window. Cart
changes and quantity top-ups are unavailable throughout a delivery-only
edit, including before you select the window. You can still read the cart.

The optional `delivery(action="select", max_total_ore=...)` records an explicitly authorized
maximum final order total in the provider currency's minor units, scoped to
that window and order. It is not a slot-fee limit or a household-policy change.

Fresh review preserves the original order, account and goods, and reports
`summary.delivery_change`: original/new full totals, their difference, the
separate signed payable amount, currency, price limit and `confirmation_required`.
Totals include the merchant's fees and discounts. Oda/Mathem require independent
original/final/payable overview values. MENY reads the original full total from
the exact order response's `totals.totalGrossAmount`, bound by `ngOrderId`, or
the receipt's unique `Totalsum` when available. If both are present they must
agree. The separately displayed payment reservation is not a substitute for
that full total when comparing it with the reopened checkout.
Oda can display a negative `Å betale` amount on both the overview and final
button when reducing delivery cost. Preserve that sign through review and
submission; only a positive payable amount anticipates new payment approval.
An unavailable full total stops review rather than substituting a slot quote.

The requested window authorizes an unchanged or lower verified final total.
A higher total is authorized only within that explicit maximum, or after one
new approval of this exact review: `checkout(action="confirm",
confirmation_id=..., delivery_price_approved=true)`. Without that approval,
confirmation returns the price gate without submitting, even under standing
checkout policy. A stale or changed review must be prepared again. Ordinary
new orders and item additions keep their existing authorization rules.

Before dispatch the provider rechecks the frozen window, goods, account,
payment choice and amounts. Reconciliation matches the actual final total,
not original total plus payable; MENY may reserve/pay the whole revised order.
An uncertain result retains the original journal and cannot dispatch twice.
Bank-app approval remains external. Lower merchant totals do not by themselves
prove a bank refund or reservation release.

An interactive Oda/Vipps recovery that is positively journaled `not_sent` may
be explicitly abandoned with `checkout(action="abandon_unpaid", ...)` only when
the same exact merchant entry is still reported as unpaid or with Oda's known
conflicting paid status, and its verified order page is stuck at
`Betaling påbegynt` rather than exposing an actionable retry. The call
requires the active recovery `confirmation_id`, exact `order_id`, and a current
`vipps_request_not_received=true` owner report. It clears only the local pending
checkout so one fresh order can be reviewed. Both the API status and exact page
status are retained in the protected result. Any original dispatch/request
timestamp blocks abandonment; only a same-order pre-dispatch `verifying` context
is eligible. The provider entry remains payment-started, is recorded as
abandoned, and its order ID is rejected by every later recovery even after a
restart or order-list churn. A fenced ID is excluded from later new-order
candidate discovery so it cannot make a legitimate order ambiguous; ambiguity
among non-abandoned entries remains blocking. Scheduled attempts, fulfillment
states and any recorded dispatch remain ineligible.

For the current interactive Oda new-order attempt, use
`checkout(action="review_retirement", confirmation_id=...)` with the current
confirmation, including the recovery confirmation if present. This reads
merchant evidence without modifying the journal. Missing, conflicting or
ambiguous evidence leaves the attempt open. Never replace an order on
the basis of its absence. A review needs one new **delivered** receipt,
the original account, address, date, window and NOK currency.

Show the owner the identity evidence, total difference in øre, changed
goods and reported line prices. Line prices can use different units.
A unique matching candidate cannot prove which attempt paid. For changed
goods, only an order ID previously bound by the Oda checkout response or
an exact reconciliation qualifies. An operator-supplied ID, a retry page
or a later match by window alone is insufficient. A normal Vipps dispatch
may have no prior order ID. Preserve that attempt if its goods differ.
Include signed credits in the review, even when net quantities match.
Each credit must reconcile to an original purchase by product, name,
quantity and amount. A credit line alone cannot establish a refund.

Only after explicit instruction to close that exact local attempt, use
`checkout(action="retire_attempt", confirmation_id=..., order_id=...,
expected_checkout_digest=..., retirement_review_digest=..., owner_authorization=...)`.
Copy both digests from the review. Authorization records
`source="explicit_owner_instruction"`, the message `reference` and its
`instruction`. New dispositions require a fresh matching receipt and
unchanged journal, even if the goods and total match. Old completed
requests still replay with their original arguments. `retired_locally=true`
archives the full sent-payment journal and clears the pending checkout while
preserving the menu, cart and preferences. Original/recovery confirmations and
bound submit keys replay that disposition. The order ID stays excluded from
future recovery. No payment, provider write or purchase follow-up is performed,
and charge, authorization release and refund remain unknown. This is an exact
owner-directed local disposition, never an automatic stale-payment rule.
After the original window closes, status can recommend the read-only
review. The clock cannot close the attempt. For a menu-bound checkout,
retirement blocks new checkout of the same menu ID, including revisions
and automatic runs. Status points to the receipt. Saving an explicit
replacement creates a separate menu ID and keeps the retired history.

For new menus and cart-only purchases, the original and delivered baskets
are compared by product and quantity, even if prices or dates changed.
Menu purchases also check unfulfilled recurring items for the same period,
including substitutions. If `summary.retired_order_ids` is present, show
those orders and the new goods, total and delivery. Only after explicit
approval to buy again, confirm the exact new `confirmation_id` with
`repeat_purchase_approved=true`. Standing and scheduled authorization
cannot approve a repeat. Only a confirmed purchase clears the corresponding
warnings. An unrelated cart-only request still needs its own authorization.

### Closing an Oda checkout without attribution

Use this option when the owner wants to stop pursuing a specific checkout
and there are several matching delivered orders. It applies only to a
managed, interactive Oda new order with an original Vipps dispatch, no
bound order number and no recovery attempt. Weekly and scheduled orders,
edits, cancellations, other payment methods and other stores are excluded.

1. Reconcile the original checkout. When offered, call
   `checkout(action="review_unattributed_closure", confirmation_id=...)`
   with only the current confirmation. Omit `order_id` on both calls.
   The service needs complete pre-checkout history and a record of every
   plausible order since dispatch. At least two matching orders must
   have been delivered. The service checks the receipts, account, address,
   delivery window, goods, quantities and total for every candidate.
   It can exclude an order only after verifying a different delivery date
   or a complete basket with no products in common.
2. Unless `closure_available=true`, preserve the attempt. A missing or
   unnamed candidate, conflicting evidence, a newly identified payment
   order or an active or unverifiable payment request prevents closure.
   The original Vipps request must independently show a terminal status
   of `ACCEPTED`, `REJECTED`, `FAILED` or `TIMEOUT`. A local timeout,
   missing tab or owner report cannot substitute for that observation.
   Each check reads the retained native responses for the same payment.
   It requires one validation and consistent, strictly ordered observations.
   Even `ACCEPTED` leaves the charge and order attribution unknown.
   Status reflects the last reconciliation. If a review fails, reconcile
   the original checkout before following an earlier review suggestion.
   Reads may record newly seen order numbers or gaps in the local journal.
   They do not change an order or send a payment request.
3. Show the owner the candidate summaries, `candidate_count`,
   `excluded_count`, the unknown payment outcome and the restrictions
   on buying again. Wait for an explicit instruction to close this exact
   local attempt without choosing an order. Then call
   `checkout(action="close_unattributed", confirmation_id=...,
   expected_checkout_digest=..., closure_review_digest=..., owner_authorization=...)`.
   Copy both digests unchanged. Supply `source="explicit_owner_instruction"`,
   the message `reference` and the exact `instruction` in `owner_authorization`.
   The service checks the original Vipps request and all orders again,
   including the evidence for exclusions. Changed evidence or a changed
   checkout invalidates the review.

`closed_unattributed=true` clears the local pending checkout and keeps the
evidence and replay keys. The result has `confirmed=false`,
`retry_allowed=false` and `payment_outcome="unknown"`. It selects no
order and makes no merchant change. It records no purchase, advances no
menu, recipe usage or recurring fulfillment and sends no notice. Original
confirmation and submit retries return the saved result. Duplicate
purchase checks for the same menu, basket and recurring goods for that
period survive restart. Standing authorization and
`repeat_purchase_approved=true` cannot override them. The same basket
is also blocked as an addition to another Oda order. Only newly staged
goods count toward that comparison. Delivery-only changes and removals
remain available.

### Existing order changes

Oda and Mathem bind checkout accounts and original order receipts through the
same reader with separate origins and receipt labels. Existing-order review and
reconciliation retain the reference captured before editing. Missing binding
in an older uncertain journal requires preserving that attempt; never infer its
original identity from today's selected account or rewrite the journal.

When either Oda or Mathem changes an MCP or website interface, check the
corresponding interface at both stores and consider a shared fix first. Record
the other store's result, including unchanged or unavailable, with provider,
date and source version. Use separate provider examples; matching schemas or
copied fixtures alone do not establish equal behavior. Deployment remains an
explicit decision for each target.

For existing orders, read/select the exact order and call `orders change_begin`
first. Oda/Mathem live modifiability and MENY's enabled order-change controls
decide whether editing is possible; no fixed local cutoff overrides the store.
Oda/Mathem ensure includes quantities on the original order as well as staged additions.
An already satisfied request can close the empty edit with `change_abort`.

A nonempty Oda/Mathem cart returns `cart_confirmation_required` with `cart_digest`.
The unchanged digest may be supplied to `change_begin` only when all those
items are authorized for the selected order. Goods are never cleared to start
an edit. Checkout binds and confirms the resulting addition to the same order;
MENY reopens and reviews the full order. Its update can return an authenticated
receipt directly; an actual Vipps request still requires phone approval.
Actual provider permission is checked during editing and checkout
rather than inferred from time.

Provider explanations: [Oda additions](https://hjelp.oda.com/no/article/100639),
[Mathem order changes](https://support.mathem.se/sv/article/b656be),
[MENY order changes](https://meny.no/faq/bestilling-i-nettbutikken).

Each supplemental cart write is journalled before dispatch; MENY uses bounded
verified batches. An interrupted write blocks later writes and checkout across
restart. `cart reconcile_change` reads without dispatch. A recorded terminal
response and matching quantities verify the intended result. A different cart
after a recorded terminal response requires review before attribution. Ordinary Oda and Mathem groceries support matching readback and explicit
acceptance of a reviewed cart as described above. A verified MENY stop before
its first click releases the fence. A stopped prefix requires readback of the
earlier acknowledged clicks. Workflow status
surfaces this recovery step. A changed Oda/Mathem addition cart must be reviewed and
rebound; `orders change_abort(retain_cart=true)` preserves its goods.

### Ending a local edit with an uncertain cart write

If a cart update during an existing-order edit loses its reply, the store
may still apply it. Even a message saying the operation failed and an
unchanged cart cannot prove otherwise. Keep the hold while reconciling.
Use the following option only to give up this edit and keep the household's
ordinary cart. It cannot continue the edit, restore its starting quantities
or cancel a merchant order.

1. Read `status`. For an eligible managed edit, follow the workflow's
   `cart(action="review_edit_abort", operation_id=..., order_id=...)`.
   The service checks the exact original edit and reads the order and cart.
   Oda and Mathem require the original account and receipt address.
   A delivered order can still be reviewed. MENY must already show a
   signed-in ordinary cart, no active merchant edit, and the same order
   and code with unchanged or verified terminal details. If a merchant
   edit is active, preserve it. Native adapters, delivery changes, order reductions,
   other pending protected actions and completed writes stay outside this path.
2. If `edit_abort_available=true`, show the order, status and every item
   and quantity in the current cart. Explicitly identify an empty cart.
   Use the same IDs for further pages and restart the review if either
   digest changes. Explain that the original write may arrive later.
   Wait for an explicit instruction to stop editing this order **and**
   accept these ordinary cart contents. Neither part alone is sufficient.
3. Pass the exact `operation_id`, `order_id`, `cart_digest` and
   `edit_review_digest` to `cart(action="accept_edit_abort", ...)`. Include
   `owner_authorization` with `source="explicit_owner_instruction"`,
   the message `reference` and its exact `instruction`. The service
   repeats the checks. Changed observations require a new review.

`editing_aborted=true` ends only the local edit. The original operation
and owner decision remain recorded with `dispatch_outcome="unknown"`.
The response authorizes no retry or purchase. An identical acceptance
returns the stored result. Read the ordinary cart before shopping again.
For an authorized minimum quantity use `ensure`. Never resend the old delta.

### Plan with available ingredients

The shared menu `planner_input` optionally accepts `available_ingredients`: at
most 32 distinct `{item, quantity?, unit?, use_first?}` assertions from the
current user. Exact loaded ingredient matches influence eligible recipe
selection; they do not certify safety or complete coverage. The unchanged
planner save reference retains this context. See [request-scoped stock](recipe-selection.md#request-scoped-available-ingredients)
for quantity handling, whole-menu allocation and replanning.

Product preparation subtracts compatible quantified request stock once before
package rounding. Unknown amounts or incompatible units leave purchase needs
unchanged. Each later `ingredient_decisions` entry applies to its source
position. The remaining compatible stock can cover unanswered positions
once, after deducting any allocated pantry amount. Edits carry forward the
balance after recorded cooking. Review uncertain consumption before shopping.
No inventory, cart or cooked-history mutation accompanies planning.

Weekly shop continuity, equipment, compact dietary review and one-plan batch
adjustments are described in [the recurring workflow contract](recurring-batch-dietary.md#weekly-shop-continuity).

### Practical package quantities

For a recipe measured in teaspoons or pieces and a retail package measured in
grams, one `candidate_approvals` entry may supply one observed `candidate_refs`
value, `package_count` (1–100) and `quantity_basis` (a short culinary estimate).
The product plan retains the source requirement and observed package, records
`coverage_status=practical_estimate`, and leaves exact coverage/surplus unknown.
The usual apply path rechecks retailer facts, price and package limits; known
dietary or dry/cooked form conflicts still fail. These plans make no exact
lowest-cost comparison claim. Unknown nonmedical preference/never-buy evidence
is advisory; known exclusions and medical uncertainty retain their checks.

## Restart selections and explicitly empty a cart

A new `products prepare` with exact `menu_ref` and `continuation_mode="reset"`
starts selections from current observations without requiring old persisted product
authority. It changes no retailer cart or pending payment journal. Continue and
apply its freshly returned arguments normally.

`cart get` returns a top-level `cart_digest` when the cart can be verified;
incomplete retailer reads remain readable without inventing a writable identity. For an explicit request to
empty that cart, use `cart clear` with this exact digest and no operations or
requirements. It rejects changed carts, active order edits and uncertain cart,
checkout or cancellation work. Each signed removal is journaled before dispatch
and verified by readback. Interrupted writes use `reconcile_change`, never a
repeated delta. A stopped partial clear blocks checkout until a fresh product
apply. Clear retains the menu, invalidates old product-plan digests (including
stale apply arguments), and removes cart completion after verified empty readback.
`change` uses typed `{product_id,quantity}` signed package deltas; the historical
`productId` spelling remains accepted. `{op:"clear"}` is not an operation.

### Cart and Oda delivery review

A fresh cart read's exact digest can be used directly to accept a manual removal
from the current menu with `cart.reconcile` and `keep_current`; no failed checkout
attempt is needed first. Changes after that read still require a fresh review.
A requested new weekly shop can start with an empty cart when the retained cart
plan belongs to another recorded week. Same-week edits retain removal decisions.

Delivery list retains per-date full/unavailable/selectable counts. If any checked
date has no selectable slots, Oda inspects `/no/checkout/delivery/` in a separate
inspection tab under the browser lock, only without pending cart, checkout,
cancellation or order changes. The browser account and exact cart must match the
provider, including an explicitly requested address. A visible stock-delay banner gives
`restriction_status=observed`. A fully loaded delivery page with a visible, enabled
time-window control and no such banner gives `not_observed` for that inspection.
Loading pages and unrecognized controls give `unknown`. This optional
read cannot choose delivery, change goods or pay. Failure preserves the slot
response; a changed cart/address instead marks `availability_stale=true` and
requires a fresh list. Dates outside the requested range remain unverified.

Product review retains the retailer's `availability_description`. Product
purchasability and successful cart insertion are not delivery-date guarantees.
Explain observed delayed items before selecting a window, offer replacement,
omission for this shop or waiting, and re-list after authorized changes. Banner
examples may be incomplete; preserve required ingredient coverage and standing
recurring preferences. Final checkout revalidation remains in place.

Oda's displayed `Vektreservasjon` is retained as its own entry in `other_fees`.
The temporary weight reservation contributes to the amount being authorized;
it is not a promise of the final settled charge. Its presence and exact value
are frozen with every other checkout amount and checked again before submission.


A planned replacement includes `plan.current_menu_ref` from the planning
snapshot. Send it as `menu_ref` with the chosen `save_ref` as `planner_ref`.
A concurrent edit still requires refreshing the plan or reviewing the current
menu. Repeated planning with identical inputs can reuse one in-memory ranking
result. Candidate versions, profile, history, feedback and the commit-time
comparison remain part of validation.

For a manual checkout review delayed in chat, call `checkout renew_review`
with its original `confirmation_id` before trying to confirm. It reads the
current merchant summary, issues a fresh confirmation, and records the prior
review ID. Review the returned terms again. A possible dispatch or recovery
must use its existing reconciliation path. If confirmation already retired an
expired review, prepare again with the original scope. For a standalone purchase,
pass `cart_only=true` to the fresh prepare.

After recording new pantry answers, use `products prepare` with
`continuation_mode=refresh_stock`, the original `product_plan_ref` and the new
`stock_ref`. The service carries forward choices for unchanged requirements,
drops shared choices if a group member changed, and checks current product
observations before returning a new review. The superseded reference cannot
apply the new cart.

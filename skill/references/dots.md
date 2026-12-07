# ChatGPT Dots foreground tools

Use the exact private household home and its installed `current` program path
from setup. Run the commands on the Dot’s cloud computer. If the household or
provider is ambiguous, find the intended binding before invoking a tool.

```sh
"$program/venv/bin/python" -I -B "$program/foreground.py" --home "$household" tools
"$program/venv/bin/python" -I -B "$program/foreground.py" --home "$household" call REQUEST_UUID < request.json
"$program/venv/bin/python" -I -B "$program/foreground.py" --home "$household" receipt REQUEST_UUID
```

Discover the household, build and installed skill with `tools`. Use the
operations it lists. The planning home supports menus, recipes, lists and recipe
delivery. Use the selected store’s own command for its cart, delivery and orders.
The planning runner has no managed email or recurring-grocery operation.
Read `guides.reference` and `guides.dots` from that
result for the installed request contracts. If an older build omits `guides`,
use its original retained checkout at the reported commit. For example,
`meal_concierge_status` becomes
`{"operation":"status"}`. Use `{"operation":"recipes","action":"import",…}`
for recipe import, `recipes.save` for a reviewed discovery, `menu.get` for the
saved menu, and `shopping_list.get` for its saved shopping list. Pass exact
references, operation-specific idempotency keys, and returned continuation
arguments as instructed by the shared skill. Generate a canonical UUID and
retain it before calling. A new UUID is for a new command, not for repeating
an uncertain one. Treat errors and incomplete receipts as recovery steps.

Show the saved menu and grouped shopping list inline. Use the saved servings,
amounts, source links and adaptation notes. A printable recipe collection can
use the existing PDF delivery flow. Store a verified planning backup privately
when scratch is temporary. Post a backup file only on an explicit request to
deliver it in chat. Report if a durable private destination is still needed.

For a weekly menu drawn from websites, start with each publisher's actual
recipe and follow [recipe discovery and adaptation](recipe-sources.md).
Never present your own rewritten recipe as a user-supplied transcript.
Preserve the original title and link. Record added sides, substitutions and
new quantities through adaptation. Check that the saved servings, cooking
steps, time estimates and measured shopping requirements describe the same
version. If a requested source is inaccessible, try a supported full-page read or
use another enabled source within the request. Explain any remaining gap before
offering to create a dish, and label agent-created recipes in the menu. Keep dry lentils distinct from cooked drained lentils when matching
packages.

At first setup present the store question and all four choices in the owner's
language. Reuse any explicit selection from installation. After a store-only
answer, present the next household question with the saved people, servings
and weekly schedule. Offer to keep or change these and other preferences.
If headcount changes, state the actual dinner servings and offer to adjust a
mismatch. Use the agreed serving count for the saved menu and list.
If they skip the store, finish this review and continue with menus and lists. A later
request to connect a store opens that store's own setup path.

For MENY, use `tools.native_meny` and follow the native MENY enrollment in
the installed guide. Save recipes and the menu for signed-in shopping in that
native household. For Mathem, use the official Mathem ChatGPT connection
at `https://www.mathem.se/mcp` and the signed-in Swedish cloud browser.
For a new connection use **Connect a store app in ChatGPT** in the installed
guide. Give the chosen retailer's name, description, server URL, OAuth,
private retailer sign-in, tool review, installation and enabling for this Dot.
Reuse a working entry. If its ID is hidden, ask once for the installed entry's
ChatGPT details link from the owner's usual window. Oda installation and
initial Mathem enrollment accept both the web and personal desktop details links.
If the store website shows a login challenge during setup or checkout, open a private
handoff for that exact tab. Give the name of the Dot's browser. Ask the owner
to sign in there, check that their delivery addresses page opens and choose
**Return control**. After the owner's confirmation, check who has control.
If the handoff is still open, ask only for **Return control**. Read the same
tab and compare its account with the attached app through the installed
flow before resuming the original step.
Local Chrome and the store app have separate sessions.
Follow **Connect Mathem** in the installed guide and use `tools.native_mathem`
for the selected account, delivery, cart and saved-card checkout in SEK.
Reuse the signed-in Mathem browser tab. Ask the owner for private sign-in
only when Mathem requires it. For first enrollment, open Mathem in a
cloud browser tab if one is needed.
Complete the household preferences before initial enrollment. Mathem copies
the planning bank, menu, list and preferences once. Continue in the seeded
Mathem household for later changes. Search its attached catalog and open the
selected recipe with `recipes.detail`. For `host_page_required`, follow
[publisher recipe recovery](recipe-sources.md#recover-a-publisher-recipe-for-a-menu)
with Mathem as publisher. For a quote on part of a saved menu, use
`shopping_list.get` followed by `shopping_list.quote` with the returned menu
and list references and the selected ingredient IDs. Show SEK package costs
and any unresolved rows. Mathem supports new saved-card checkout. Hand over a matching bank challenge
privately in the original tab. Tell the owner to select **Return control** and
send **Klar** or **Ferdig** (Done) only if the chat still shows **Waiting for
you**. On return, resume immediately. Use a fresh command UUID for
`checkout.reconcile` with the original `confirmation_id` and verify paid tracking
and the matching signed-in receipt. Reopening the old command UUID only shows
its historical result. If a lost submission returns `original_write_pending`,
resume the same reconciliation after `pending.expires_at`. Reconcile the original checkout before starting a Dot cancellation. If the
deadline is close and checkout is still unresolved, direct the owner to the
exact order in Mathem and reconcile checkout afterward. For a settled order use
`orders.cancel_prepare`, show the specific order and consequence, and obtain
confirmation before `orders.cancel_confirm`. After an interrupted cancellation,
check the original receipt and use `orders.cancel_reconcile` on the same
confirmation. If the order still appears active and the deadline is close,
direct the owner to Mathem for the exact order, then reconcile the same
confirmation. Report the observed merchant status and keep bank settlement separate.
On scratch, bind its
private Library file before the first native command following enrollment.

When the owner selects Oda, continue from the planning household. Explain
that this Dot shops through Oda’s official ChatGPT app. Reuse the connected
entry or follow **Connect a store app in ChatGPT** for Oda. Follow **Oda cart
reads** in the installed guide. Open the separate
hosted Oda home and complete its fresh cart read through the app. This read
and app catalog searches do not require a signed-in Oda browser. Before changing
the cart or checking out, verify that the signed-in browser and app agree on the
designated account and cart. Use the actual connected app's details link if its
ID is unavailable. Follow **Oda product and recipe
searches** in the installed guide to link the original homes. Offer to
include Oda recipes in the household's sources. Use the completed catalog
response with `recipes.oda_candidates` and read each chosen `recipes.detail`.
If the result is `host_page_required`, first open the exact Oda URL with the Dot's
permitted public page reader. Use the Dot's browser only if the reader is
unavailable or omits part of the recipe. Respect access denials. After a
complete read, repeat detail on the original reference with the attributed
page evidence and the assessed storage decision.
Use the returned reference for saving. If the publisher page cannot be read,
continue with another enabled source and tell the owner what was unavailable.
Save the measured menu and shopping list before shopping. On scratch, bind the saved
plan to the ordinary shopping register. Reuse the identified account, cart and
original journal. For known first use, create the private register and retain
its separate key in approved private storage as part of the shopping request.
After reinstalling, check the original shopping enrollment receipt, ownership
marker and approved backup. A cart-read receipt or a similar Library filename
cannot identify a shopping register. If the binding is unknown, ask about
other installations using this Oda cart, including Dots on another ChatGPT
account. Follow the installed guide to distinguish first enrollment, verified
retirement and recovery before requesting a key location.
Reuse the owner's existing designation of the cart for exclusive use. If
custody is unknown at first enrollment, ask once whether another shopper will
use it during this operation. Resolve any uncertainty about private storage. If the hosted directory is missing,
recover the original workspace or follow **Ordinary Oda shopping with a
private Library file**. Keep using an already open shopping journal for
eligible operations while the original planning pairing is checked. For
an interrupted first bind, check the original file revision and resume
its pending local registration if it still contains the seed. For a
confirmed published v2 journal with conflicting local records, reopen
that file in a clean hosted Oda home on the build that last enrolled or upgraded it. Keep the
registration key in private storage and read any original operation before
continuing. Use the installed shopping workflow for the ingredients the owner
requested. Keep tool routing and search batches internal. If an item
cannot be matched, identify the ingredient and the decision that resolves it.

For an Oda program update, check for pending shopping on its issuing build.
Follow **Updates and troubleshooting** in the target release's Dots guide to
update the original homes. Verify the connection with a fresh read through
the same Oda app. For a Library shopping register, retain its file and key,
verify the current checkpoint and reopen an earlier receipt if present. For
a register with no receipts, verify its enrollment. Keep this maintenance private. If a step was interrupted, resume the same preparation and file.

For a purchase, continue past the cart link to the installed native checkout
for the requested method. Use the required purchase review and approvals.
If the installed operation or its private journal is unavailable, explain
which receipt or private storage must be recovered. Reconcile any pending
cart or payment through its original operation. A cart link or a standalone
app action cannot settle that operation.
For Vipps, initiate the matching merchant and phone steps when permitted.
Name the precise action if private takeover is required, then read back the
same attempt and verify its order. Unattended ordering is a separate choice.

When continuing a previously saved menu in a later task, open the last confirmed
menu save and read receipts in the original home, then read the current menu
before making changes. If the home or receipts are missing, follow **Recover a
store-free planning household** in `guides.dots` or the verified checkout for
that household. Use the exact owner-confirmed archive and keep one planning copy
active. For connected stores, recover the original operation journal and binding.

When discovery lists the public MENY catalog, use `catalog.products` or
`catalog.recipes` with `provider:"meny"` and a search query. Use
`catalog.recipe_get` with the exact `recipe_id` from search. Present prices as
public catalog figures. Use a separately verified signed-in store connection
for stock, cart actions and checkout.

For a new MENY test, follow **Starting a new MENY test** in the installed
guide. Reuse the designated account's original binding and canonical registry
where they exist. Start with writes disabled and verify the setup receipt in
a later task. Check the ordinary cart and order history and arrange exclusive
cart use through cleanup. On a task change, compare the latest witnessed
store command and phase with the original program's receipt and guard. An
older copy can contain the correct setup. A separately authorized cart probe
requires a verified return to its original baseline. A new purchase after
a lost installation also requires the owner's direct wallet check, an ended
operator, new purchase terms and a durable current journal.

On a scratch-only computer, use **Private Library journal for a MENY test**
in the installed guide. Enroll the verified original idle native root once
with `native-meny library-bind`. Use its `library-call` for shopping, including
after task switches. Keep the original private file and registration. On a
lost reply, inspect the journal and original receipt before any new action.
For an update before shopping starts, use the installed guide's
`native-meny library-use-current` procedure on the same registration.
For a timed-out one-package add, keep the original guard and receipt.
Use the guide's restricted recovery only after the owner accepts closing
that operation and the original executor has stopped. Verify the fresh
empty cart and the saved historical outcome before any new shopping.
A successful `checkout_not_submitted` receipt with a timely merchant
stop before the first click can support one more attempt at the same
purchase. Follow **Continue after a verified merchant stop before the
first click** in the installed guide. Keep the original private file,
spent permit and receipt through the fresh checkout review. Inspect and
reconcile an uncertain merchant or phone action on its original tab.
A fresh store-free installation can read the exact historical command with
`meny-library-receipt`. Keep all account and payment evidence private.

Use native MENY `orders.get` with the exact order number for a current or
archived receipt. For a current receipt, use the signed-in canonical path and
the displayed `Ordrenummer`. Read the dedicated status and the expanded
goods. An affirmative cancellation can verify the displayed status. An absent
marker leaves it unknown. A fresh observation uses a new command UUID.
If the bound tab is unavailable and the household is idle, pass a separate
ordinary MENY tab's `observation_tab_id` to `orders.list` or `orders.get`.
Use the same cloud browser and verify the original account and cart
context. Keep the original command UUID and input to recover the receipt.

When the pinned MENY discovery lists `order_cancellation_actions`, follow its
installed guide for `orders.cancel_prepare`, `orders.cancel_confirm` and
`orders.cancel_reconcile`. Confirm only the approved exact order within the
original final-click frame. Read the merchant's exact cancellation status
before leaving that tab. Use read-only reconciliation for a lost reply.

For current MENY cart or order reads while an original write is pending, use
the installed `native-meny observe` with the same planning `--home`. Read the
guide returned in `native_meny.guide` for the issuing release. Standalone
legacy roots use their original `clients/dots_session.py observe` command.
Work in a
separate tab on the same verified cloud browser and account. Follow the emitted
read frames and read the first displayed receipt only if requested. Present
the results as current rendered observations. Preserve the original pending
operation and its disabled write policy.

If a native MENY checkout, edit or cancellation reply is lost, use the discovered
`native-meny receipt` action with `{"request_id":"the original command UUID"}`
on stdin. Use that household's original `--home` and any discovered `--root`.
The lookup reads local files without opening a browser.
Use the UUID of the actual submission or cancellation command. A checkout ID
from preparation points to the preparation receipt. `completed` and `failed`
report the saved command ending. `checkout_pending` is historical, and omitted
click or Vipps fields provide no evidence about those actions. `incomplete`,
`not_found` and `unavailable` leave the merchant effect unresolved. A receipt
grants no new submit or reset authority. If the effect may be uncertain, follow
read-only reconciliation of the original attempt with its exact identity.
For cancellation, report a verified outcome only with `cancelled:true` or
`recorded_status` of `delivered` or `not_dispatched`. All other endings,
including a merchant message by itself, leave the cancellation unresolved.

An ordinary native MENY `ensure` or `clear` frame can advertise a pre-click
stop result. Return it only for the original live frame when no click has
been issued and none remains queued or in flight. Send it before expiry.
Keep the original journal when a click might have happened or the reply is lost.

For a native MENY delivery reservation, match the full live accessible names
of the slot and its confirmation button, including any date and time suffix.
Follow the installed Dots guide for the single frame covering both clicks.

Use `reset-legacy-cart` only after the household owner explicitly approves
archiving that exact eligible MENY attempt with its historical outcome unknown.
Verify that the earlier reply window expired, the executor stopped and its old
tab was retired. The reset flags record your attestation of those checks and
the owner's approval. Follow the fresh same-account empty-cart checks in
the original MENY guide, retain the original receipts, and leave writes disabled.

When the owner approves archiving an exact failed removal after a separately
restored single-unit MENY test cart, follow `cart.accept_current` in the Dots
guide. Verify the retired frame and fresh empty cart in the active bound tab.
Record the historical outcome as unknown and keep the original records.

When discovery returns `provider:"oda"` and `transport:"hosted_mcp"`, bind
this installation to its reported official Oda plugin. Use the discovered
cart, catalog, delivery and order read actions in `guides.dots`. Start with
`call` and the exact read request.
Invoke only the emitted tool in the attached plugin. Run `complete-hosted
REQUEST_UUID` with the structured reply on stdin. Use `reply_result_field`
when present for the main result. For `get_delivery_slots`, put the complete
response in `delivery` and echo the requested `arguments`. An incorrectly
wrapped response can be corrected with the same UUID and original observation
time before expiry. For a `cart.get` read in
`awaiting_hosted_read`, copy only the fields listed in `reply_projection.cart`
into `cart`. For older frames, use the five fields from the installed guide.
Complete the read on the build that issued it. The response and observation time
are host-reported. The runtime checks the plugin entry and request binding. The
owner confirms the Oda account when authorizing it. Backend freshness remains
unverified. A receipt is historical. Use a new ID for a fresh read after expiry.
If the plugin is unavailable, use the private
ChatGPT authorization for that original entry. Checkout uses the Dot's
signed-in Oda cloud browser.

If discovery returns `cart_write_unavailable`, use the listed Oda reads.
For a reversible one-package test, `library_cart_setup` or `library_cart_command`
opens the installed guide's **One-product cart in ChatGPT Library**. Confirm
the exclusive ordinary Oda cart, the selected-address match, and one private
stable file. Keep the original registration and operation UUID. Service each
read and conditional finalization in the same running foreground process.
Download the current version independently before and after replacement.
Execute the attached Oda tool only on the resulting fresh `dispatch:true`.
Preserve both original mutation responses and verify the empty unreserved
cart after removal. If scratch disappears, reopen the original registration
on the same clean program build and inspect the original operation.
For ordinary shopping, use the canonical `/workspace/shared` setup or the
guide's **Ordinary Oda shopping with a private Library file**. When
`library_shopping_setup` is offered, follow its first-enrollment guidance
for the verified cart and private file. Bind the original store-free planning home for menu
shopping. Protect the private recovery-key file separately. Use
`library-shopping` with the usual shopping actions and preserve their
original UUIDs. Check every live permit or private handoff after the
conditional write and independent read of the winning version.

For flexible dates in hosted Oda, use `delivery.options` with `response_view:"agent"`
and no date arguments. For a specific day, `delivery.list` accepts one ISO `date`.
Use the separate list calls for any additional dates.
Give the current cart reservation, earliest observed option and tomorrow's
first option when available. Carry an already chosen window into the review.
For delivery selection, follow the Oda reservation workflow in the installed
guide. Review one exact date, window and listed fee. Wait
for the owner’s explicit reservation approval before `approve_delivery`.
Only a fresh one-shot `dispatch: true` grants the actual reservation. Finish
the independent readback in the original account. A historical or uncertain
receipt grants no new store action.

Use `begin_saved_card_checkout` when the owner wants the Dot to submit a new
Oda saved-card order. Follow the guide's exact payable review, owner approval,
fresh checks and one-time dispatch. Hand off bank approval privately. Use
`card_last4` when the owner specifies a card. If the requested method is not
immediately visible, expand and inspect all methods in the same checkout
before reporting availability. Use
`begin_checkout` with `owner_handoff: true` when the owner will complete a
purchase in the signed-in shop. Use the discovered `checkout_vipps_start` or
`order_vipps_addition_start` and the guide's Dot-initiated Vipps procedure when
the owner asks you to press the approved merchant button. Check each fresh
one-time permit immediately before clicking. If the gateway needs its own
phone request, verify the owner-bound recipient privately and use its separate
permit. An addition requires the exact incremental Vipps amount. The owner
confirms payment on their phone. For a private browser handoff, ask the owner
to select **Return control** and send **Ferdig** (Done) in chat if the Dot still
shows **Waiting for you**. Resume immediately when control returns. For a new
Vipps order, call `recheck_checkout` on the original operation, supplying the
original Oda confirmation if the order is still unlinked. Save the merchant
readback with `observe_checkout_order`
before a planned cancellation. Use the signed-in receipt and fresh app reads as
evidence. Follow **Dot-initiated Vipps** for a cancellation already performed
and for recording the verified cancellation. Resolve the original attempt before another
checkout. A historical receipt grants no action.

Before staging approved packages, verify eligibility for the exact order.
In the canonical workspace, require a fresh `orders.change_handoff` with
`handoff_ready: true` and `items` in `available_changes`. With a private
Library register, use `begin_order_eligibility` and `observe_order_eligibility`
and require `items` in the fresh `eligible_changes`. Choose that order at delivery, verify the payable review,
and use the approved browser flow. Check a fresh merchant receipt for the same
order and current tracking before reporting an update.

Use the discovered `order_reduction_start` or `order_delivery_move_start` for
one eligible existing-order change. Follow the installed Oda guide for the
exact original order, price adjustment, owner approvals and one-time frames.
Prepare the receipt and form navigation before starting a reduction.
Allow time for Library to publish the frame and read the reply. For an expired
initial read, dismiss any unsubmitted preview and use `retry_read` on the same
UUID with fresh address, receipt and form observations. Honor the expiry
printed on each frame. An approved reduction requires a fresh preflight.
Read the exact changed order independently. An unresolved read stays pending.

## Hosted Oda saved-menu shopping

For saved-menu Oda shopping, use the discovered `menu_shopping_command`
and the saved-menu workflow in the installed guide.
Use `begin_menu` with `mode:"compare"` to show the measured shortfall and
extra cart items even when the current basket already has a delivery slot.
The comparison ends after choosing exact product matches. Share its itemized
result, stock uncertainties and any excluded fees. If the owner then requests
additions, start a new `begin_menu` operation with `mode:"keep"` and review
its exact additions before applying them.
Use `shopping_list.get` in the original planning home. For named ingredients,
follow its pages and pass exactly their measured `kind:"ingredient"` row IDs
in `begin_menu.selected_requirement_ids`. Keep the original menu, list and stock
references, and use the same selection for comparison and the authorized cart
operation. Identify an ambiguous or unmeasured request before proceeding.
Omitting the selection requests the complete saved list. In a selected review
use the quote's exclusion counts and flag any unmeasured amount that could be
part of a requested ingredient. Resolve or review
its stock rows, select exact Oda matches for measured requirements, and
show the packages already in the cart, the proposed additions, merchandise
prices and named unanswered stock rows inline in chat. Match the food itself:
for grated fresh ginger, select ginger root and retain grating as preparation.
If the observed candidates are a different food, leave the row unresolved.
Choose the observed SKU for each requirement, including separate rows for
the same food. When the quote reports `shared_requirements`, show the combined
quantity and count the shared packages once. Compare all requested rows for
that food together so the same pack is credited once across their combined need.
Keep each recipe’s amount intact. For a fixed pack with uncertain yield
(such as drained beans), give the proposed whole-pack count, its basis and
the remaining uncertainty in this same review. Check the owner's limits,
including delivery and fees at checkout. Use only the owner's explicit reply to
that quote to approve a cart write. Continue in the separate Oda home with
`preserve_existing:true` on the same authorized unreserved cart. Revalidate
the baseline and prices with the emitted reads before applying the shortfall.
After an acknowledged addition, itemized discounts may already reconcile the
receipt. If the journal leaves an otherwise matching keep plan in `added`
because prices changed, use `menu_shopping_price_review` on the same operation.
Show the fresh itemized changes, discounts, fees and exact cart payable inline.
Use its digest and exact amount only after acceptance within the owner's limit.
Complete its independent verification before continuing to delivery or checkout.
Keep the existing goods in place and operate through the journal.
Use `menu_shopping_restore` only at the owner's request, with the exact latest
verified application and a fresh matching cart. After `verify_remove`, complete
the independent cart read before checking the final restoration flags. Keep
writes out of scheduled planning.

When the owner explicitly designates the connected active cart for one
reversible product test and discovery shows `cart_write_command`, use the
same UUID and the one-item test workflow in the installed guide.
Use the original attached mutation response and independent cart reads
before each next stage. Stop on an unknown ending. Keep test writes out of
scheduled planning.

## Recipe delivery and scheduled planning

For a saved-menu delivery, prepare the actual job and export its exact frozen part
to a new file in a private directory. Pass the
`recipe_delivery.read` `job_id` and `part_id` using `call REQUEST_UUID
--delivery-output ABSOLUTE_NEW_FILE`. Match the job, part, digest and requested
conversation. Start the original part with `recipe_delivery.begin` immediately
before one attachment or owner-only private file link, with a fresh
`dispatch:true`. Inspect the actual file card or link and download the delivered
file separately. Use `--received-delivery-file` with the original export
request ID, exact destination and host receipt to acknowledge an accepted PDF.
The receipt relies on the host's observation of the posted card or link, the
recipient's access and the actual download. The runner compares the supplied
download's byte count and SHA-256 with the frozen export. A matching local
copy passes this byte check, so verify the download came from the posted item
before acknowledging delivery.
If staging reveals a byte rewrite, use a verified private link if available.
If a rewritten card already posted, report what opened and acknowledge
`unknown` for the original token. Reconcile that attempt before retrying. See the
[native delivery contract](recipe-delivery.md#native-chat-or-an-unmanaged-supported-sender).

For a standalone recipe image, use
`recipes.cover_get` with its exact `recipe_ref` or `discovery_ref` and
`--image-output ABSOLUTE_NEW_FILE`, attach it to the requested conversation,
and verify the card with its attribution. Use the existing PDF/photo input workflow to
read supplied attachments on the cloud computer before passing a transcript.

For a plan-only native schedule, name the planning household, task and chat in
the schedule. Reuse the same installed paths on its later turn. Check the
destination for the actual result.

## Native MENY checkout and order changes

For the separate native MENY interface, follow account binding and receipt recovery in `native_meny.guide`. Review an
exact calendar window and obtain reservation approval before
`delivery.select`. For an expired hold whose window still shows as selected,
follow **Renew a selected MENY delivery window** in the installed guide.
Read back the new hold before checkout. Use the verified MENY tab for `checkout.prepare_native`,
`submit_native`, `request_vipps` and `reconcile_native` as described in the
installed MENY Vipps protocol. When Dots requires owner takeover, use the
private handoff for the same verified checkout. Check the fresh exact merchant
receipt after control returns and reconcile the original native attempt.
Use `merchant_dispatch` and `vipps_dispatch` to report the Dot's recorded
clicks. Attribute a click to the owner only when the owner or the handoff
record explicitly confirms that click. Treat missing
dispatch fields in older receipts as unreported. Keep an uncertain actor
unknown even when MENY confirms the order. Verify an observed Vipps request
separately.
For one eligible order edit, use `orders.change_begin`, `change_review`,
`change_submit` and `change_reconcile`. Bind the original product before a
reduction and obtain approval for the exact slot before moving delivery. Use
`orders.change_handoff` for eligibility and `change_approve` for the private
owner handoff when the native submit path is unavailable. When the runner
records a merchant stop before the first click, use the same draft and review
for takeover after the submit permit ends and while the original approval is
current. Reconcile any uncertain submit or payment before another attempt.
The owner approves the exact Vipps amount on their phone.

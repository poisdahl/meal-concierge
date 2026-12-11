# Meal Concierge in Claude Duet

Run the checked-out `duet.py` with the original private `--project`, this
task's local `--scratch`, and the last confirmed `--expect` checkpoint when
available. Use the exact commit in project history. Follow the installation,
restore and update commands in [the Duet guide](../../docs/duet.md).

Use `tools`, `call UUID` and `receipt UUID` for the installed planning tools.
Keep the original UUID and show the checkpoint when you save a menu, make a
preference change or record a shopping list. If a call was interrupted, check
the receipt from the original checkpoint after recovery. Preserve competing
checkpoints so the owner can recover both. Keep one writing task per project.

## First use and retailer setup

Start with `setup show`. Reuse the saved store choice. If it is unset during
first-time setup, offer Oda, Mathem, MENY or planning without a store. Save an
explicit choice with `setup apply` and `changes.store_choice`. Review other
household preferences separately. Reviewing or keeping preferences leaves an
unanswered store choice open. Show only the relevant part of
`store_readiness.owner_steps` in the user's language, keeping its exact URL
and button labels. `store_readiness.next` describes when to use each step.
With a skipped or unavailable store connection, continue planning in the
same household.

For Oda or Mathem, reuse a callable official connector in this Duet task.
If it needs connection, present `owner_steps.connect_mcp` with the official
Claude Connectors link, the **Plugins → Connectors → Search** or **Discover**
route, **Connect**, and the private OAuth step. If the current task lacks the connected
tools, reopen the saved checkpoint in the same private project in a fresh
task. Use a read-only catalog frame for the first check.
[Connect Oda or Mathem](../../docs/duet.md#connect-oda-or-mathem-in-claude)

Use MENY's public catalog for browsing. For a requested account step, reuse
the original signed-in shop in Duet's cloud browser. If sign-in is needed,
present `owner_steps.browser_sign_in`, including Duet's secure form or
**Take control** of that exact tab and **Return control** after signing in.
Check the same tab before continuing.
Keep credentials and codes in the private sign-in surface.
[Sign in to the retailer in Duet](../../docs/duet.md#sign-in-to-the-retailer-in-duets-cloud-browser)

## Retailer reads and checkout

Use `store UUID` and `store-result UUID` for read-only frames. For Oda or
Mathem, verify an actual catalog call in the current Duet task. For a private
read, keep the original connection and selected address for the whole read.
Project sensitive results before passing them to the runner. Submit the
structured tool result, or record unavailable. For public product rows,
use Duet's own cloud browser and the observed original product page.
Keep the scope, timestamp and evidence shown by the runner. Historical
observations do not establish the current cart, order or delivery selection.
[Read a store](../../docs/duet.md#read-a-store-and-prepare-a-handoff)

Use a saved merchant handoff for the exact shopping list, date, payment scope
or order the user named. For approved Vipps checkout, verify the original
account, cart, address, dated window, Vipps method and all-in total in the
signed-in merchant review. The agent presses the matching payment button once
where the host and merchant allow it. Check whether that attempt needs a
separate Vipps form submission and whether the phone request was sent. The
owner approves in the Vipps app. Check the original merchant order and
payment status before any retry or change of task, request ID or executor.
Use connector observations within their read scope. Use the existing managed
installation if checkout cannot start in Duet.
[Sign in to the retailer in Duet](../../docs/duet.md#sign-in-to-the-retailer-in-duets-cloud-browser)
[Start Vipps and verify checkout](../../docs/duet.md#start-vipps-and-verify-checkout)

Export the exact menu revision as a task PDF through
`recipe_delivery export_pdf`. Verify the actual artifact before providing a
file link. Use `copy_pdf` with the original export ID after reopening.
For email, payments and order changes use the supported original managed
workflow or owner handoff. A routine can remind the owner to review the menu
after checking it has the right private project context.

# Claude Duet

Run Meal Concierge inside a private Duet cloud task. Use the same private
project folder from each task. Meal Concierge stores your recipe bank,
preferences, menus, shopping lists and operation receipts in verified
checkpoints. Your program installation lives on the task's local disk.

## Set up with Claude Duet

Open the [Duet app](https://claude.ai/duet) and start a task in the private
context you will use for your household. The task needs Bash, Python 3.11 or
later, uv, a writable private project folder and access to the pinned program
dependencies. The installer provisions its pinned Python 3.12 runtime itself.
Duet access depends on your Claude account, region and organization.
[Claude Duet setup](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet)

> Set up Meal Concierge in this private Duet task using docs/duet.md in the
> verified Meal Concierge checkout. Reopen my original project if it exists.
> Ask about my store choice and household preferences, then show a saved menu
> and shopping list. Report the running commit and checkpoint. Use only the
> cloud task and the named private project folder.

Use an exact stable program commit with both `duet.py` and `docs/duet.md`.
For a development build, use the full reviewed commit supplied by the owner.
If the latest stable tag predates this integration, use a supplied reviewed
commit that includes it. Record the actual commit in the setup receipt.
[Program releases](runtime.md#choose-a-program-release)

In the verified, clean Git checkout on task-local disk, pick a new directory
under the project's file mount. Keep this path private and reuse it exactly.
The following examples use the Duet mount observed at `/mnt/project-files`.

For a new checkout, clone `https://github.com/poisdahl/meal-concierge.git`
onto task-local storage and run `git checkout --detach "$verified_commit"`.
Read the guide from that checkout.

```bash
project=/mnt/project-files/meal-concierge
scratch=$(mktemp -d /tmp/meal-duet.XXXXXXXX)
duet() { python3 -I -B ./duet.py --project "$project" --scratch "$scratch" "$@"; }
duet init --household "My household"
duet tools
```

For an existing store-free installation, use the owner's exact offline
installer backup in place of `--household`.
`duet init --backup /private/path/to/installer-backup` copies the backed-up
state and adopts the built-in recipe bank. Leave the original backup in its
private location. A connected runtime stays with its original store, account,
credentials, order history, and recovery tools.
[Complete private backup](runtime.md#complete-private-data-backup-and-relocated-restore)

The installed skill and `duet tools` describe the available operations.
On first use, call `setup show` and ask which preferences to keep or change.
Use a UUID for each new call. For example:

```bash
request=$(python3 -c 'import uuid; print(uuid.uuid4())')
printf '%s\n' '{"operation":"setup","action":"show"}' | duet call "$request"
duet receipt "$request"
```

Then use `setup apply`, the ordinary recipe and menu tools, and
`shopping_list get`. Save the returned checkpoint and the UUID of any result
you want to reopen. Follow `next_offset` through all shopping-list pages.
[Using Meal Concierge](usage.md) · [Operation reference](reference.md)

## Reopen, update, and recover

Use `duet history` to discover the visible lineage and exact build commit.
In a genuinely new task, make new task-local scratch and check out the commit
in that revision. Reuse the last confirmed checkpoint SHA-256 when available.
It can be an ancestor of the current revision.

```bash
duet --expect "$last_checkpoint" resume
duet receipt "$original_request_uuid"
```

Keep one writing task per project. A successful command returns only after
reading back the published archive and manifest. Incomplete staging files are
kept outside the lineage. The platform's file mount can still lose or delay
visibility of files. A task that sees a missing ancestor, a damaged current
archive, or competing successors stops. An earlier checksum is a freshness
witness for the files the original task confirmed.

- If a call was interrupted and its original scratch still exists, use
  `duet recover` there. Inspect `duet receipt UUID` afterward. A recovered
  checkpoint alone does not establish that the original operation completed.
- If installation stopped before creating the scratch session, preserve that
  scratch and inspect project history. Resume an existing checkpoint or repeat
  the original setup in fresh scratch if the project has no published state.
- If scratch is gone, resume the latest verified project checkpoint and
  inspect the original UUID. A missing receipt gives no evidence of an
  external action. For an owner-operated merchant step, check the merchant
  first. A store read can be repeated as a fresh read with a new UUID.
- For competing revisions, preserve the original project. Run `duet history`
  and `duet extract CHECKPOINT /private/new-backup-directory` for each branch.
  Compare the preserved households and choose which data to carry forward
  before initializing a new private project from that installer backup.
  Keep both original branches and reconcile any merchant outcomes separately.
- To update, inspect the exact current checkpoint, stop other writing tasks and
  check out a verified newer descendant commit. Use fresh scratch and
  `duet --expect "$current_checkpoint" update`. The update writes a successor
  only after restoring, installing and checking the candidate build. The
  original checkpoint remains available for inspection.

In Duet cloud tests, the task could write, read and rename files on its project
mount. Directory fsync and hard links returned `Errno 95`. A local advisory
lock only coordinates processes on that task's computer. Keep a separate
private copy of important checkpoint files. Treat cross-task reopening as
the durability check for an important save.

In a separate Duet task, a fresh installation reopened the original synthetic
menu receipt and reproduced the shopping-list and PDF checksums.

## Retailers

Duet's cloud browser loaded public product pages for all three retailers in
the pilot, and Meal Concierge accepted one public observation per store.
After the owner connected Oda in Claude, a fresh Duet task successfully
called the official Oda `product_search` tool. Mathem's directory connector
and endpoint were verified. Its authenticated Duet calls are unverified.
A direct Oda request from the Python task received a proxy 403, and the
cloud browser could not reach the task's local OAuth callback. Use the
Claude-hosted connector for MCP and the cloud browser for retailer pages.

| Store | Search and read | Cart, delivery, checkout and changes |
|---|---|---|
| Oda (NOK) | `store` supports public browser products. With the official connector available in the task, request products, recipes, cart, delivery slots and order reads. | `handoff` gives the exact merchant link. Use the signed-in shop for Oda's saved card or Vipps checkout. For assisted store writes and recovery, continue in the original [managed Oda household](runtime.md#2-connect-the-store-optional). |
| Mathem (SEK) | Same read types through the official Mathem connection when available, or public products in the cloud browser. | Continue in the signed-in Mathem shop for delivery, card checkout, bank challenge and order changes. For assisted store actions use the original [managed Mathem household](runtime.md#2-connect-the-store-optional). |
| MENY (NOK) | `store` supports observed public browser products. `call` also accepts the ordinary public MENY `catalog` reads if direct public HTTPS is reachable. | Use the original signed-in cart, checkout or order page. Use MENY's payment method and approve Vipps on your phone when selected. For assisted store actions use the original [managed MENY household](runtime.md#2-connect-the-store-optional). |

### Connect Oda or Mathem in Claude

1. In the Claude account you use for Duet, open **Customize → Connectors** and
   search for **Oda** or **Mathem**. Open the retailer's official entry and
   choose **Connect**. Check the endpoint against the retailer's guide before
   approving access. [Claude connector directory](https://support.claude.com/en/articles/14328846-browse-skills-connectors-and-plugins-in-one-directory)
2. Sign in and review access on the retailer's private OAuth page. Back in
   Claude, check that the entry shows **Connected**. The official URLs are
   `https://oda.com/mcp` for Oda and `https://www.mathem.se/mcp` for Mathem.
   If you need to add the URL manually and your account allows custom web
   connectors, use **Add** in **Connectors**, choose a custom web connector,
   and enter the corresponding URL with OAuth.
   [Oda setup](https://oda.com/mcp) · [Mathem setup](https://www.mathem.se/mcp) · [Custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
3. Start a fresh Duet task under that same Claude account. Ask it to call the
   official retailer's `product_search` for “havregryn” and report the
   actual tool result. A **Connected** entry confirms the account setup.
   A returned tool result confirms the task can use it. If the tool is absent
   or unavailable, use the public product pages in Duet's cloud browser.

### Sign in to the retailer in Duet's cloud browser

The MCP authorization and retailer website sign-in are separate. In a private
Duet task ask to open the store in **Duet's cloud browser**. Open the
[Oda shop](https://oda.com/no/) for Oda checkout, or the
[MENY shop](https://meny.no/) for MENY. For Mathem use the
[Mathem shop](https://www.mathem.se/se/).

If the store shows its sign-in screen, complete Duet's secure sign-in form or
take control of the cloud browser and sign in directly. Return control to the
same Duet task after sign-in. Verify the signed-in shop and saved delivery
address there before using the cart or picking a window. Keep passwords,
one-time codes and payment details on the retailer's private surface.
[Duet authentication and browser control](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet)

The managed MENY integration combines public catalog reads with a signed-in
browser for account reads and ordinary storefront actions. Use that
installation for assisted MENY cart changes, delivery and checkout, or use
the merchant handoff on Duet. [Managed store setup](runtime.md#2-connect-the-store-optional)

### Switch the retailer for a new shop

Keep using the same Duet planning project and shopping list. Record the new
store choice with `setup apply`. To switch to MENY, send this setup request.

```bash
request=$(python3 -c 'import uuid; print(uuid.uuid4())')
printf '%s\n' '{"operation":"setup","action":"apply","keep_current":false,"changes":{"store_choice":"meny"}}' | duet call "$request"
```

Use that provider in the next `store` request. Each store uses its own
signed-in account, cart, saved address and delivery windows. Resolve
unfinished checkout or order changes in the store where they started.

### Read a store and prepare a handoff

A product search or cart read starts with a new request ID and `duet store`.
For the Oda connector, run the indicated tool in Duet.

```bash
request=$(python3 -c 'import uuid; print(uuid.uuid4())')
printf '%s\n' '{"provider":"oda","operation":"catalog","action":"products","transport":"connector","query":"havregryn","limit":3}' | duet store "$request"
```

For a MENY browser read, use the following request body.

```json
{"provider":"meny","operation":"catalog","action":"products","transport":"browser","query":"havregryn","limit":5}
```

Use the precise frame returned by the program. For a browser read, inspect
the product details in Duet's cloud browser. Submit one JSON object to
`duet store-result "$request"` using the same request ID that opened the read
frame. Include its `read_id`, `provider`, `transport`, `origin`, `tool`,
`arguments_sha256`, the `arguments` actually used and a fresh UTC
`observed_at`. The browser `result` is
`{"query":"havregryn","currency":"NOK","products":[{"name":"…","url":"…"}]}`.
Include a `package` label or integer `price_minor` only when the product
page shows it. A shop's public price may differ from the signed-in cart.

For a connector read use `"transport":"connector"`. A private cart,
delivery or order read also needs `"selected_address_id"` from the original
account. Return the actual structured response under `result` and the
before/after selected-address tool results under `account_before` and
`account_after`. Project those two fields to the original IDs and selection
flags. Never include address text, card or sign-in data.
If the tool is absent, blocked, or returned only prose, submit
`"unavailable":true` in place of the result, arguments and account fields. The program
reports host-supplied observations and distinguishes expired and historical
reads. Check the same shop and account again before any consequential step.

For a cart handoff, read the current `shopping_list` and pass its `list_ref`:

```json
{"provider":"oda","operation":"handoff","action":"cart","list_ref":"<current list_ref>"}
```

The handoff includes the first shopping-list page. Use `next_offset` with
fresh `shopping_list get` calls and verify each page has the same `list_ref`.

Use `delivery` with a `date`, `checkout` with the `date`, `payment`
(`vipps` or `card` as supported) and `maximum_total_minor`, or
`edit_order`/`cancel_order` with the original `order_id`. The program
retains the exact handoff scope and gives the merchant link. Use the signed-in
merchant site or the original managed installation to continue.

### Start Vipps and verify checkout

For an approved Oda or MENY Vipps checkout, the agent checks the cart, delivery
address, dated window, method and total including fees on the merchant's last
review. Match these to the owner's approval and resolve any earlier attempt in
that account. Review the merchant's sales terms if they appear on the payment
control. If Duet presents **Allow once**, the owner approves that specific
action in Duet.

Where the host and merchant allow it, the agent starts Vipps once from the
approved checkout. In Oda use **Betal med Vipps** when offered. In MENY select
Vipps first, then use **Til betaling**. If the original Vipps page also
requires **Neste** or **Next** to send the request, verify the merchant, amount
and recipient there and submit that separate step once. Wait for that page to
show that the request was sent. The owner approves the matching merchant and
amount in the Vipps app.
[Duet approvals](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet) · [Oda checkout](https://oda.com/mcp) · [MENY Vipps checkout](https://meny.no/tjenester/vipps)

Verify both the exact order and the retailer's explicit payment status on
the confirmation or original order page. Report a pending or unclear outcome
as such. Keep working from the original checkout and task until its outcome
is resolved. A handoff's `dispatch: false` describes the program call. The
saved scope is a reference for the live merchant review. If the host cannot
start Vipps, give the exact blocker and use the original managed checkout
workflow for agent-triggered payment.

## PDF export and routines

Read the saved menu with `menu get`, then call
`recipe_delivery export_pdf` with its exact `menu_ref`. Pass
`--delivery-output` to the `call` command with a new task output path, such
as `/mnt/data/menu.pdf` when that folder is available. The result has an
`export_id`, filename, length and checksum. Link the file in the current
Duet task when its file attachment surface exposes it. To bring the same
frozen PDF into a later task, use `recipe_delivery copy_pdf` with
`export_id`, a new request UUID and a new output file.
Email and delivery acceptance require the original verified sender workflow.

Duet supports user-created reminders and routines. A useful first routine is a
reminder to review the saved menu, with the original private project as
context. Test one occurrence by resuming and opening the original menu
receipt. That reads the project without adding a checkpoint. The checkpoint
runner installs no background job and can't place orders or send recipes on
a schedule.
[Duet routines and approvals](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet)

The README icon is a pixel-art rendering of the [Claude Duet app mark](https://play.google.com/store/apps/details?id=com.anthropic.aibo).

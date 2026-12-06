<p align="center">
  <img src="assets/meal-concierge-banner.png" alt="Meal Concierge — a retro cooking-pot mascot delivering groceries. Plan meals. Save recipes. Shop smarter." width="1000">
</p>

<p align="center">
  <a href="#agent-support"><img src="assets/icons/hermes.png" alt="Hermes Agent" title="Hermes Agent" width="48" height="48"></a>
  <a href="#agent-support"><img src="assets/icons/openclaw.png" alt="OpenClaw" title="OpenClaw" width="48" height="48"></a>
  <a href="#agent-support"><img src="assets/icons/nanoclaw.png" alt="NanoClaw" title="NanoClaw" width="48" height="48"></a>
  <a href="#agent-support"><img src="assets/icons/codex.png" alt="Codex" title="Codex" width="48" height="48"></a>
  <a href="#agent-support"><img src="assets/icons/claude-code.png" alt="Claude Code" title="Claude Code" width="48" height="48"></a>
  <a href="#agent-support"><img src="assets/icons/grok-bot.png" alt="Grok Bot" title="Grok Bot" width="48" height="48"></a>
  <a href="#agent-support"><img src="assets/icons/dots.png" alt="ChatGPT Dots" title="ChatGPT Dots" width="48" height="48"></a>
</p>

<p align="center">
  <a href="#stores-and-payment"><img src="assets/icons/oda.png" alt="Oda" title="Oda" width="40" height="40"></a>
  <a href="#stores-and-payment"><img src="assets/icons/mathem.png" alt="Mathem" title="Mathem" width="40" height="40"></a>
  <a href="#stores-and-payment"><img src="assets/icons/meny.png" alt="MENY" title="MENY" width="80" height="40"></a>
</p>

**Plan meals, save recipes and shop for groceries through your AI agent.**

Use food you already have and shop through **Oda, Mathem or MENY**.
Meal Concierge saves your recipes, menus and preferences in your household.
You can start with menus and shopping lists and connect a store when you want to shop.

[Set up with your agent](#set-up-with-your-agent) · [Agent support](#agent-support) · [First use](#first-use) ·
[Update](#update-meal-concierge) · [Recipe collection](#add-or-update-the-recipe-collection) ·
[User guide](docs/usage.md) · [Recipes, PDF and email](docs/recipe-delivery.md)

## Installation

<a id="set-up-with-a-chatgpt-dot"></a>

### Set up with your agent

Copy this message into the agent you want to use. For a ChatGPT Dot or Grok Bot,
use its own private conversation. If one agent is setting up another, name the
target in your message, for example “Set this up for Hermes on my home server.”

```text
Set up Meal Concierge for me from https://github.com/poisdahl/meal-concierge
Ask me which agent, computer or household to use if the target is unclear.
Reuse my existing household and keep its installed version, data and settings.
For a new installation, use the latest published stable program release
(vMAJOR.MINOR.PATCH). Pin its tag to the full commit. Use the Agent support table in
the README for the version you are setting up to find my agent’s guide.

For a new household, offer Oda, MENY, Mathem or planning without a store.
Show the household defaults and ask what to keep or change. If I choose a store,
guide me through private sign-in and verify the connection with a cart read.
For planning only, show me a menu and its shopping list. Check that my agent
can use the installed skill and tools. Tell me the running tag and commit
and anything still needed to finish setup.
```

If your agent cannot fetch the repository, make a local checkout of the
[stable program release](docs/runtime.md#choose-a-program-release) available to the
agent and point it to the matching guide in that checkout. To upgrade an existing household, use the [update prompt](#update-meal-concierge).

### Agent support

| Agent | Where it connects |
|---|---|
| [Hermes Agent](docs/hermes.md) | Service on the same host. |
| [OpenClaw](docs/openclaw.md) | Service on the same host. |
| [NanoClaw](docs/nanoclaw.md) | Service on the same host; trusted agent groups connect from containers. |
| [Codex and ChatGPT Work Local](docs/client-install.md) | Same local package; Codex desktop/CLI or Work Local on the service host. |
| [Claude Code](docs/client-install.md) | CLI or Claude Desktop **Code → Local**, on the service host. |
| [Grok Bot](docs/grok.md) | Grok's cloud computer. |
| [Muse](docs/muse.md) | Managed household service on a compatible host. Muse also has limited native adapters. |
| [ChatGPT Dots](docs/dots.md) | Cloud meal planning and shopping with Oda, MENY or Mathem. See [store setup and coverage](docs/dots.md#store-availability). |

### Requirements

- **Python 3.10+ and uv** for installation. The installer manages its own Python
  environment and dependencies.
- **Native background services** use user systemd on Linux or a logged-in user's
  launchd session on Apple Silicon macOS. See the cloud guides for those hosts.
- **Managed store runtimes** use agent-browser and Chrome or non-snap Chromium. See
  [shared setup](docs/runtime.md#what-you-need) for supported versions and host
  requirements, or [Grok's browser setup](docs/grok.md#browser-and-login) for its
  native browser option.

### Stores and payment

Use Meal Concierge **without a store** for recipes, inspiration, menus and a
normal shopping list. No store account or browser is required in this mode.
Optionally connect **one store per installation** for product suggestions and
ordering. Trusted agents can share a managed household. Shopping against your
own cart needs a verified store connection and delivery needs an address in
the store's service area. A Dot can also search the [public MENY catalog](docs/dots.md#public-meny-catalog)
without signing in.

This table describes the managed store runtimes.

| Store | Country / currency | Payment through Meal Concierge |
|---|---|---|
| Oda | Norway / NOK | Saved card or Vipps. |
| Mathem | Sweden / SEK | Saved card. |
| MENY | Norway / NOK | Vipps; home delivery only. |

Managed store installations use your Norwegian mobile number from their private
configuration for Vipps checkout. On Dots, checkout for all three stores runs in
the Dot's signed-in cloud browser. Use the official Vipps form for the mobile number
and approve payment requests privately in the Vipps app. Mathem uses a saved card
and may ask you to approve it with your bank. After a private Oda or Mathem browser
handoff, select **Return control**. If the chat still shows **Waiting for you**,
send **Ferdig** or **Klar** (Done) so the Dot can check the original order.
Follow the [Dots store guide](docs/dots.md#store-availability) for the cloud browser and
handoff steps.

Enter passwords, payment details and required approvals in the trusted store
or payment interface, never in chat.

#### Connecting a store on a ChatGPT Dot

On a Dot, your weekly menu and shopping list appear in chat. When you choose
a store, the Dot guides you through connecting it.

- **Oda or Mathem.** Start in your usual ChatGPT window. The Dot reuses the
  store’s official ChatGPT app or helps you add it. If ChatGPT hides the app
  identifier, give the Dot the app’s personal details link. Mathem checks the
  browser sign-in during setup and copies your current plan and recipes once.
  Oda can read your cart through the app, then checks the same account and cart
  in its cloud browser before changing the cart or checking out.
  [Connection walkthrough](docs/dots.md#connect-a-store-app-in-chatgpt) ·
  [Official Oda setup](https://oda.com/mcp) · [Official Mathem setup](https://www.mathem.se/mcp).
- **MENY.** Sign in on MENY’s website in the Dot’s cloud browser. To shop from
  an existing plan, save its recipes and menu in the signed-in MENY household.
  [Dots store guide](docs/dots.md#store-availability).

On a new Dot, ask it to reopen a saved menu and its receipt in a later task.
If its storage is temporary, keep the backup and any shopping recovery key in
owner-only storage the Dot can reopen. [Dots setup and recovery](docs/dots.md#install-with-your-dot).

## First use

> Plan four dinners for two, starting Thursday. Use the carrots we already have.

At first setup your agent asks which store to connect, including the option to
continue without a store. It reuses any choice you made during installation.
On first use, your agent reviews household settings, dietary goals and recipe
sources. Keep the defaults or describe changes. New households start with an
**editable Norwegian dietary-guideline preset**.

Meal-plan requests normally create editable saved proposals, with recipe sources
and adaptations marked. Each published dish links to its source. If a requested
source cannot be read, the agent explains the gap before offering to create
a recipe. The menu labels each agent-created dish.

For a one-off shop with flexible dates, ask for delivery options. The agent
shows any existing reservation, the earliest window it finds and tomorrow's
first available window with their local times and fees. You choose whether
to keep or change delivery.

Try these next:

- 🍽️ “Replace Thursday's dinner with something quicker, then show the full recipe.”
- 📝 “Make a shopping list from this menu.”

With a connected store:

- 🛒 “Show the groceries and estimated cost before changing the cart.”
- 🧾 “Show my cart and delivery windows, then prepare checkout.”

On a managed store installation you can also shop without a menu. Try “Add milk,
apples and crispbread to my cart.” On an Oda Dot, use a saved menu for ordinary
shopping. Ask “Show the packages and prices for my whole menu” or “Price just
the rice and carrots on my saved list.” Review any unresolved items, then ask
the Dot to add the agreed groceries. It can compare a cart with a reserved
delivery window. Adding items requires a cart with no reservation and ordinary,
ungrouped product lines. Existing goods stay in the cart. The Dot shows the
basket in chat. If Oda changes a price after adding the goods, you can review
the itemized changes and accept the exact revised cart total before checkout.
[Shop a saved menu with Oda](docs/dots.md#oda-saved-menu-shopping)

**Planning and preparing checkout do not place an order.** By default, you
confirm the final summary before ordering or cancelling where the store supports it.
Managed households can opt into standing authorization and automatic ordering
separately. A Dot can schedule planning only.

On a Mathem Dot, ask “Price just the rice and carrots on my saved list.” The Dot
uses your recorded stock to work out how many packs you need. It shows package
prices in SEK and labels a partial subtotal if a price is missing. The cart stays
as it was. To cancel an eligible Mathem order, ask the Dot to review it. It shows
the order, delivery and total, asks for confirmation, and checks the outcome
with Mathem.
For other changes to an existing order, use Mathem directly.

Bank and phone approvals stay private.
If an order, payment or cancellation result is unclear, check the original attempt
before trying again.

Automation starts off. Scheduled planning needs a persistent scheduler and an
available host. See the [user guide](docs/usage.md) for preferences and automation.

### Find and receive recipes

Search your recipe bank, connected store or the default Norwegian recipe sites
(no search API key needed). Ask to prefer store recipes if that matters to
your household. The planner can use a single source when it fits the menu.
[Recipe source preferences](docs/recipe-selection.md#source-preferences)

Broader web search is optional. You can also add
links, text or supported attachments. See [recipe search](docs/recipe-search.md)
and [adding recipes](docs/recipe-import.md).

Ask for the recipes from a saved menu whenever you need them. Chat text is
the default. PDF and images depend on your agent’s support. On a managed
installation with a configured sender, you can also request recipe email
after a confirmed menu purchase. See
[recipe delivery](docs/recipe-delivery.md).

## Update Meal Concierge

For a managed household service, ask the agent that maintains it:

> Update my existing Meal Concierge installation from
> https://github.com/poisdahl/meal-concierge to the latest published stable program
> release using docs/runtime.md#choose-a-program-release. Pin its tag to a full
> commit; do not install main. Follow docs/maintenance.md and my host's update steps.
> Preserve my recipes, settings, login, browser profile and saved data. Check
> prerequisites before stopping; use the bounded verification in that guide.
> Report the release tag, running commit and health. Do not update the recipe collection.

If your installed build is ahead of the published tag, your agent should
report the installed commit and available release and leave that build in place.

For a **ChatGPT Dot**, ask “Update Meal Concierge and keep my menus and
shopping receipts.” The Dot checks for unfinished shopping before switching
to a compatible release. If you use a private Oda Library shopping file, the Dot
upgrades that file, keeps its recovery key and reopens an earlier receipt if you
have one.
Keep the key in your approved private storage. If an operation is still
open, the Dot identifies it so you can resolve it on the original build.
[Update a Dot household](docs/dots.md#updates-and-troubleshooting)

To update **both program and collection** on a managed service, replace
“Do not update the recipe collection” in the update request above with:

> Then synchronize the latest Optional Recipe Collection. Show the withdrawal
> preview if any entries, local edits or favorites would be removed. In that
> case, import only if I approve the whole preview. Report the version, counts
> and any conflicts.

### Program releases and exact versions

[Program releases](https://github.com/poisdahl/meal-concierge/releases) use
`vMAJOR.MINOR.PATCH` tags. Choose the highest published stable program version.
Skip drafts, prereleases and the separate `recipes-*` collection. GitHub’s
“Latest” label can point to either a program or a collection.

For a specific version, give your agent the exact published program tag to install.
[How to select and verify the release](docs/runtime.md#choose-a-program-release)

To verify an existing installation without updating it, ask:

> Which Meal Concierge release are you running? On a Dot, check `tools.build` in
> the foreground runner. On a managed service, check `status.build`. Report the
> tag and commit. Say if the build has local changes or the release is unknown.
> Do not update anything.

To check for updates, ask:

> Is a newer stable Meal Concierge program release available? Compare the running
> version with the official program releases. Do not install anything.

## Add or update the recipe collection

The **Optional Recipe Collection** is installed and updated separately.
To add it or synchronize the latest published version, ask:

> Synchronize the latest Optional Recipe Collection into my existing Meal
> Concierge installation using the pack operation in docs/maintenance.md.
> Show the withdrawal preview if any entries, local edits or favorites would be
> removed. In that case, import only if I approve the whole preview. Report the
> version, counts and any conflicts or incomplete results.

Your agent prepares the collection and checks the preview of any withdrawals
against your approval before importing. A managed service stops briefly when
idle for the import. A Dot imports into its planning home between foreground
calls. An enrolled Mathem or MENY household keeps its own recipe bank.
No GitHub account or API token is needed.
[Collection import and recovery](docs/recipe-import.md#add-or-update-the-recipe-collection)
· [Collections on Dots](docs/dots.md#updates-and-troubleshooting)

### Remove the recipe collection

> Permanently remove the Optional Recipe Collection from my Meal Concierge
> installation: all collection entries (including archived ones), their local
> revisions and attached favorites. Preserve all other recipes and favorites, and reclaim
> storage used only by the collection. Follow docs/runtime.md#remove-the-recipe-collection
> and use the installation's removal command.

See [collection removal and recovery](docs/runtime.md#remove-the-recipe-collection).

## Help and privacy

For missing tools, login problems or interrupted setup, follow
[updates and recovery](docs/runtime.md#updates-failures-and-recovery).
Report unresolved errors in a [GitHub issue](https://github.com/poisdahl/meal-concierge/issues)
with your agent, operating system, store and an error message stripped of private data.
Report security vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

Household data is stored in your installation; your configured AI, store and
recipe services process relevant requests. Product matching does not guarantee
the cheapest basket or allergen safety: check ingredient labels and the final price.

[Contributing and technical documentation](CONTRIBUTING.md) · [MIT License](LICENSE)

MENY’s batch lookup builds on
[Yngve Molnes’s agenter-paa-menyen](https://github.com/YngveMolnes/agenter-paa-menyen).

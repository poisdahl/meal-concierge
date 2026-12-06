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
  <a href="#set-up-with-a-chatgpt-dot"><img src="assets/icons/dots.png" alt="ChatGPT Dots" title="ChatGPT Dots" width="48" height="48"></a>
</p>

<p align="center">
  <a href="#stores-and-payment"><img src="assets/icons/oda.png" alt="Oda" title="Oda" width="40" height="40"></a>
  <a href="#stores-and-payment"><img src="assets/icons/mathem.png" alt="Mathem" title="Mathem" width="40" height="40"></a>
  <a href="#stores-and-payment"><img src="assets/icons/meny.png" alt="MENY" title="MENY" width="80" height="40"></a>
</p>

**Plan meals, save recipes and shop for groceries through your AI agent.**

Use food you already have and shop through **Oda, Mathem or MENY**.
Meal Concierge saves your recipes, menus and preferences in your household.
On a ChatGPT Dot, your weekly menu and shopping list appear in the conversation.
You can plan without a store or connect Oda, MENY or Mathem to shop. The Dot
guides you through the account connection and any private payment approval.

[Install](#installation) · [Set up a Dot](#set-up-with-a-chatgpt-dot) · [First use](#first-use) ·
[Update](#update-meal-concierge) · [Recipe collection](#add-or-update-the-recipe-collection) ·
[User guide](docs/usage.md) · [Recipes, PDF and email](docs/recipe-delivery.md)

## Installation

Choose the guide for the agent and computer that will hold your household.
Use the installer and guide from the same program release. [Program releases](#program-releases-and-exact-versions)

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

### Set up with a ChatGPT Dot

Send this in your private Dot conversation:

> Set up Meal Concierge on your cloud computer from https://github.com/poisdahl/meal-concierge.
> Reuse my household if one is already installed. For a new installation, follow docs/dots.md from
> the latest stable program release. Load the installed skill and verify the
> foreground runner. For a new household, ask whether I want Oda, MENY, Mathem
> or no store. Show my household settings and ask whether to keep or change them.
> Guide me through the store I choose and verify the connection before shopping.
> Show menus and shopping lists in chat when I plan. Tell me the installed tag and commit.

**Choosing a store on a Dot.** Oda and Mathem use their respective official ChatGPT
apps for products, cart and delivery. The Dot reuses an existing connection
or guides you through adding the selected store's MCP server and private sign-in.
Start in your usual ChatGPT window. After installation the Dot checks that
it can read the store. During enrollment Mathem checks its tab in the Dot's
cloud browser. If you are already signed in there, the Dot uses that session.
If either store asks you to sign in on its website, the Dot hands you that tab.
Sign in privately, check that your delivery addresses page opens there and
choose **Return control** in your Dot's browser. The Oda app can read your cart first. Before
changing the cart or checking out, the Dot verifies the same Oda account and
cart in its cloud browser.
[Connect Oda or Mathem in ChatGPT](docs/dots.md#connect-a-store-app-in-chatgpt).
MENY uses its signed-in website in the Dot's cloud browser. You can also start
with menus and lists and choose a store later. To shop an existing plan with
MENY, save its recipes and menu in the signed-in MENY household. Mathem copies
the current plan and recipe bank once at setup.
When setting up Oda, you can also include its published recipes in the same
saved menu and measured shopping list as recipes from other enabled sources.
The Dot reuses its verified connection. If ChatGPT hides the installed app’s
identifier, copy its personal app details link from ChatGPT and give it to the
Dot. Web and desktop details links are supported.
[Oda setup](https://oda.com/mcp) · [Mathem setup](https://www.mathem.se/mcp) · [First use on a Dot](docs/dots.md#first-use)

On a new Dot, ask it to reopen the saved menu and its receipt in a later task.
If its storage is temporary, keep the planning backup and any shopping recovery
key in owner-only storage the Dot can reopen.
The [Dots installation guide](docs/dots.md#install-with-your-dot) covers connecting
to the registered computer, private backups and each store's setup.

### Set up with your agent

Send this to an agent with access to the intended host, or
to **Grok Bot** for its cloud installation. Replace the bracketed name:

> Set up Meal Concierge from https://github.com/poisdahl/meal-concierge
> for my existing [Hermes / OpenClaw / NanoClaw / Codex / ChatGPT Work Local / Claude Code / Grok Bot / Muse (managed service)].
> Follow the matching installation guide. Connect to my existing household if
> present; otherwise install the latest published stable program release using
> docs/runtime.md#choose-a-program-release. Pin its tag to a full commit; do not
> install main. Ask which host and household to use. For a new household, ask whether
> I want to connect Oda, MENY or Mathem, or continue without a store. Preserve my
> data and settings. Verify the running build, tools and skill. Help me complete
> store login and activation if requested; otherwise verify local recipes, menus
> and the shopping list without a store. Report the release
> tag, running commit and any incomplete setup.

Setup reuses an existing household without upgrading it. See
[updates](#update-meal-concierge) and [exact versions](#program-releases-and-exact-versions).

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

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
Meal Concierge keeps your recipes and household preferences between conversations.
It runs on the computer hosting your agent. ChatGPT Dots can run meal planning
and shopping lists on their own cloud computer through the foreground runner.
For a new Dot, verify the saved menu and its receipt in a later task. If the
Dot has only task-local storage, keep a verified planning backup in owner-only
storage that a later task can reopen. The menu and shopping list appear in chat.
[Continue a saved menu](docs/dots.md#recover-a-store-free-planning-household).
A Dot with writable temporary storage can keep its Oda shopping records in
a private Library file. The ordinary workflow covers saved menus, delivery
and checkout. A separate one-package test verifies a real cart addition and
removal. [Shop with Oda](docs/dots.md#ordinary-oda-shopping-with-a-private-library-file)
· [Test one package](docs/dots.md#one-product-cart-in-chatgpt-library)

[Install](#installation) · [Set up a Dot](#set-up-with-a-chatgpt-dot) · [First use](#first-use) ·
[Update](#update-meal-concierge) · [Recipe collection](#add-or-update-the-recipe-collection) ·
[User guide](docs/usage.md) · [Recipes, PDF and email](docs/recipe-delivery.md)

## Installation

Use an existing agent on **Linux, Apple Silicon macOS, Grok's cloud computer,
or a ChatGPT Dot's cloud computer**.

### Agent support

| Agent | Where it connects |
|---|---|
| [Hermes Agent](docs/hermes.md) | Service on the same host. |
| [OpenClaw](docs/openclaw.md) | Service on the same host. |
| [NanoClaw](docs/nanoclaw.md) | Service on the same host; trusted agent groups connect from containers. |
| [Codex and ChatGPT Work Local](docs/client-install.md) | Same local package; Codex desktop/CLI or Work Local on the service host. |
| [Claude Code](docs/client-install.md) | CLI or Claude Desktop **Code → Local**, on the service host. |
| [Grok Bot](docs/grok.md) | Grok's cloud computer. |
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
ordering; trusted agents can share the household. Catalog matching needs your
own store connection. Delivery also needs an address in its delivery area.

This table describes the managed store runtimes.

| Store | Country / currency | Payment through Meal Concierge |
|---|---|---|
| Oda | Norway / NOK | Saved card or Vipps. |
| Mathem | Sweden / SEK | Saved card. |
| MENY | Norway / NOK | Vipps; home delivery only. |

Managed store installations use your Norwegian mobile number from their private
configuration for Vipps checkout. On Dots, checkout for all three stores runs in
the Dot's signed-in cloud browser. Use the official Vipps form for the mobile number
and approve payment requests privately in the Vipps app. Follow the
[Dots store guide](docs/dots.md#store-availability) for the cloud browser and
handoff steps.

For a MENY trial registered in a private Library file, keep the original
store tab. If the agreed delivery window stays selected after its reservation
expires, the Dot can review that window for renewal and check the new expiry.
[Renew a selected MENY delivery window](docs/dots.md#renew-a-selected-meny-delivery-window)

If the original MENY tab disappears between turns and the household is idle,
the Dot can read your orders in another tab after verifying the same account
and ordinary cart.
[Read MENY orders on a Dot](docs/dots.md#read-only-rendered-order-history)

Enter passwords, payment details and required approvals in the trusted store
or payment interface, never in chat.

### Set up with a ChatGPT Dot

Send this in your private Dot conversation:

> Set up Meal Concierge on your own cloud computer from https://github.com/poisdahl/meal-concierge.
> Follow docs/dots.md at the latest published stable release that supports Dots.
> Reuse my household if present, load the installed skill and show me the setup question.
> Show my weekly menu and shopping list in chat. For a new household, ask whether I want
> to connect Oda, MENY, Mathem or continue without a store. Guide me through my choice
> and verify the connection before shopping. Show my household settings and ask
> if I want to keep or change them. Tell me the exact commit you installed.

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
with menus and lists and choose a store later.
When setting up Oda, you can also include its published recipes in the same
saved menu and measured shopping list as recipes from other enabled sources.
[Oda setup](https://oda.com/mcp) · [Mathem setup](https://www.mathem.se/mcp) · [First use on a Dot](docs/dots.md#first-use)

On a new Dot, ask it to reopen the saved menu and its receipt in a later task.
The [Dots installation guide](docs/dots.md#install-with-your-dot) covers connecting
to the registered computer, private backups and each store's setup.

### Set up with your agent

Send this to an agent with access to the intended host, or
to **Grok Bot** for its cloud installation. Replace the bracketed name:

> Set up Meal Concierge from https://github.com/poisdahl/meal-concierge
> for my existing [Hermes / OpenClaw / NanoClaw / Codex / ChatGPT Work Local / Claude Code / Grok Bot].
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
and adaptations marked.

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

Shopping without a meal plan? “Just add milk, apples and crispbread to my cart.”

**Planning and preparing checkout do not place an order.** By default, you
confirm the final summary before ordering or cancelling. Standing authorization
and automatic ordering are separate opt-ins; bank or phone approvals still apply.
If an order, payment or cancellation result is unclear, check the original attempt
before trying again.

Automation starts off. Scheduled planning needs a persistent scheduler and an
available host. See the [user guide](docs/usage.md) for preferences and automation.

### Find and receive recipes

Search your recipe bank, connected store or the default Norwegian recipe sites
(no search API key needed). Broader web search is optional. You can also add
links, text or supported attachments. See [recipe search](docs/recipe-search.md)
and [adding recipes](docs/recipe-import.md).

Ask for a saved menu's recipes whenever you need them; no purchase is required.
Chat text is the default; PDF and images depend on your agent's support. Optional
email can also deliver recipes after a confirmed menu purchase. See
[recipe delivery](docs/recipe-delivery.md).

## Update Meal Concierge

Ask the agent managing your installation:

> Update my existing Meal Concierge installation from
> https://github.com/poisdahl/meal-concierge to the latest published stable program
> release using docs/runtime.md#choose-a-program-release. Pin its tag to a full
> commit; do not install main. Follow docs/maintenance.md and my host's update steps.
> Preserve my recipes, settings, login, browser profile and saved data. Check
> prerequisites before stopping; use the bounded verification in that guide.
> Report the release tag, running commit and health. Do not update the recipe collection.

For ChatGPT Dots, use the [foreground update steps](docs/dots.md#updates-and-troubleshooting).

To update **both program and collection**, replace the last sentence with:

> Then synchronize the latest Optional Recipe Collection. Permanently remove
> withdrawn collection entries, including their local revisions and attached
> favorites. Preserve all other recipes and favorites. Report the collection
> version, result counts and any conflicts or incomplete results.

### Program releases and exact versions

[Program releases](https://github.com/poisdahl/meal-concierge/releases) use tags
such as **v0.1.2**; `recipes-*` tags belong to the separate collection.
Choose the highest published stable `vMAJOR.MINOR.PATCH` version, excluding drafts
and prereleases. GitHub's “Latest” label may point to a recipe collection. Use the
selected program release's own installer and matching guides.

For a specific version, replace “the latest published stable program release”
with “program release v0.1.2” (or your chosen published version).
See [release selection](docs/runtime.md#choose-a-program-release).

To verify an existing installation without updating it, ask:

> Which Meal Concierge release are you running? Read service status and report
> any local changes or unknown release identity. Do not update anything.

To check for updates, ask:

> Is a newer stable Meal Concierge program release available? Compare the running
> version with the official program releases. Do not install anything.

## Add or update the recipe collection

The **Optional Recipe Collection** is installed and updated separately.
To add it or synchronize the latest published version, ask:

> Synchronize the latest Optional Recipe Collection into my existing Meal
> Concierge installation. Permanently remove withdrawn collection entries,
> including their local revisions and attached favorites. Preserve all other
> recipes and favorites. Follow docs/maintenance.md; use the installer's pack
> operation, not individual recipe tools. Report the version, result counts and
> any conflicts or incomplete results.

Your agent downloads and verifies the collection while the service runs, then
stops it when idle to import and restarts it afterward. No GitHub account or API
token is needed. See [import and recovery details](docs/recipe-import.md#add-or-update-the-recipe-collection).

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

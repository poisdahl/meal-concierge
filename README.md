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
  <a href="docs/duet.md#set-up-with-claude-duet"><img src="assets/icons/duet.png" alt="Claude Duet setup" title="Claude Duet" width="48" height="48"></a>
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

Paste this message as written into an agent that can run commands on the
computer where you want your household. For a ChatGPT Dot or Grok Bot, use its own private conversation.
For Claude Duet, start in a private cloud task and follow its [setup guide](docs/duet.md#set-up-with-claude-duet).
If Codex is setting up Hermes, for example, add “For my Hermes profile on my
home server.” The [agent table](#agent-support) shows where to start.

```text
Set up Meal Concierge for me from https://github.com/poisdahl/meal-concierge
Use the project guides for installation, connection and verification only.
Verify the target computer and household. Ask if the profile or group is unclear.
Reuse an existing household with its current version, data, settings and guide.
For a new installation, look up the published stable program releases on GitHub.
Choose the highest version number automatically unless I name an exact release.
Skip recipe collections. Use the full commit the selected tag points to.
For Claude Duet, use a build that includes duet.py and docs/duet.md. If the
latest stable release predates Duet support, use the exact commit of the official
origin/main and follow the Duet guide from that checkout. Honor an exact
release or commit I provide.
Use the host guide in that checkout’s docs/ directory. Tell me if either
the release or guide cannot be verified.

Before creating a household, offer Oda or MENY (Norway), Mathem (Sweden) or
planning without a store. For unfinished setup, use my previous answers.
Show any household settings still to review and ask what to keep or change.
Reuse the selected store connection or guide me through its official sign-in
privately. For managed and Dot connections, verify access with a read-only
check of my cart. In Duet, follow the setup response's selected-store guidance.
For Oda or Mathem, verify an actual read-only catalog call when connecting MCP.
For MENY, use the public catalog. Guide me through private retailer sign-in in
Duet's cloud browser when a requested step needs it. For planning, use the
installed tools to show me a menu and its shopping list. Store access is optional.

Check the skill and tools from the agent I’ll use. Report its running tag,
full commit, any local changes and anything you couldn’t verify.
```

If the target computer cannot reach GitHub, give the agent a clean checkout,
its path on that computer, and the published tag and full commit you verified
online. The installer still needs access to its dependencies. [Release selection and requirements](docs/runtime.md#choose-a-program-release).

To upgrade an existing household, use the [update prompt](#update-meal-concierge).

### Agent support

| Agent | Where to send the setup prompt |
|---|---|
| [Hermes Agent](docs/hermes.md) | An agent on the Hermes host. Name the profile you use. |
| [OpenClaw](docs/openclaw.md) | An agent with access to the OpenClaw gateway host and its configuration. |
| [NanoClaw](docs/nanoclaw.md) | An agent on the NanoClaw host. Name the trusted NanoClaw chat group to connect. |
| [Codex and ChatGPT Work Local](docs/client-install.md) | Codex desktop or CLI, or a Work Local session, on the service host. |
| [Claude Code](docs/client-install.md) | Claude Code CLI or Claude Desktop **Code → Local**, on the service host. |
| [Grok Bot](docs/grok.md) | That Bot’s private conversation on its own cloud computer. |
| [Muse](docs/muse.md) | An agent with access to the compatible host for your managed household. The guide also covers limited native adapters. |
| [ChatGPT Dots](docs/dots.md) | That Dot’s private conversation. It connects to its registered cloud computer. |
| [Claude Duet](docs/duet.md) | A private Duet cloud task with access to the household’s private project folder. |

On a shared host, choose a trusted profile, group or Bot. People who can use
its household connection can act with the store account’s permissions.

### Requirements

- **Python 3.10+ and uv** on the computer running Meal Concierge. The installer
  manages its own Python environment and dependencies.
- **Native background services** use user systemd on Linux or a logged-in user's
  launchd session on Apple Silicon macOS. Grok, Dots and Duet use their own cloud
  computers. [Grok setup](docs/grok.md) · [Dots setup](docs/dots.md) · [Duet setup](docs/duet.md).
- **Managed store runtimes** use agent-browser and Chrome or non-snap Chromium. See
  [shared setup](docs/runtime.md#what-you-need) for supported versions and host
  requirements, or [Grok's browser setup](docs/grok.md#browser-and-login) for its
  native browser option.

### Stores and payment

On Claude Duet, connect Oda or Mathem in Claude and verify the connection in
your Duet task with a read-only catalog call. Use Duet's cloud browser for
retailer sign-in, including Oda checkout and MENY shopping. For cart changes,
delivery, checkout or order changes, follow the merchant handoff or reopen the
original managed installation. Where supported, the agent starts Vipps and
you approve on your phone.
[Connect Oda or Mathem](docs/duet.md#connect-oda-or-mathem-in-claude) · [Sign in to the retailer](docs/duet.md#sign-in-to-the-retailer-in-duets-cloud-browser) · [Check out with Vipps](docs/duet.md#start-vipps-and-verify-checkout)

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

For Vipps on a managed installation, Meal Concierge uses the Norwegian mobile
number in your private configuration.

On a Dot, checkout for all three stores runs in its signed-in cloud browser. Use the official Vipps form for the mobile number
and approve payment requests privately in the Vipps app. Mathem uses a saved card
and may ask you to approve it with your bank. After a private Oda or Mathem browser
handoff, select **Return control**. If the chat still shows **Waiting for you**,
send **Ferdig** or **Klar** so the Dot can check the original order.
Follow the [Dots store guide](docs/dots.md#store-availability) for the cloud browser and
handoff steps.

Enter passwords, payment details and required approvals in the trusted store
or payment interface, never in chat.

#### Connecting a store on a ChatGPT Dot

On a Dot, your weekly menu and shopping list appear in chat. When you choose
a store, the Dot guides you through connecting it.

- **Oda or Mathem.** The Dot reuses the official store app if it is connected.
  If you need to add it, open your usual ChatGPT window, enable it for this Dot
  and return to the Dot’s conversation. If the Dot asks which app you installed,
  copy its details link from your personal ChatGPT apps into the conversation. Mathem checks the
  browser sign-in during setup and copies your current plan and recipes once.
  Oda can read your cart through the app, then checks the same account and cart
  in its cloud browser before changing the cart or checking out.
  [Connection walkthrough](docs/dots.md#connect-a-store-app-in-chatgpt) ·
  [Official Oda setup](https://oda.com/mcp) · [Official Mathem setup](https://www.mathem.se/mcp).
- **MENY.** Sign in on MENY’s website in the Dot’s cloud browser. To shop from
  an existing plan, save its recipes and menu in the signed-in MENY household.
  [Dots store guide](docs/dots.md#store-availability).

On a new Dot, ask it to reopen a saved menu and the record of saving it in a later task.
If its storage is temporary, keep the backup and any shopping recovery key in
owner-only storage the Dot can reopen. [Planning backup and recovery](docs/dots.md#recover-a-store-free-planning-household).

## First use

> Plan four dinners for two, starting Thursday. Use the carrots we already have.

At first use, your agent picks up where setup left off. It keeps your store
choice and any household settings you already reviewed. You can change your
household size, portions, dietary goals or recipe sources later. New households
start with an **editable Norwegian dietary-guideline preset**.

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

Send this to the agent that maintains your household. For a Dot, use its private conversation.
For Claude Duet, reopen the last project checkpoint and follow the
[Duet update steps](docs/duet.md#reopen-update-and-recover).

```text
Update the Meal Concierge program for my existing household from
https://github.com/poisdahl/meal-concierge. Ask if the target is unclear.
Use the exact published program release I request. Otherwise, look up the
published stable program releases and choose the highest version number.
Skip recipe collections. Use the full commit the selected tag points to. Check my
running build and any unfinished shopping first.
If my build is ahead, keep it. If local changes or an open operation need
attention, explain what needs resolving before switching builds.
Use the maintenance and host instructions from the selected release.
Preserve my menus, settings, store login, browser profile, keys and receipts.
Check prerequisites before switching. Verify the running build and the
household from my agent, then report its tag, commit and status.
```

On a Dot with a private Oda shopping file, the upgrade keeps the file and its
recovery key. The Dot reopens a previous receipt when available. Keep the key
in your approved private storage. [Update a Dot household](docs/dots.md#updates-and-troubleshooting).

The program and the Optional Recipe Collection are updated separately. To update
both on a managed service, add this to your message.

```text
Also synchronize the latest Optional Recipe Collection. If the preview shows
withdrawals, show it to me and wait for my approval before importing. Report
the collection version, counts and any conflicts.
```

### Program releases and exact versions

[Program releases](https://github.com/poisdahl/meal-concierge/releases) use
`vMAJOR.MINOR.PATCH` tags. Choose the highest published stable program version.
Skip drafts, prereleases and the separate `recipes-*` collection. GitHub’s
“Latest” label can point to either a program or a collection.

For a specific version, give your agent the exact published program tag to install.
[How to select and verify the release](docs/runtime.md#choose-a-program-release)

To check which version is running, send this message.

```text
Which Meal Concierge release are you running? On a Dot, check tools.build in
the foreground runner. On a managed service, check status.build. Report the
tag, commit, any local changes and anything unknown. This is a version check only.
```

For an availability check, send this message.

```text
Find the highest version number among the published stable program releases
at https://github.com/poisdahl/meal-concierge. Skip recipe collections. Compare
it with my household’s verified running build and report both versions.
This is a version check only.
```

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

# Using Meal Concierge

Talk to your agent in your preferred language. Start with a request such as:

> Plan four dinners from Thursday for two, using the carrots we already have.

Meal Concierge works without a store using saved recipes, an optional offline
collection and enabled recipe discovery. You can plan menus and keep a shopping
list without logging into a retailer.

With a store connection it can use recipes from that store without
an imported recipe collection. It can also use recipes you save in its local
bank. See [adding recipes](recipe-import.md) for personal recipes and the
optional offline collection.

## Set up your household

At first setup, choose Oda (Norway), MENY (Norway), Mathem (Sweden) or
continue without a store. Your agent reuses a choice you already made during
installation. Review the household size, portions, dietary preferences, meal
plan and recipe sources. Keep the suggested settings or describe your changes.
On a ChatGPT Dot, complete this first preference review in the planning
household before enrolling the store. Your agent then guides you through any
sign-in the store requires. You can revisit your preferences at any time.
In Claude Duet, keep the project checkpoint and the saved operation UUID.
Both help a later task reopen the same result. [Using Meal Concierge in Duet](duet.md)

Reset only the settings you name. For agent tools, profile `reset` requires
explicit `paths` such as `["meals.portions"]`; `["*"]` resets the entire profile,
including saved dietary exclusions. The response includes the affected previous
values. An omitted or empty list does not reset anything.

The agent gives a short guide as you make the relevant choices. Ask at any time:
"Show everything Meal Concierge can do and all my settings and preferences."
That overview includes meal and purchasing preferences, recurring groceries,
pantry assumptions, recipe sources, delivery options and optional automation.
The default cooking-time preference is 0–45 minutes of active work, with 60 as a
soft upper limit. Elapsed oven or resting time is separate; missing times remain
unknown. Organic and local labels carry no default price premium.

Examples:

- “We are two adults. Plan five dinners and leave Friday free.”
- “Cook twice a week, with leftovers for the other days.”
- “Include vegetarian lunches as well as dinners.”
- “Show which recipe sources you are using.”

One installation belongs to one household. A managed household started without
a store can connect its first store later while keeping recipes, menus and its
shopping list. A managed household's orders and shopping settings stay with
the original provider. Use a separate managed installation to shop at another
store. In Claude Duet, keep the planning project and change its store choice.
Multiple trusted agents can share one installation.
[Switch stores in Duet](duet.md#switch-the-retailer-for-a-new-shop)

## Shopping lists, with or without a store

Ask “Make a shopping list from this menu” or “Add coffee and paper to my list.”
The ordinary list is local: it combines ingredient quantities, portions and batch
cooking, subtracts explicitly recorded stock, and keeps uncertain quantities
visible. You can check items off, add personal extras and ask for a plain-text
list. Checking an item does not update pantry stock or a shopping cart.
Changed quantities reopen checked rows; a new independent menu starts fresh
checks. Personal extras remain until you remove them. Explicit replanning keeps
unchanged checks within the same shopping task.

The list also returns one `stock_check` for the whole menu, with grouped total
needs, the remaining amount, pantry/optional flags and recorded-answer status.
Its counts cover every item; follow its bounded pages before asking one combined
stock question. Answer through `shopping_list record_stock` with the current
`stock_ref` and `stock_answers` by `requirement_id`: `have_all`, `have_quantity`,
`include`, or `omit` for optional ingredients. A partial answer is the total stock
available for that ingredient, allocated once across dishes, not an additional
amount on top of an earlier answer. Unknown optional amounts remain unresolved
unless explicitly covered or omitted. Saved answers take precedence over older
preparation requests.

An edit carries answers only for the same stable preparation source with an
unchanged recipe snapshot and shopping amount. Changed, removed or historical
sources are reported as `stock_answers_dropped` and need a new answer; unrelated
menus and legacy preparations without stable source identity inherit none.
Recording stock is local and changes no retailer cart or purchase. After changing
stock, prepare a fresh product review for the current menu before applying it.

Ask explicitly for product suggestions from the connected Oda, Mathem or MENY
catalog to tailor the menu ingredients to that store. A store connection is
required, but you do not have to order: you can use the suggestions when shopping
in person. The generic list remains available when the store is disconnected.
Product suggestions and price estimates cover **menu ingredients**; personal
extras stay on the ordinary list and are not included in the estimate. Delivery
fees and recurring groceries are also excluded from this view.

In a private Oda chat using the managed client, the Dots plugin or the Duet
connector, try “Search for oats and
show which ones this account has bought before.” Only products Oda marks as
previous purchases get that label. This request leaves product selection
unchanged. Meal Concierge does not save these markers in the household.

Oda suggestions may serve as a reference when shopping at REMA, but they do not
verify REMA's assortment, prices or stock. Prices and availability always belong
to the named retailer. One installation does not compare several connected
retailers. To order, ask to add the reviewed products to the cart and continue
through the existing cart, delivery and checkout steps.

## Dietary goals and substitutions

New installations start with an explicit, editable Norwegian dietary-guideline
preset, including adult daily and weekly reference quantities. Setup explains
this starting choice and offers to keep, change or remove it; the retailer or
conversation language does not determine the household's dietary goals. The
preset favors plant-rich meals, fish and legumes and minimizes processed red
and white meat. Its amounts describe the whole diet, not dinner-only quotas or
raw shopping weights. The agent applies the actual saved goals to ingredients
and methods; service readiness and ranking do not certify nutritional compliance.

The maintained summary cites [Helsenorge](https://www.helsenorge.no/kosthold-og-ernaring/kostradene/)
and [Helsedirektoratet](https://www.helsedirektoratet.no/faglige-rad/kostradene-og-naeringsstoffer/kostrad-for-befolkningen).
It lives entirely in `diet.patterns`; replacing or clearing that list removes the
preset. Existing profiles, including empty/custom goals, remain unchanged. For an
older generic “national guidelines” goal, clarify the intended country once rather
than silently replacing it. Separate saved nutritional targets still apply.

Optional numeric targets start disabled: zero minima, an empty fish-gram range
and all-zero plate fractions mean no additional target. They are not an
instruction to eat zero of those foods. An explicit fish range `[0, 0]` is a
zero-fish target, distinct from an empty range. Existing profiles keep all their
saved values during upgrades; changing a dietary pattern does not erase separate
saved targets. Ask to change those too if they no longer fit. An explicit profile
reset restores the installation's configured defaults for the selected fields.

Avoided ingredients should be left out or replaced with something that works in
the dish. Any nutritional reason for choosing one replacement over another must
come from your saved goals and available product information. A plant-based label
alone establishes neither nutritional fit nor allergy safety. The agent explains
material substitutions; it does not silently relax avoid preferences or turn them
into allergies.

## Plan, save and adjust meals

Plan for dates, a period or a number of dinners, including across calendar weeks.
Weekly planning and automation remain optional. The first saved-plan message
names each recipe’s actual source with its link, marks adaptations, and offers
full ingredients and steps, recipe swaps and using ingredients you already have. A short plan is assessed for the days it covers, not as a whole week's diet.

A normal meal-plan request creates an editable saved proposal. Review its dishes,
dates, portions and any missing information, then ask for changes as needed. If
saving is blocked, the agent should explain why and distinguish the unsaved
proposal from the active plan. Saved menus keep the recipes and amounts used for
that plan, even if the original recipes later change.

- “Replace Wednesday's dinner with a quicker dish.”
- “Add lunch for Saturday.”
- “Make four portions on Monday and use two on Tuesday.”
- “We didn't cook Tuesday's meal. Replan the rest of the week.”
- “We liked this dish. Remember that for future menus.”

Tell the agent which meals share a batch of food so ingredients are counted
for the cooking batch. Changing portions is different from adding another
independent meal. Cooking feedback and recipe favorites are separate: you can
mark a dish as a favorite without claiming you cooked it.

## Use ingredients you already have

> We have 500 g rice and six carrots. Prefer recipes that use them.

Meal Concierge can use that information when choosing recipes and calculating
what to buy for the current plan. It does not maintain an automatic inventory
of your kitchen. Specify quantities when you know them, and tell the agent
which existing cart items are extra household shopping.

During setup, choose whether salt, pepper and cooking oil can normally be assumed
available. An accepted list avoids repeated questions for ordinary amounts. The
agent still asks about unusual quantities or a different oil type, and checks
roughly every eight weeks during your next normal shop whether anything needs
restocking. It never buys merely because a check is due. Other recipe staples,
such as butter, sugar and flour, get one combined stock question for the plan.

## Recipes and favorites

Save a recipe from a link, text, supported attachment or connected recipe library.
Review extracted portions, ingredients and steps before saving; uncertain
quantities stay visible. Ask to edit, favorite or archive a saved recipe.

- “Save this recipe and mark it as a favorite.”
- “Show my favorite vegetarian recipes.”
- “Use only my saved recipes for this menu.”
- “Which recipe sources are on, and which do you use first?”
- “Prefer my own cookbooks, and use the store's recipes only occasionally.”

Recipes come from your own saved recipes, any installed collections, your
store and recipe websites. Each source can
be switched on or off, and marked as **preferred** (considered first) or
**occasional** (considered after the others). Everything else is normal. A
preference decides between comparable dishes; it never overrides your dietary
rules or a dish you ask for by name. Your own recipes and installed
collections share one on/off switch.

Store recipes may have store-specific usage restrictions and may not be suitable
for shopping at another retailer. Source links and credits remain attached.
See [recipe import](recipe-import.md) for formats, Mealie/RecipeSage and
[updating the optional collection](runtime.md#versioned-recipe-package-integration).

## Groceries and prices

Ask to review the groceries for your saved menu, then add what is missing.
Meal Concierge matches ingredients to products and package sizes, checks the
live cart and accounts for verified goods already there. It may need your choice
where a quantity, substitution or package size is unclear.

- “Show the groceries and estimated cost before changing the cart.”
- “Compare a cheaper version of this menu.”
- “Find suitable offers on dinner ingredients, then suggest meals around them.”

On a managed store installation, you can also ask for groceries without a
menu. For example, “Make sure we have two cartons of milk in the cart” or
“Add our usual household items as well.”

On a ChatGPT Dot, Oda can add all or selected measured ingredients from your
saved menu. For example, “Show the milk and carrots from this menu and add
the packages I approve.” Personal extras can stay on the shopping list.
See [Oda saved-menu shopping](dots.md#oda-saved-menu-shopping).

On a Mathem Dot, ask “What would just the rice and eggs on my saved list cost?”
The Dot uses the remaining amounts after recorded stock, shows the packs and
prices in SEK, and leaves the cart untouched. If several products match, choose
one to price. If some prices are missing, the Dot shows a partial merchandise
subtotal. Delivery, bags, deposits and checkout fees are extra.
[Mathem on Dots](dots.md#connect-mathem)

For a one-off order, ask for the earliest delivery or tomorrow's options.
With flexible dates the agent checks today and tomorrow in the store's
time zone, then later dates as needed. It shows an existing selection
separately, gives local windows and available fees and asks which you want.
If you already chose a specific window, the agent carries it into the payable
review. The weekly schedule's preferred delivery day applies to recurring
planning. A fresh cart with flexible dates has no fixed two-day lead time.

Product selection considers dietary and cooking suitability, actual need and
the lowest payable total for quantities you can use. The agent should explain
a material premium for a meaningful benefit, and avoid excess packs bought only
for a lower unit price. It can use observed offers when choosing recipes, checking
membership and multibuy conditions. Search coverage differs by store; this is
not a guarantee that every campaign or the globally cheapest basket was found.

Recurring groceries can follow elapsed time, such as one pack every 21 days from
the last confirmed purchase. An overdue item stays due for one normal quantity
at the next regular shop, without catch-up packs. Existing calendar schedules
remain available. Incidental top-up orders include only the requested goods
unless you ask for recurring items too. Fruit quantities belong in these items,
rather than duplicated in general meal preferences.

A menu estimate is not the final order price. Delivery, discounts, deposits,
other fees and changing product prices can affect checkout. Product selection
does not guarantee the cheapest possible basket.

Dietary preferences guide planning and product selection. Check ingredient labels
and allergens yourself; missing information is not proof a product is suitable.

## Checkout and existing orders

Review the cart and choose delivery with your agent. For Oda and Mathem,
prepare checkout, then confirm the final summary. Both support saved-card
checkout in their dedicated browser. Oda also supports Vipps; MENY uses Vipps.
Complete any store, bank or phone approval yourself.

“Show my cart and available delivery windows” and “Prepare checkout and show
the final total” both stop before placing an order. A managed installation
asks for confirmation by default. With standing authorization, a clear request
to order or cancel can proceed after the agent verifies the current summary.
On a Dot, shopping uses the store’s foreground review and approval steps.

On a managed installation, you can ask to change an eligible existing order:

- “Add milk to my existing order.”
- “Remove one item from that order.”
- “Move the delivery to Friday.”
- “Cancel this order.”

On a ChatGPT Dot, Oda and MENY support changes to eligible orders. With Mathem
you can review a specific order and ask to cancel it. The Dot shows the order,
delivery and SEK total and asks you to confirm. If the reply is interrupted,
ask it to check the same cancellation. For other changes to a Mathem order,
use Mathem directly. [Dot store guide](dots.md#store-availability)

Changes depend on the store's current cutoff and available controls. Review
any price change. An accepted merchant change does not prove a bank refund has
settled. If payment or an order change is uncertain, ask the agent to inspect
the original attempt before making another one.

## Receive recipes and optionally automate planning

> Give me the recipes for the saved menu as a PDF.

Chat text is the default for new installations; PDF and available images depend
on your agent's actual attachment support. On a managed installation with a
configured sender, recipe email contains the complete recipes by default.
Choose delivery after
confirmed purchase to receive that order's saved recipes promptly. Grocery-only
orders produce no recipe message. A PDF remains useful through a supported
message destination when email is unavailable or when explicitly requested. See
[recipe delivery](recipe-delivery.md) for setup, timing and limitations.

On a managed installation with a persistent scheduler and an available host,
you can schedule a weekly plan or shopping preparation. Automatic ordering
requires a separate opt-in with delivery rules and any spending limit you
choose. Vipps still requires approval on your phone.

On a ChatGPT Dot, the native scheduler supports planning only. Choose the
task, time zone and destination chat, then check that a later plan arrives
there. See [scheduled planning on a Dot](dots.md#attachments-and-scheduled-planning).

Ask to show, change or pause the schedule. Pausing recipe messages is separate
from pausing grocery planning or ordering. Confirm which activity you want to stop.

## Updates and help

[Update the program](runtime.md#updates-failures-and-recovery) and
[update the optional collection](runtime.md#versioned-recipe-package-integration)
separately. Neither requires starting a new household.

For a ChatGPT Dot, use its [update and troubleshooting guide](dots.md#updates-and-troubleshooting).

If tools disappear from a managed installation, open a new conversation and ask
the agent to inspect its connection to the existing service. To check Oda or
Mathem after a sign-in problem, ask your agent to check the store connection
now. If sign-in is
required, complete the household's private login on its installation host.
For standalone installs, run `./install.sh store-login` from the project directory
in the runtime owner's private terminal, with the same `--home` used at installation.
For a host-managed service, use its private connection flow or ask its runtime
owner to launch the existing OAuth helper in the active runtime with the household's
configured token directory. Sign in to the same intended retailer account as the
dedicated checkout browser, then ask your agent to check again. Headless hosts
can use the [private sign-in procedure](runtime-reference.md#provider-oauth).
Keep credentials, callback codes and authorization links in the private login
session. If a cart write or order was already in progress, confirm the original
retailer account and delivery address after sign-in. The agent can then read
the original cart or order and continue its recovery. Preserve your installation and data while
troubleshooting; do not reset them to resolve a missing tool or an uncertain order.

## Who chooses the food

The host assistant chooses recipes, meal order and suitable observed products.
The ordinary tool path uses `selection_mode="agent"`; the service checks exact
references, amounts, configured restrictions and external effects. Saved numeric
food goals remain visible without blocking a meal because a name classifier
cannot recognize it; an explicitly strict target remains required. Ordinary
brands and shared packages do not require another user approval.

Recipe adaptations keep their source and are separate from originals. New
quantities are labeled estimates with assumptions. Ask to save an adaptation
when it should become a lasting bank entry. Oda, Mathem and MENY recipes retain
their store binding and use the existing schema-2 format.

If a managed Oda or Mathem installation loses the reply to an ordinary cart
update, Meal Concierge reads the cart again. When the whole cart has the requested items
and quantities, shopping can continue. The original write stays recorded as
uncertain and is never resent by recovery. If that first read is unavailable,
preparing checkout checks the cart again. If the quantities differ, ask your
agent to show the cart. Say “use this cart and continue” to accept those contents. The agent checks them again before
continuing.
A cart observation cannot confirm payment or an existing order change.

An explicit request to empty the cart uses its freshly observed digest. The menu
is retained, earlier product completion is invalidated, and an uncertain removal
is reconciled before another write. For an uncertain ordinary Oda or Mathem clear, you can also choose to keep
the currently shown cart. The earlier removal may still arrive, so checkout
reads the cart again. An empty cart is not a cancelled order.

Ask “Which recipe sources are on?” to see saved recipes, collections, the selected retailer and recipe websites with their current priority. “Prefer my family collection and use store recipes occasionally” changes selection priority while both sources stay enabled. The planner rotates through active recipes as planning dates and saved history change, and keeps dietary and availability checks in force.

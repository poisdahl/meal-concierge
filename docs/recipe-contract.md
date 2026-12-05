# Versioned culinary document contract

Recipe document versions and SQLite versions are separate. The culinary
document uses schema 2. The bank uses SQLite schema 8. Schema 6 introduced
entry origins, schema 7 records publisher versus household status changes, and
schema 8 preserves household deletions of collection entries. Stored schema-1 documents,
revisions, discovery references and digests are decoded by their original rules;
reads do not migrate them. Unversioned legacy text-only requests retain schema 1.
New producers specify `schema_version: 2`; supplying a new typed field also
selects 2. A schema-1 request containing new fields is rejected. An update cannot
downgrade an existing schema-2 document and silently discard its evidence.

Schema-2 attribution preserves valid explicit nonstandard ports on self-hosted
source links. HTTPS source links and HTTP/HTTPS original-attribution links keep
their actual scheme and port; neither grants network-fetch authority. Schema-1
URL normalization retains its original standard-HTTPS-port restriction.

The culinary version retains existing name/language/tags/steps/times/storage,
source and rights fields. Bank ID/revision, favorite/archive state, entry origin,
pack metadata and technical creation fields remain bank metadata. Projected
`entry_origin`, `pack` and `locally_modified` never become culinary facts or
user-writable origin grants. [Managed covers and bank origin](recipe-assets.md)
describe their storage and import boundaries. Provider eligibility remains
independent of entry origin.

## Recipe classification

`categories` is an optional sorted, deduplicated list with values `breakfast`,
`brunch`, `lunch`, `dinner`, `starter`, `side`, `dessert`, `snack`, `baking`, `bread`,
`drink`, `sauce`, `dressing`, `condiment`, `preserve`. Missing or empty means
unclassified. Original source labels remain in the independent free-form `tags`.
No recipe type is required to save a recipe. Categories describe culinary use;
they do not establish servings, dietary compliance or user authorization.

Cookbook transcripts accept `interpretation.categories`. The host classifies
from the recipe and relevant headings, leaving uncertain roles unspecified.
Structured/native imports and recipe-pack builds map exact known source labels
(including common Norwegian/Swedish aliases). They do not guess roles from an
ingredient, cuisine or title. Ordinary recipe updates/conversions can correct
classification. Builtin search accepts one exact `category`; recipe reads,
search results and discovery summaries expose the saved classification.

Classification is separate from a scheduled meal: a recipe can be both breakfast
and dinner, while one saved slot names a specific date, meal type and person
count. See [editing individual meals](reference.md#exact-meal-occurrence-edits).

## Quantities and matching

Schema-2 `ingredients[].quantity` is null or a reduced positive rational:

```json
{"numerator":350,"denominator":3}
```

Inputs also accept finite positive JSON numbers and exact decimal strings.
After reduction, numerator is at most 10^15 and denominator at most 10^12;
oversized inputs or scaling results fail explicitly. Arithmetic uses fractions
through scaling, requirement aggregation and product selection. Package counts
are rounded only after aggregate need is known. Twelve servings with 700 g
scaled to two require exactly 350/3 g; six such requirements aggregate to 700 g.
`portions` remains a positive finite numeric person count, or null, for existing
planner/client compatibility. Scaling reads its decimal representation exactly.
Time and cooking-temperature instructions are not mechanically scaled.

Legacy ingredient display numbers remain unchanged. Their newly calculated
shopping requirements use the same rational representation. When reading a
pre-existing frozen binary-float requirement outside the exact bounds, the sole
legacy recovery boundary accepts a rational with denominator at most 10^9 only
when its absolute difference is at most 10^-12. It does not rewrite the stored
document or historical digest. Schema-2 calculations never take this fallback.

Supported canonical dimensions include grams, millilitres and count. Shared aliases
include g/gram(s), kg/kilogram(s), ml/cl/dl/l and common litre spellings,
stk/stykk/count/piece(s), Norwegian ts/teskje(er) = 5 ml and ss/spiseskje(er) =
15 ml. The internal metric culinary aliases tsp/teaspoon(s) and
tbsp/tablespoon(s) have the same 5/15 ml meanings. Source readers mark that
English spoon convention as an estimate when its locale is unverified; it
requires explicit acceptance. US customary and metric culinary spoon measures
differ, as shown by [NIST's conversion table](https://www.nist.gov/pml/owm/metric-si/unit-conversion/approximate-conversions-us-customary-measures-metric).

Explicit `metric cup`/`metrisk kopp` = 250 ml and `us cup`/`amerikansk kopp`
= 236.5882365 ml are distinct. Explicit `us liquid quart`/`amerikansk
væskekvart` = 946.352946 ml. Unqualified cup, quart, fluid-ounce and
free-text quantities stay unresolved; source approximation remains explicit in
quantity evidence even when its selected unit has an exact conversion factor.
Mass oz = 28.349523125 g and lb = 453.59237 g use the international avoirdupois
definition ([NIST weight conversion factors](https://tsapps.nist.gov/publication/get_pdf.cfm?pub_id=200329)).
There is no automatic volume-to-mass conversion. A reader may convert only when
it has ingredient-specific evidence and retains that input/conversion basis.

Numeric drop(s)/dråpe(r), pinch(es)/klype(r), handful(s)/håndfull(er)/neve(r),
slice(s)/skive(r), bunch(es)/bunt(er)/knippe(r), pot(s)/potte(r),
sheet(s)/ark and thumb(s)/tommel/tomler each retain a
separate canonical dimension. Their source counts scale by the exact serving
ratio; this preserves the source measure without claiming a physical size or
greater measurement precision. None is equivalent to grams, millilitres,
ordinary piece counts or packages. A retailer package in an incompatible
dimension requires an explicit practical `package_count` and `quantity_basis`;
the resulting package choice remains an estimate with unknown physical coverage
and surplus. These units do not supply a weight for serving inference. Missing
quantities and explicit `scalable: false` remain unresolved.

`item` is the supplied consistent ingredient matching name. Preserve its input
in `original_text`; `raw`/`amount` are normalized display text in schema 2.

Agent recipe views, shopping-list pages, product-review pages and rendered
recipes expose a separate `display_amount`. Counts use exact mixed fractions;
mass/volume use exact short decimals when possible (decimal comma in Norwegian),
otherwise exact fractions. Unit names are localized without changing the unit's
measurement convention. No rounding or blanket gram increment is applied, and
an unknown amount stays unknown. The canonical `quantity`, `unit`, `amount`,
`raw` and all identity/digest inputs remain unchanged. Shopping-list and product
pages accept `language` for this presentation alone; changing it changes no
list reference, product approval or stored recipe.
Readers parse only explicit supported measures and otherwise keep source text
unresolved. The calling normalization workflow supplies any needed translation
into the household's matching language. Similar titles/names do not establish
ingredient or recipe identity. Product requirements merge only exact normalized
item identities in compatible unit dimensions. `pantry` is a suggestion, not
proof of stock; existing explicit pantry decisions still apply.

## Yield, evidence and acceptance

`yield` is null or:

```json
{
  "original_text":"2 loaves",
  "quantity":{"numerator":2,"denominator":1},
  "unit":"loaves",
  "evidence":{
    "quantity":{"basis":"source","input":"2 loaves","assumptions":null,"conversion":null},
    "unit":{"basis":"source","input":"2 loaves","assumptions":null,"conversion":null}
  }
}
```

Yield never supplies person servings implicitly. `portions_evidence` describes
person servings separately; ingredient `evidence.quantity` and `evidence.unit`
describe each calculation field. Evidence is:

```json
{"basis":"estimate","input":"2 loaves","assumptions":"Six slices per loaf; one slice per person.","conversion":null}
```

Yield may additionally contain `"scalable": true` when reviewed source facts
support proportionally changing the number of comparable-sized output units.
This requires a numeric yield, its unit, known person servings and usable
quantity/unit/serving evidence. Omitted or false leaves the source yield fixed,
preserving existing recipes and menus. Enable it on the source-serving recipe,
then materialize a new menu from that revision; never enable it on an old scaled
menu whose yield still describes the original batch. It does not establish a
minimum batch, vessel size or cooking time. Fractional yields remain exact and
do not imply a practical cooking method. Delivery shows opted-in current yield
separately from the unchanged source wording. Disabling calculated yield scaling
requires replacing its quantity and evidence, rather than erasing provenance.

`basis` is `source`, `user`, `estimate` or `unknown`. Input, assumptions and
conversion are nullable strings of at most 1000 characters. Deterministic
scaling adds an optional `calculation` record containing
`operation: "portion_scale"`, exact `input_quantity` and exact `factor`, retaining
the original basis/input/conversion. Ingredient and opted-in yield calculations carry
exact `input_portions` and the original `portions_evidence`, with no nested
calculation. Scaled person servings retain their original numeric input in their
own calculation. Repeated scaling keeps the original inputs and combines exact
factors. The decoder verifies that the arithmetic matches the derived values.
A calculation depending on an estimate remains estimated: readiness and display
inspect both its quantity and serving evidence, retaining each acceptance and
assumption. Original ingredient/yield wording is bounded to 500 characters.

A verified bundled pack may attach `project_review` to an estimate with explicit
assumptions: `{"publisher":"Meal Concierge","pack_id":"…","pack_version":"…"}`.
The marker must match the trusted archive descriptor. It permits scaling while
retaining the estimated basis, including dependencies of later calculations.
It is separate from personal `acceptance`; menus label it “anslag fra Meal
Concierge”. Ordinary input and editable external-library metadata cannot create
it. An unchanged exact field may retain it during a local edit. Changing the
estimated value requires new evidence and the usual local decision process.

Normalization is a version-aware decoder, not an authority check. At actual
caller/import boundaries, source claims require trusted source context or the
unchanged exact prior field. A culinary payload cannot create acceptance,
create or change service-owned calculation provenance,
relabel a known estimate, downgrade its version, remove known provider binding
or replace original attribution. Generated new input is estimated. Editable
external-library metadata cannot establish local user acceptance or publisher review.

Recipes can be read and saved with unknown servings or unaccepted estimates.
Automatic scaling accepts positive cooking estimates with stated assumptions,
explicit units and person servings, retaining estimated provenance without
fabricating user acceptance. Unknown relevant evidence remains unresolved. Product preparation
returns explicit unresolved ingredient/serving reasons rather than zero or
invented quantities. A direct inline menu never fills missing source servings
from the household profile. Explicit authored person servings remain supported.
Existing allergy/avoid/strict-time/nutrition evidence rules are unchanged; these
quantity records do not establish safety or nutritional compliance.

Recipe get/discovery responses expose `recipe_digest`. Personal estimate
acceptance is optional, not a prerequisite for ordinary planning. After the calling agent
shows the exact estimates and obtains explicit current-user acceptance, recipe
write `accept_estimates` takes either `recipe_id` plus `expected_revision`, or
`discovery_ref`; the digest; exact `estimate_fields`; and this statement:

```text
I accept these exact recipe estimates and their stated assumptions.
```

There is no replacement recipe payload. Only existing estimated fields can be
accepted. A saved recipe requires an idempotency key and creates a new revision;
an unsaved discovery creates an idempotent new frozen snapshot without a bank
entry/favorite. Acceptance is stored on each selected evidence record as
`{recipe_digest, statement}`. It retains the estimated basis and assumptions.
Copies, changed values and source content cannot invent or transplant it.
Menu/chat/email continue to show estimate labels, including after restart.

## Source identity and staged integrations

Existing source kind/publisher/author/title/url/external_id/relationship remain.
Optional `source.original` has nullable url/external_id/publisher/author/title,
preserving upstream attribution separately from an aggregator. TheMealDB
`strSource` is retained without fetching it. Primary source and permanent URLs
retain query order/encoding and unknown identifying parameters; only `utm_*`,
`fbclid`, `gclid` and `msclkid` are removed for new normalization. Old stored URL
rules remain unchanged. HTTPS credential-free URLs are required; an upstream
attribution URL may also retain HTTP honestly. No attribution field triggers a
network fetch. `external_snapshot` retains fetched timestamp, hash, source
revision, permanent URL and change notes; a hash does not replace input wording.

`rights.storage` (`full`/`link_only`) describes retained content. License/credit
strings do not authorize public redistribution. `source_provider` is nullable
`oda`/`meny`/`mathem` and remains distinct from existing operation-journal
`provider_binding`. New private schema-2 snapshots and explicit saves may retain
full original store content. The source provider is derived from the trusted
reader and known source identity, including upstream attribution and legacy
sources. A caller cannot clear a known binding through edits, copied references,
relabeling or imports. Schema-1 decoding and historical digests stay unchanged.

New saves/favorites, menu materialization, product preparation and purchases
require the matching selected provider. Reads, removal of favorites and historical
operation/email recovery preserve their existing context. Eligibility is computed
per action; it is never a persisted shopping-ready flag. A null binding does not
establish neutral provenance or publication rights. Trusted pack installation
rejects effective store binding even when an input explicitly supplies null.
Private database-plus-assets backups preserve recipes and their metadata.

Optional `image` is null or one exact versioned record with required
`asset_id: "sha256:<64 lowercase hex>"` and nullable `alt`, `source_url`,
`creator`, `credit`, `license`, `license_url`, `changes`. Text is bounded to
500 characters, credential-free HTTP or HTTPS URLs to 2048. There are no embedded bytes
or filesystem paths. Image attribution is separate from recipe-text rights.
New/replaced covers must reference an available managed local asset imported
explicitly through the attachment importer. Completed retries, existing
same-asset metadata edits, cover removal and historical reads remain usable
even if the optional file is missing. Frozen rendering retains image credits
independently of recipe-text credits, including its text-only fallback.

Mealie/RecipeSage native source readers preserve original text and distinguish
yield from servings without requiring a Meal Concierge sidecar. Supported
explicit source quantities are parsed; residual text stays unresolved. Schema-2
external-library writes and edited schema-2 sidecars report unsupported before
external dispatch rather than discarding fields. Existing supported schema-1
text-only write/reconciliation paths remain. Ordinary native JSON imports reject
privileged evidence/acceptance or unavailable new image references before committing any rows;
dedicated trusted source import/private restore handles those separately.

## Exact adaptations for planning

`recipes action=adapt` takes exactly one original `discovery_ref` or
`recipe_ref={id,revision}`, its returned original `recipe_digest` and
`source_schema_version`, plus exactly one of `changes` or a complete schema-2
`recipe`. The normal schema-2 changes path accepts optional `name`/`notes`,
`ingredients=[{index,item,assumptions,quantity?,unit?}]` and complete `steps`.
Indices are zero-based; ingredient edits require the complete coherent method.
Optional top-level `portions` scales the exact original before edits; omitted
amount/unit keeps the scaled value. The service preserves source text,
attribution, rights, provider binding and untouched estimate/calculation evidence.
Changed ingredients receive honest estimate evidence with the supplied assumptions;
old product hints, acceptance and calculated provenance are removed only there.
Original versus displayed portions and the original digest remain visible in
agent reads. Read every ingredient/step page before adapting.

The full `recipe` alternative retains the existing strict provenance checks and
requires `source.relationship="adapted"`. It cannot be combined with top-level
`portions`. Changed amount/unit/serving evidence must be an honest estimate with
assumptions; callers cannot invent source facts, accepted estimates, calculation
provenance, product hints or original snapshot hashes. Schema-1 originals require
this full schema-2 adaptation path.

The service derives a content-bound adaptation identity and returns a new frozen
`discovery_ref`, digest, readiness and shopping requirements. The original stays
unchanged, including for a URL-less personal recipe. No personal entry/favorite
is created. The reference can enter the ordinary exact planner, survives restart,
and can be explicitly saved as a separate bank entry without overwriting its
source. Repeating the same adaptation deduplicates; later bank edits create
normal revisions. Schema-1 originals remain readable; adaptation produces schema 2.
Representation-only conversion remains `convert`.

## Bounded conversion changes

`convert` also accepts `changes` instead of a complete `recipe`, for translating
an imported recipe and giving unresolved lines an amount. It takes the exact
`discovery_ref`, `recipe_digest` and `source_schema_version` of a full-storage
schema-2 discovery. Supported fields are `language`, `name`, `notes`, complete
`steps`, `estimated_portions={quantity,assumptions}` and
`ingredients=[{index,item,notes,quantity,unit,assumptions}]` with unique
zero-based indices. Ingredients cannot be added, removed, split or reordered;
that is adaptation.

The service applies the edits to its own copy of the source, by position:

- `item` and `notes` rename a line. Its quantity, unit, evidence basis and
  `original_text` are untouched, so a translated ingredient keeps a source
  amount. An unread line needs `item` together with its amount.
- A supplied `quantity`, or a `unit` of another dimension or size, needs
  `assumptions`. The quantity and unit are then recorded as an estimate that
  still points at the source line. An exact alias of the same unit (`tbsp` to
  `ss`) keeps the existing evidence.
- A renamed or re-measured row loses an estimate acceptance or project review
  that was given for the row as it was, and its store product hint. Its display
  text is rebuilt from the edited row.
- `estimated_portions` is accepted only while servings are unknown and is
  recorded as an estimate. Known source servings cannot be replaced.
- Source attribution, relationship, rights and provider binding are copied
  from the original and cannot be supplied. Stored language variants are
  dropped because they translated the previous text.

The result is a new frozen discovery, remembered as the conversion of the
original. A link-only bookmark cannot be converted.

## Reviewed language variants

A full recipe may have an optional `translations` object with at most eight
language tags (for example `en` or `nb-NO`). Omission preserves the existing
serialized recipe and digest. Each variant contains `name`, `steps`, ordered
`ingredients` display objects (`item`, optional `notes`), and a
`source_text_digest`. Include translated recipe `notes`, `storage`, `reheating`
and ingredient `notes` whenever the canonical field is present. Unknown fields
are rejected. Variants describe the **current reviewed adaptation**, including
corrections, not an uncorrected source original. Quantities, units, evidence,
rights, source identity and shopping ingredient identities are shared.

Offline authors calculate `recipe_languages.source_text_digest(normalized_recipe)`
after completing the canonical text and ingredient review, then normalize the
complete document. The digest binds ordered ingredients, preparation notes,
quantities per serving and method. Proportional scaling preserves it; substantive
quantity, method or ingredient changes require renewed review and a new binding.
Both adaptation APIs discard inherited translations. A binding establishes
consistency, not an independent attestation of culinary or translation quality.

`recipes get` exposes `available_languages` and `source_text_digest`; optional
`language` adds a separate `presentation`, also preserved in bounded MCP pages.
Canonical `item`, quantities and shopping queries remain unchanged. Exact language
matches take precedence, then the same language family, then the canonical text.
Presentation reports `requested_language`, `resolved_language`, and `fallback`.
Unstructured quantities retain the source wording; translated presentations mark
unknown quantities explicitly. No online translation is performed. Source
attribution and quantity evidence remain in their original language.

`menu save` accepts `language` to freeze the presentation choice for that menu;
`menu get` accepts a read-only language override. `recipe_delivery request`
accepts `language` to override the saved choice for that delivery only. Language
is bound to delivery idempotency; a different choice needs a new request ID.
Frozen snapshots retain reviewed variants and the resolved language metadata.
Norwegian and English renderer labels are supported. Hosts choose search queries
in the store's language independently of recipe display language.

A keyless direct typed save reuses the original intent for that exact normalized recipe and status. Supply a new idempotency key to intentionally create another personal recipe. Source identity still prevents duplicate source copies. An archived discovery save returns the current revision and explicit `restore_arguments`. Restore uses a revision check and returns the last recorded active or draft status. An old archive with no previous visible revision returns to draft.

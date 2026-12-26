"""Exact, bounded product/package selection for one menu."""

from __future__ import annotations

from copy import deepcopy
from fractions import Fraction
import hashlib
import json
import math
import re
import time
from typing import Any, Mapping
import unicodedata

from core import HouseholdError
from rpc_client import normalize_provider_failure


PRODUCT_PLAN_VERSION = "product-plan-v4"
MAX_REQUIREMENTS = 64  # Per request/observation slice, not the size of a saved menu.
MAX_ALTERNATIVE_REQUIREMENTS = 3 * MAX_REQUIREMENTS
MAX_CANDIDATES_PER_REQUIREMENT = 5
MAX_PACKAGES_PER_REQUIREMENT = 100
MAX_COMBINATIONS = 10_000

from recipe_quantities import UNITS as _UNITS, quantity_json, read_quantity


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _ref_sort_key(value: str | int) -> bytes:
    return canonical(value).encode("utf-8")


def _valid_product_ref(value: Any) -> bool:
    return (
        isinstance(value, int) and not isinstance(value, bool) and value > 0
    ) or (
        isinstance(value, str) and 1 <= len(value.encode("utf-8")) <= 500
    )


def _identity(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(unicodedata.normalize("NFC", value).split())
    if not text or len(text.encode("utf-8")) > 300:
        return None
    text = text.casefold()
    # Preparation wording does not create another stock allocation. Keep food
    # form (dried/cooked, powder/fresh) distinct; only these culinary synonyms
    # are normalized, not arbitrary comma-separated source text.
    aliases = {
        'fersk brokkoli': 'fersk brokkoli', 'brokkoli, fersk': 'fersk brokkoli',
        'fresh broccoli': 'fresh broccoli', 'broccoli, fresh': 'fresh broccoli',
        'onion, finely chopped': 'onion', 'onion , finely chopped': 'onion',
        'garlic (cloves)': 'garlic cloves', 'garlic , minced (cloves)': 'garlic cloves',
        'green bell pepper , diced': 'green pepper',
        'red bell pepper , diced': 'red pepper',
    }
    return aliases.get(text, text)


def _aggregation_identity(value: Any) -> str | None:
    """Canonicalize only reviewed whole identities that share household stock."""
    identity = _identity(value)
    aliases = {
        "garlic": "hvitløk", "garlic cloves": "hvitløk", "hvidløg": "hvitløk",
        "spring onion": "vårløk", "spring onions": "vårløk", "forårsløg": "vårløk",
        "broccoli": "brokkoli",
        "cod fillet": "torskefilet", "torsk fillet": "torskefilet",
        "salmon fillet": "laksefilet",
        "onion": "gul løk", "løg": "gul løk",
        "black beans": "sorte bønner", "white beans": "hvite bønner",
        "hvide bønner": "hvite bønner", "chickpeas": "kikerter", "kikærter": "kikerter",
        "green pepper": "grønn paprika", "red pepper": "rød paprika",
        "tomato": "tomat", "tomatoes": "tomat", "tomater": "tomat",
        "potato": "potet", "potatoes": "potet", "poteter": "potet",
        "carrot": "gulrot", "carrots": "gulrot", "gulrøtter": "gulrot",
    }
    return aliases.get(identity, identity)


def ingredient_search(identity, provider):
    """Return a reviewed provider query without changing recipe identity."""
    normalized = _identity(identity) or identity
    if provider == 'mathem':
        normalized = _aggregation_identity(normalized) or normalized
        # Whole-identity mappings only. A missing or ambiguous Swedish mapping
        # stays visible for explicit candidate review instead of guessing from
        # individual Norwegian words.
        aliases = {
            'hvitløk': 'vitlök', 'vårløk': 'salladslök', 'brokkoli': 'broccoli',
            'sorte bønner': 'svarta bönor', 'hvite bønner': 'vita bönor',
            'kikerter': 'kikärter', 'gul løk': 'gul lök',
            'grønn paprika': 'grön paprika', 'rød paprika': 'röd paprika',
            'torskefilet': 'torskfilé', 'laksefilet': 'laxfilé',
            'maisstivelse': 'majsstärkelse', 'maismel': 'majsmjöl',
            'korianderblader': 'färska korianderblad',
            'ferske korianderblader': 'färska korianderblad',
            'korianderfrø': 'korianderfrön', 'chilipulver': 'chilipulver',
            'finkornet sukker': 'finkornigt strösocker', 'melis': 'florsocker',
            'selvhevende hvetemel': 'självjäsande vetemjöl',
            'kremfløte, minst 48 % fett': 'vispgrädde, minst 48 % fett',
            'kremfløte, 38 % fett': 'vispgrädde, 38 % fett',
            'kålrot': 'kålrot',
            'britisk fruktfyll til bakst': 'brittisk mincemeat-fruktfyllning',
            'kjøttfarse av storfe og svin': 'köttfärs av nöt och fläsk',
            'kjøttdeig av storfe': 'nötfärs', 'kjøttdeig av svin': 'fläskfärs',
            'kjøttdeig av kylling': 'kycklingfärs',
            'saltet smør': 'saltat smör', 'usaltet smør': 'osaltat smör',
            'helmelk': 'standardmjölk', 'skummet melk': 'skummjölk',
        }
        return aliases.get(normalized, normalized)
    # Oda/MENY recipe items are stable Norwegian semantic identities. Exact
    # legacy aliases remain supported, but composite or ambiguous wording falls
    # through intact for explicit candidate review.
    aliases = {
        'black beans': 'sorte bønner', 'sorte bønner': 'sorte bønner',
        'white beans': 'hvite bønner', 'hvide bønner': 'hvite bønner',
        'chickpeas': 'kikerter', 'kikærter': 'kikerter',
        'black pepper': 'svart pepper', 'celery': 'stangselleri',
        'fish stock': 'fiskebuljong', 'garlic': 'hvitløk',
        'garlic cloves': 'hvitløk', 'hvidløg': 'hvitløk',
        'spring onion': 'vårløk', 'spring onions': 'vårløk',
        'forårsløg': 'vårløk', 'broccoli': 'brokkoli',
        'cod fillet': 'torskefilet', 'torskefilet': 'torskefilet',
        'salmon fillet': 'laksefilet', 'laksefilet': 'laksefilet',
        'green pepper': 'grønn paprika', 'red pepper': 'rød paprika',
        'onion': 'gul løk', 'løg': 'gul løk',
        'ground cayenne pepper': 'cayennepepper', 'ground coriander': 'malt koriander',
        'ground cumin': 'spisskummen', 'ground paprika': 'paprikapulver',
        'vegetable oil': 'matolje', 'tomatoes, diced': 'tomater',
        'tomatoes , diced': 'tomater', 'salt': 'salt', 'water': 'vann',
    }
    if normalized.startswith('fish (e.g. tilapia'):
        return 'hvit fisk filet'
    if normalized.startswith('hot pepper (optional'):
        return 'chili'
    return aliases.get(normalized, normalized)


def nonfood_candidate(product):
    name = str(product.get('name') or '').casefold()
    return bool(re.search(r'\b(?:cat food|dog food|pet food|kattemat|hundemat|kattmat|hundmat|kattfoder|hundfoder|våtfôr|tørrfôr|whiskas|ansiktsservietter|lommetørklær|lommetørkler|tørkepapir|toalettpapir|body butter|hair butter)\b', name))


def _positive_fraction(value: Any) -> Fraction | None:
    try:
        return read_quantity(value, legacy_float=True)
    except ValueError:
        return None


def _normalized_unit(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFC", value).split()).casefold()


def normalize_available_ingredients(value: Any) -> list[dict[str, Any]]:
    """An explicit planning-request assertion, never an inferred inventory."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 32:
        raise HouseholdError("available_ingredients must contain at most 32 items")
    result, seen = [], set()
    for raw in value:
        if not isinstance(raw, Mapping) or set(raw) - {"item", "quantity", "unit", "use_first"}:
            raise HouseholdError("available ingredient fields are invalid")
        identity = _identity(raw.get("item"))
        if identity is None or identity in seen:
            raise HouseholdError("available ingredients need distinct exact item names")
        seen.add(identity)
        unit = raw.get("unit")
        if unit is not None and (not isinstance(unit, str) or not unit.strip() or len(unit) > 50):
            raise HouseholdError("available ingredient unit must be bounded text")
        quantity = raw.get("quantity")
        if quantity is not None:
            quantity = _positive_fraction(quantity)
            if quantity is None:
                raise HouseholdError("available ingredient quantity must be exact and positive")
        use_first = raw.get("use_first", False)
        if not isinstance(use_first, bool):
            raise HouseholdError("available ingredient use_first must be true or false")
        result.append({"item": " ".join(unicodedata.normalize("NFC", raw["item"]).split()),
                       "quantity": _fraction_json(quantity) if quantity is not None else None,
                       "unit": _normalized_unit(unit) or None, "use_first": use_first})
    return sorted(result, key=lambda item: (not item["use_first"], _identity(item["item"])))


def available_ingredient_matches(recipe, available):
    """Exact loaded ingredient names only; no substitutions or coverage claims."""
    identities = {_identity(item.get("item")) for item in recipe.get("ingredients", [])
                  if isinstance(item, Mapping) and not item.get("optional")}
    return [deepcopy(item) for item in available if _identity(item["item"]) in identities]


def _legacy_scalable(recipe: Mapping[str, Any], index: int, requirement: Mapping[str, Any]) -> bool:
    """Recover only an omitted flag from the same frozen scaled ingredient."""

    if "scalable" in requirement:
        return False
    ingredients = recipe.get("ingredients")
    if not isinstance(ingredients, list) or index >= len(ingredients):
        return False
    ingredient = ingredients[index]
    if not isinstance(ingredient, Mapping) or ingredient.get("scalable") is not True:
        return False
    return (
        _identity(ingredient.get("item")) == _identity(requirement.get("item"))
        and _identity(ingredient.get("item")) is not None
        and _positive_fraction(ingredient.get("quantity")) == _positive_fraction(requirement.get("quantity"))
        and _positive_fraction(ingredient.get("quantity")) is not None
        and _normalized_unit(ingredient.get("unit")) == _normalized_unit(requirement.get("unit"))
        and _normalized_unit(ingredient.get("unit")) != ""
        and ingredient.get("optional", False) is requirement.get("optional", False)
        and ingredient.get("pantry", False) is requirement.get("pantry", False)
    )


def _fraction_json(value: Fraction) -> dict[str, int]:
    return {"numerator": value.numerator, "denominator": value.denominator}


def _read_fraction(value: Any, *, positive: bool = False) -> Fraction:
    if not isinstance(value, Mapping) or set(value) != {"numerator", "denominator"}:
        raise HouseholdError("product plan fraction is invalid")
    numerator = value.get("numerator")
    denominator = value.get("denominator")
    if (
        isinstance(numerator, bool) or not isinstance(numerator, int)
        or isinstance(denominator, bool) or not isinstance(denominator, int)
        or denominator < 1 or (positive and numerator < 1) or (not positive and numerator < 0)
    ):
        raise HouseholdError("product plan fraction is invalid")
    return Fraction(numerator, denominator)


def _stock_pools(available):
    """Group exact amounts by the same food identity and physical unit as requirements."""
    stock = {}
    review = set()
    for item in available:
        if not isinstance(item, Mapping):
            continue
        identity = _aggregation_identity(item.get("item"))
        conversion = _UNITS.get(_normalized_unit(item.get("unit")))
        if identity is None or conversion is None:
            continue
        key = identity, conversion[0]
        if item.get("review_after_cooking"):
            review.add(key)
        elif (quantity := _positive_fraction(item.get("quantity"))) is not None:
            stock[key] = stock.get(key, Fraction()) + quantity * conversion[1]
    return stock, review


def stock_after_preparations(shopping, outcomes, decisions):
    """Debit newly historical preparations once, using the original shopping source positions."""
    available = shopping["available_ingredients"]
    stock, review = _stock_pools(available)
    by_source = {canonical(d["source"]): d for d in decisions}
    used = {}
    for collection in ("dishes", "salads"):
        for index, recipe in enumerate(shopping[collection]):
            slot_id = recipe["preparation_slot_id"]
            if slot_id not in outcomes or outcomes[slot_id] == "not_cooked":
                continue
            for line, raw in enumerate(recipe["shopping_requirements"]):
                source = {"collection": collection, "recipe_index": index, "ingredient_index": line}
                decision = by_source.get(canonical(source), {})
                if decision.get("action") in {"omit", "include"}:
                    continue
                identity = _aggregation_identity(raw.get("item"))
                conversion = _UNITS.get(_normalized_unit(raw.get("unit")))
                if not conversion:
                    review.update(key for key in stock if key[0] == identity)
                    continue
                key = identity, conversion[0]
                if key not in stock:
                    continue
                quantity = _positive_fraction(raw.get("quantity"))
                if (outcomes[slot_id] != "cooked" or not quantity or raw.get("unresolved_reason")
                        or not (raw.get("scalable") is True or _legacy_scalable(recipe, line, raw))
                        or raw.get("optional") and not decision):
                    review.add(key)
                    continue
                amount = quantity * conversion[1]
                if decision.get("action") == "have_quantity":
                    factor = _UNITS[_normalized_unit(decision["unit"])][1]
                    amount = min(amount, read_quantity(decision["quantity"], legacy_float=True) * factor)
                used[key] = used.get(key, Fraction()) + amount

    # Preserve original names, units and priority. Draw down aliases together,
    # without rounding or counting the same amount against each alias.
    result = []
    for row in deepcopy(available):
        conversion = _UNITS.get(_normalized_unit(row.get("unit")))
        quantity = _positive_fraction(row.get("quantity"))
        if conversion and quantity:
            key = _aggregation_identity(row["item"]), conversion[0]
            if key in review:
                row.update(quantity=None, review_after_cooking=True)
            elif used.get(key):
                amount = quantity * conversion[1]
                debit = min(amount, used[key])
                used[key] -= debit
                if debit == amount:
                    continue
                try:
                    row["quantity"] = quantity_json((amount - debit) / conversion[1])
                except ValueError:
                    row.update(quantity=None, review_after_cooking=True)
        result.append(row)
    return result


def menu_requirements(menu: Any, *, maximum: int | None = None, ingredient_decisions: Any = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Aggregate only exact compatible recipe requirements."""

    if not isinstance(menu, Mapping):
        raise HouseholdError("product preparation needs one exact menu")
    aggregated: dict[tuple[str, str], dict[str, Any]] = {}
    unresolved = []
    stock, review = _stock_pools(menu.get("available_ingredients") or [])
    decisions = ingredient_decisions or []
    if not isinstance(decisions, list) or len(decisions) > 512:
        raise HouseholdError("ingredient_decisions must be a bounded list")
    by_position = {}
    for decision in decisions:
        if not isinstance(decision, Mapping) or not set(decision).issubset({"source", "action", "quantity", "unit"}):
            raise HouseholdError("ingredient decision fields are invalid")
        position = decision.get("source")
        if not isinstance(position, Mapping) or set(position) != {"collection", "recipe_index", "ingredient_index"} or position["collection"] not in {"dishes", "salads"} or any(type(position[k]) is not int or position[k] < 0 for k in ("recipe_index", "ingredient_index")):
            raise HouseholdError("ingredient decision requires an exact returned source position")
        key = canonical(position)
        if key in by_position or decision.get("action") not in {"have_all", "have_quantity", "include", "omit"}:
            raise HouseholdError("ingredient decisions must be unique explicit choices")
        if decision["action"] != "have_quantity" and ("quantity" in decision or "unit" in decision):
            raise HouseholdError("only have_quantity accepts a quantity and unit")
        by_position[key] = decision
    used = set()
    for collection in ("dishes", "salads"):
        recipes = menu.get(collection)
        if not isinstance(recipes, list):
            raise HouseholdError("menu recipes are invalid")
        for recipe_index, recipe in enumerate(recipes):
            if not isinstance(recipe, Mapping) or not isinstance(recipe.get("shopping_requirements"), list):
                raise HouseholdError("menu recipe shopping requirements are invalid")
            for ingredient_index, raw in enumerate(recipe["shopping_requirements"]):
                position = {
                    "collection": collection,
                    "recipe_index": recipe_index,
                    "ingredient_index": ingredient_index,
                }
                if not isinstance(raw, Mapping):
                    unresolved.append({**position, "reason": "invalid_requirement"})
                    continue
                item = raw.get("item")
                identity = _identity(item)
                quantity = _positive_fraction(raw.get("quantity"))
                unit = _normalized_unit(raw.get("unit"))
                conversion = _UNITS.get(unit)
                scalable = raw.get("scalable") is True or _legacy_scalable(
                    recipe, ingredient_index, raw
                )
                decision = by_position.get(canonical(position))
                action = decision.get("action") if decision else None
                if decision:
                    used.add(canonical(position))
                # Plain cooking water is a preparation input, not inferred stock.
                # An explicit include still permits a requested water purchase.
                if identity in {'water', 'vann', 'tap water', 'springvann', 'kranvann'} and action != 'include':
                    continue
                if action == "omit" and raw.get("optional") is not True:
                    raise HouseholdError("only an optional ingredient can be omitted")
                if action == "omit" or (action == "have_all" and (quantity is None or conversion is None or identity is None or not scalable)):
                    continue
                reason = None
                if raw.get("unresolved_reason"):
                    reason = str(raw["unresolved_reason"])
                elif not scalable:
                    reason = "non_scalable_quantity_unresolved"
                elif identity is None:
                    reason = "ingredient_identity_unresolved"
                elif quantity is None or conversion is None:
                    reason = "quantity_or_unit_unresolved"
                elif decision is None and (_aggregation_identity(identity), conversion[0]) in review:
                    reason = "stock_review_required_after_cooking"
                if reason is not None:
                    unresolved.append({
                        **position, "item": str(item or "")[:300],
                        "quantity": raw.get("quantity"), "unit": raw.get("unit"), "reason": reason,
                    })
                    continue
                canonical_unit, factor = conversion
                exact_quantity = quantity * factor
                gross_quantity = exact_quantity
                pantry_quantity = Fraction(0)
                if action == "have_all":
                    pantry_quantity = exact_quantity
                    exact_quantity = Fraction(0)
                if action == "have_quantity":
                    available = _positive_fraction(decision.get("quantity"))
                    available_unit = _UNITS.get(_normalized_unit(decision.get("unit")))
                    if available is None or available_unit is None or available_unit[0] != canonical_unit:
                        raise HouseholdError("pantry quantity must have an exact compatible unit")
                    pantry_quantity = min(exact_quantity, available * available_unit[1])
                    exact_quantity -= pantry_quantity
                aggregate_identity = _aggregation_identity(identity)
                key = (aggregate_identity, canonical_unit)
                requirement = aggregated.setdefault(key, {
                    "identity": identity,
                    "item": " ".join(unicodedata.normalize("NFC", str(item)).split()),
                    "unit": canonical_unit,
                    "quantity_fraction": Fraction(0),
                    "gross_fraction": Fraction(0),
                    "pantry_fraction": Fraction(0),
                    "unanswered_fraction": Fraction(0),
                    "sources": [],
                    "product_hints": [],
                })
                if requirement["identity"] != identity:
                    requirement["identity"] = aggregate_identity
                    requirement["item"] = aggregate_identity
                requirement["quantity_fraction"] += exact_quantity
                if decision is None:
                    requirement["unanswered_fraction"] += exact_quantity
                requirement["gross_fraction"] += gross_quantity
                requirement["pantry_fraction"] += pantry_quantity
                requirement["sources"].append(position)
                hint = raw.get("_store_product_hint")
                if isinstance(hint, Mapping) and not any(
                    canonical(existing) == canonical(hint)
                    for existing in requirement["product_hints"]
                ):
                    requirement["product_hints"].append(deepcopy(dict(hint)))
    requirements = []
    for (aggregate_identity, unit), value in sorted(aggregated.items(), key=lambda pair: (pair[0][0].encode("utf-8"), pair[0][1])):
        # Source decisions bind only their positions. Count previously declared
        # stock once, against unanswered needs with the same physical unit.
        supplied = stock.get((aggregate_identity, unit))
        if supplied:
            remaining_stock = max(Fraction(0), supplied - value["pantry_fraction"])
            used_stock = min(value["unanswered_fraction"], remaining_stock)
            value["quantity_fraction"] -= used_stock
            value["pantry_fraction"] += used_stock
        if value["quantity_fraction"] == 0:
            continue
        requirement_id = "req:" + hashlib.sha256(canonical({"identity": aggregate_identity, "unit": unit}).encode()).hexdigest()[:24]
        requirements.append({
            "requirement_id": requirement_id,
            "identity": value["identity"],
            "item": value["item"],
            "search": value["item"],
            "quantity": _fraction_json(value["quantity_fraction"]),
            "gross_quantity": _fraction_json(value["gross_fraction"]),
            "confirmed_pantry_quantity": _fraction_json(value["pantry_fraction"]),
            "unit": unit,
            "sources": value["sources"],
            **({"product_hints": value["product_hints"]} if value["product_hints"] else {}),
        })
    if set(by_position) != used:
        raise HouseholdError("ingredient decision does not name a source in this exact menu")
    if maximum is not None and len(requirements) + len(unresolved) > maximum:
        raise HouseholdError(f"product preparation supports at most {maximum} menu requirements")
    return requirements, unresolved


def normalize_approvals(value: Any, requirement_ids: set[str]) -> dict[str, dict[str, Any]]:
    if value is None:
        return {}
    if not isinstance(value, list) or len(value) > len(requirement_ids):
        raise HouseholdError("candidate_approvals must be a bounded list")
    approvals = {}
    for raw in value:
        if not isinstance(raw, Mapping) or set(raw).difference({
            "requirement_id", "candidate_refs", "max_excess", "search_query",
            "package_count", "quantity_basis", "semantic_authorization", "shared_package",
            "selection_reason",
        }):
            raise HouseholdError("candidate approval has unknown fields")
        requirement_id = raw.get("requirement_id")
        refs = raw.get("candidate_refs")
        if requirement_id not in requirement_ids:
            raise HouseholdError("candidate approval requirement_id is not in this menu")
        if requirement_id in approvals:
            raise HouseholdError("candidate approval requirement_id is duplicated")
        if (
            not isinstance(refs, list) or not 1 <= len(refs) <= MAX_CANDIDATES_PER_REQUIREMENT
            or any(not _valid_product_ref(ref) for ref in refs)
            or len(set(refs)) != len(refs)
        ):
            raise HouseholdError("candidate approval needs one to five exact product refs")
        approval: dict[str, Any] = {
            "requirement_id": requirement_id,
            "candidate_refs": sorted(refs, key=_ref_sort_key),
            "source": "selected_exact_candidate_scope",
        }
        if raw.get("search_query") is not None:
            query = raw["search_query"]
            if not isinstance(query, str) or not 1 <= len(query.strip()) <= 150:
                raise HouseholdError("search_query must be a short ingredient search")
            approval["search_query"] = query.strip()
        if raw.get("selection_reason") is not None:
            reason = raw["selection_reason"]
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 600:
                raise HouseholdError("selection_reason must be a bounded explanation")
            approval["selection_reason"] = reason.strip()
        if raw.get("shared_package") is not None and any(
            field in raw for field in ("package_count", "quantity_basis", "max_excess")
        ):
            raise HouseholdError(
                "With shared_package, put package_count and quantity_basis only inside shared_package; "
                "remove top-level package_count, quantity_basis and max_excess from every member approval"
            )
        if "package_count" in raw or "quantity_basis" in raw:
            count, basis = raw.get("package_count"), raw.get("quantity_basis")
            if len(refs) != 1 or type(count) is not int or not 1 <= count <= MAX_PACKAGES_PER_REQUIREMENT or not isinstance(basis, str) or not 1 <= len(basis.strip()) <= 600:
                raise HouseholdError("practical package choice needs one exact candidate, bounded package_count and quantity_basis")
            approval.update(package_count=count, quantity_basis=basis.strip())
        if raw.get("max_excess") is not None:
            maximum = _read_fraction(raw["max_excess"])
            if maximum > 100:
                raise HouseholdError("candidate approval max_excess is too large")
            approval["max_excess"] = _fraction_json(maximum)
        if raw.get("semantic_authorization") is not None:
            authority = raw["semantic_authorization"]
            if (
                not isinstance(authority, Mapping)
                or set(authority) != {"candidate_ref", "authorized_by", "reason"}
                or authority.get("authorized_by") != "current_user"
                or authority.get("candidate_ref") not in refs
                or not isinstance(authority.get("reason"), str)
                or not 1 <= len(authority["reason"].strip()) <= 600
            ):
                raise HouseholdError(
                    "semantic_authorization needs one selected candidate_ref, authorized_by=current_user and a bounded reason"
                )
            approval["semantic_authorization"] = {
                "candidate_ref": authority["candidate_ref"],
                "authorized_by": "current_user",
                "reason": authority["reason"].strip(),
            }
        if raw.get("shared_package") is not None:
            shared = raw["shared_package"]
            if (
                not isinstance(shared, Mapping)
                or set(shared).difference({"requirement_ids", "package_count", "quantity_basis", "authorized_by"})
                or not {"requirement_ids", "package_count", "quantity_basis"}.issubset(shared)
                or shared.get("authorized_by") not in (None, "agent", "current_user")
                or not isinstance(shared.get("requirement_ids"), list)
                or not 2 <= len(shared["requirement_ids"]) <= len(requirement_ids)
                or any(member not in requirement_ids for member in shared["requirement_ids"])
                or len(set(shared["requirement_ids"])) != len(shared["requirement_ids"])
                or requirement_id not in shared["requirement_ids"]
                or len(refs) != 1
                or type(shared.get("package_count")) is not int
                or not 1 <= shared["package_count"] <= MAX_PACKAGES_PER_REQUIREMENT
                or not isinstance(shared.get("quantity_basis"), str)
                or not 1 <= len(shared["quantity_basis"].strip()) <= 600
            ):
                raise HouseholdError(
                    "shared_package needs every exact requirement_id, one candidate, package_count and quantity_basis"
                )
            approval["shared_package"] = {
                "requirement_ids": sorted(shared["requirement_ids"]),
                "package_count": shared["package_count"],
                "quantity_basis": shared["quantity_basis"].strip(),
                **({"authorized_by": shared["authorized_by"]} if "authorized_by" in shared else {}),
            }
            # Reuse the established practical-package path, but the allocation
            # is validated and counted atomically below across every member.
            approval["package_count"] = shared["package_count"]
            approval["quantity_basis"] = shared["quantity_basis"].strip()
        approvals[requirement_id] = approval
    shared_members: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for approval in approvals.values():
        shared = approval.get("shared_package")
        if isinstance(shared, Mapping):
            shared_members.setdefault(tuple(shared["requirement_ids"]), []).append(approval)
    for members, group in shared_members.items():
        if len(group) != len(members) or {approval["requirement_id"] for approval in group} != set(members):
            raise HouseholdError("shared_package must be repeated unchanged by every member requirement")
        if len({canonical(approval["shared_package"]) for approval in group}) != 1:
            raise HouseholdError("shared_package member selections differ")
        if len({canonical(approval["candidate_refs"]) for approval in group}) != 1:
            raise HouseholdError("shared_package members must select the same exact candidate")
    return approvals


def _normalize_hard_product_constraints(value: Any) -> dict[str, list[str]]:
    if value is None:
        return {}
    if not isinstance(value, Mapping) or set(value).difference({
        "allergies_or_sensitivities", "avoid",
    }):
        raise HouseholdError("hard product constraints are invalid")
    normalized = {}
    for key in ("allergies_or_sensitivities", "avoid"):
        rules = value.get(key, [])
        if not isinstance(rules, list) or len(rules) > 50:
            raise HouseholdError("hard product constraints are invalid")
        cleaned = []
        for rule in rules:
            if not isinstance(rule, str):
                raise HouseholdError("hard product constraints are invalid")
            text = " ".join(unicodedata.normalize("NFC", rule).split())
            if not text or len(text.encode("utf-8")) > 300:
                raise HouseholdError("hard product constraints are invalid")
            cleaned.append(text)
        if cleaned:
            normalized[key] = sorted(set(cleaned), key=lambda item: item.encode("utf-8"))
    return normalized


def _option_costs(product: Mapping[str, Any], maximum: int) -> list[dict[str, Any] | None]:
    maximum = min(maximum, product.get("package_limit", {}).get("count", maximum))
    options = product.get("purchase_options")
    if not isinstance(options, list) or not options:
        raise HouseholdError("candidate has no purchase options")
    bundles = []
    for index, option in enumerate(options):
        if not isinstance(option, Mapping):
            raise HouseholdError("candidate purchase option is invalid")
        packages = option.get("package_count")
        fields = (option.get("merchandise_ore"), option.get("mandatory_deposit_ore"), option.get("total_payable_ore"))
        if (
            option.get("price_kind") != "exact" or option.get("eligibility") != "confirmed"
            or isinstance(packages, bool) or not isinstance(packages, int) or not 1 <= packages <= 20
            or any(isinstance(amount, bool) or not isinstance(amount, int) or amount < 0 for amount in fields)
            or fields[0] + fields[1] != fields[2]
        ):
            raise HouseholdError("candidate has an inexact or ineligible purchase option")
        bundles.append({
            "option_index": index,
            "package_count": packages,
            "merchandise_ore": fields[0],
            "mandatory_deposit_ore": fields[1],
            "total_payable_ore": fields[2],
            "offer_kind": str(option.get("offer_kind") or "regular"),
        })
    costs: list[dict[str, Any] | None] = [None] * (maximum + 1)
    costs[0] = {"merchandise_ore": 0, "mandatory_deposit_ore": 0, "total_payable_ore": 0, "bundles": []}
    promotion_limit = max(
        (
            bundle["package_count"] for bundle in bundles
            if bundle["offer_kind"] != "regular"
        ),
        default=None,
    )
    for count in range(maximum + 1):
        current = costs[count]
        if current is None:
            continue
        for bundle in bundles:
            if bundle["offer_kind"] != "regular" and any(
                existing["option_index"] == bundle["option_index"]
                for existing in current["bundles"]
            ):
                continue
            target = count + bundle["package_count"]
            if target > maximum or (
                promotion_limit is not None and target > promotion_limit
            ):
                continue
            candidate = {
                "merchandise_ore": current["merchandise_ore"] + bundle["merchandise_ore"],
                "mandatory_deposit_ore": current["mandatory_deposit_ore"] + bundle["mandatory_deposit_ore"],
                "total_payable_ore": current["total_payable_ore"] + bundle["total_payable_ore"],
                "bundles": [*current["bundles"], {
                    "option_index": bundle["option_index"],
                    "package_count": bundle["package_count"],
                    "offer_kind": bundle["offer_kind"],
                }],
            }
            rank = (
                candidate["total_payable_ore"], canonical(candidate["bundles"]),
            )
            previous = costs[target]
            previous_rank = None if previous is None else (
                previous["total_payable_ore"], canonical(previous["bundles"]),
            )
            if previous_rank is None or rank < previous_rank:
                costs[target] = candidate
    return costs


def _package_quantity(package, unit):
    if not isinstance(package, Mapping):
        return None
    if package.get("unit") == unit:
        try:
            return _read_fraction(package.get("quantity"), positive=True)
        except HouseholdError:
            return None
    if unit == "count" and type(package.get("contained_count")) is int and package["contained_count"] > 0:
        return Fraction(package["contained_count"])
    return None


def _select_requirement(
    requirement: Mapping[str, Any], observation: Mapping[str, Any], approval: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, str | None, int]:
    products = observation.get("products")
    if not isinstance(products, list):
        return None, "provider_search_invalid", 0
    by_ref = {
        product.get("product_ref"): product
        for product in products
        if isinstance(product, Mapping) and _valid_product_ref(product.get("product_ref"))
    }
    approved_refs = approval["candidate_refs"]
    missing = [ref for ref in approved_refs if ref not in by_ref]
    if missing:
        return None, "approved_candidate_scope_changed", 0
    approved = [by_ref[ref] for ref in approved_refs]
    required = _read_fraction(requirement["quantity"], positive=True)
    candidates = []
    for product in approved:
        if product.get("availability") != "available":
            return None, "candidate_availability_unresolved", 0
        package = product.get("package")
        package_quantity = _package_quantity(package, requirement["unit"])
        if re.search(r'\b(?:drained|avrent)\b', requirement['item'], re.I):
            package_quantity = None  # Retail net mass is not edible drained mass.
        if package_quantity is None:
            return None, "candidate_package_incompatible", 0
        options = product.get("purchase_options")
        if not isinstance(options, list) or not options:
            return None, "candidate_price_unresolved", 0
        if any(
            not isinstance(option, Mapping)
            or option.get("price_kind") != "exact"
            or option.get("eligibility") != "confirmed"
            or option.get("total_payable_ore") is None
            for option in options
        ):
            return None, "candidate_price_or_eligibility_unresolved", 0
        candidates.append((product, package_quantity))
    if not candidates:
        return None, "candidate_scope_empty", 0
    maximum_bundle = max(
        option["package_count"]
        for product, _quantity in candidates
        for option in product["purchase_options"]
    )
    minimum_quantity = min(quantity for _product, quantity in candidates)
    maximum_packages = math.ceil(required / minimum_quantity) + maximum_bundle - 1
    if maximum_packages > MAX_PACKAGES_PER_REQUIREMENT:
        return None, "package_limit_exceeded", len(candidates)
    costs = [
        _option_costs(product, maximum_packages)
        for product, _quantity in candidates
    ]
    maximum_excess = _read_fraction(approval["max_excess"]) if approval.get("max_excess") is not None else None
    work = 0
    best: tuple[Any, dict[str, Any]] | None = None

    def visit(index: int, quantities: list[int], covered: Fraction, merchandise: int, deposit: int, payable: int, bundles: list[Any]) -> bool:
        nonlocal work, best
        if index == len(candidates):
            work += 1
            if work > MAX_COMBINATIONS:
                return False
            if covered < required:
                return True
            excess = (covered - required) / required
            if maximum_excess is not None and excess > maximum_excess:
                return True
            selected_products = [
                {
                    "product_ref": candidates[position][0]["product_ref"],
                    "name": candidates[position][0]["name"],
                    "dietary_assessments": deepcopy(candidates[position][0].get("dietary_findings", [])),
                    "quantity": count,
                    "purchase_options": bundles[position],
                    "merchandise_ore": sum(
                        candidates[position][0]["purchase_options"][bundle["option_index"]]["merchandise_ore"]
                        for bundle in bundles[position]
                    ),
                    "mandatory_deposit_ore": sum(
                        candidates[position][0]["purchase_options"][bundle["option_index"]]["mandatory_deposit_ore"]
                        for bundle in bundles[position]
                    ),
                    "total_payable_ore": sum(
                        candidates[position][0]["purchase_options"][bundle["option_index"]]["total_payable_ore"]
                        for bundle in bundles[position]
                    ),
                }
                for position, count in enumerate(quantities) if count
            ]
            package_count = sum(quantities)
            stable_refs = [[item["product_ref"], item["quantity"]] for item in selected_products]
            selection = {
                "products": selected_products,
                "coverage": _fraction_json(covered),
                "required": _fraction_json(required),
                "unit": requirement["unit"],
                "excess_score": _fraction_json(excess),
                "package_count": package_count,
                "merchandise_ore": merchandise,
                "mandatory_deposit_ore": deposit,
                "total_payable_ore": payable,
                "tie_break": stable_refs,
            }
            dietary_rank = sum(10 if f['condition'] in {'preference_deviation', 'sensitivity_conflict'} else 1 if f['condition'] == 'unknown' else 0 for product in selected_products for f in product.get('dietary_assessments', []))
            rank = (dietary_rank, payable, excess, package_count, canonical(stable_refs))
            if best is None or rank < best[0]:
                best = (rank, selection)
            return True
        product, package_quantity = candidates[index]
        for count, cost in enumerate(costs[index]):
            if cost is None:
                continue
            if not visit(
                index + 1, [*quantities, count], covered + package_quantity * count,
                merchandise + cost["merchandise_ore"], deposit + cost["mandatory_deposit_ore"],
                payable + cost["total_payable_ore"], [*bundles, cost["bundles"]],
            ):
                return False
        return True

    if not visit(0, [], Fraction(0), 0, 0, 0, []):
        return None, "combination_work_limit_exceeded", len(candidates)
    if best is None:
        return None, "quantity_or_excess_limit_unmet", len(candidates)
    return best[1], None, len(candidates)


def _canonical_observation(value: Mapping[str, Any]) -> dict[str, Any]:
    # Provider order is useful relevance evidence for the caller. Canonical
    # ordering belongs at the digest boundary, not in the returned observation.
    return deepcopy(dict(value))


def _without_presentation(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _without_presentation(child)
            for key, child in value.items()
            if key not in {"product_plan_digest", "observed_at", "display", "display_ore_per_unit", "provider_failure"}
        }
    if isinstance(value, list):
        return [_without_presentation(child) for child in value]
    return value


def product_plan_digest(value: Mapping[str, Any]) -> str:
    authoritative = deepcopy(dict(value))
    requirements = authoritative.get("requirements")
    if isinstance(requirements, list):
        for requirement in requirements:
            if isinstance(requirement, dict) and requirement.get("status") == "selected":
                # Bind the chosen candidate's observed facts, but not unrelated
                # ranked results whose membership can change between searches.
                selected_refs = {
                    product.get("product_ref")
                    for product in requirement.get("selection", {}).get("products", [])
                    if isinstance(product, Mapping)
                }
                observation = requirement.get("observation")
                if isinstance(observation, dict):
                    selected = [
                        product for product in observation.get("products", [])
                        if isinstance(product, Mapping) and product.get("product_ref") in selected_refs
                    ]
                    scope = observation.get("scope") or {}
                    requirement["observation"] = {"products": sorted(
                        selected, key=lambda product: _ref_sort_key(product["product_ref"])
                    )}
                    # Personalized order is part of the reviewed search mode;
                    # changing unrelated result membership still need not block.
                    if scope.get("semantics") == "bounded_personalized":
                        requirement["observation"]["scope"] = {
                            key: deepcopy(scope[key]) for key in ("semantics", "sort_label") if key in scope}
                requirement.pop("eligible_candidate_count", None)
                requirement.pop("dietary_assessments", None)
    return hashlib.sha256(canonical(_without_presentation(authoritative)).encode()).hexdigest()


def partial_product_plan_digest(value: Mapping[str, Any]) -> str | None:
    """Bind only selected lines so unrelated unresolved search churn cannot block them."""
    if value.get("budget_status") == "exceeded":
        return None
    selected = []
    for requirement in value.get("requirements", []):
        if not isinstance(requirement, Mapping) or requirement.get("status") != "selected":
            continue
        selected.append({
            key: deepcopy(requirement[key])
            for key in (
                "requirement_id", "identity", "item", "quantity", "unit",
                "candidate_approval", "selection",
            ) if key in requirement
        })
    if not selected:
        return None
    payload = {
        key: deepcopy(value.get(key))
        for key in (
            "product_plan_version", "provider", "binding", "hard_product_constraints",
            "ingredient_decisions", "budget_ore", "price_mode",
        )
    }
    payload["selected_requirements"] = selected
    return hashlib.sha256(canonical(_without_presentation(payload)).encode()).hexdigest()


def _estimated_single_product(requirement, observation, approval):
    """Quantity-ready explicit selection with an honestly non-final price."""
    refs = approval["candidate_refs"]
    if len(refs) != 1:
        return None
    matches = [p for p in observation.get("products", []) if p.get("product_ref") == refs[0]]
    if len(matches) != 1:
        return None
    product = matches[0]
    package = product.get("package")
    options = product.get("purchase_options", [])
    size = _package_quantity(package, requirement["unit"])
    if product.get("availability") != "available" or size is None or len(options) != 1:
        return None
    option = options[0]
    price_kind = option.get("price_kind")
    amount = option.get("merchandise_ore") if price_kind == "exact" else option.get("estimated_merchandise_ore")
    if price_kind not in {"exact", "estimate"} or option.get("eligibility") != "confirmed" or option.get("offer_kind") != "regular" or option.get("package_count") != 1 or type(amount) is not int or amount < 0:
        return None
    needed = _read_fraction(requirement["quantity"], positive=True)
    count = math.ceil(needed / size)
    if not 1 <= count <= min(MAX_PACKAGES_PER_REQUIREMENT, product.get("package_limit", {}).get("count", MAX_PACKAGES_PER_REQUIREMENT)):
        return None
    excess = (count * size - needed) / needed
    quantity_kind = package.get("quantity_kind")
    variable = quantity_kind in {"minimum", "expected"}
    if variable and approval.get("max_excess") is not None:
        return None
    if approval.get("max_excess") is not None and excess > _read_fraction(approval["max_excess"]):
        return None
    merchandise = count * amount
    observed_quantity = _fraction_json(count * size)
    return {"products": [{"product_ref": refs[0], "name": product["name"], "quantity": count,
                          "dietary_assessments": deepcopy(product.get("dietary_findings", [])),
                          "purchase_options": [{
                              "option_index": 0, "package_count": count,
                              "offer_kind": "regular", "price_kind": price_kind,
                          }],
                          "merchandise_ore": merchandise,
                          "price_status": "estimate" if price_kind == "estimate" else "exact",
                          "mandatory_deposit_ore": None, "total_payable_ore": None}],
            "coverage": None if variable else observed_quantity,
            **({"expected_coverage": observed_quantity} if quantity_kind == "expected" else {}),
            **({"minimum_coverage": observed_quantity} if quantity_kind == "minimum" else {}),
            "required": _fraction_json(needed),
            "unit": requirement["unit"], "excess_score": None if variable else _fraction_json(excess), "package_count": count,
            "coverage_status": ("variable_weight_" + package["quantity_kind"]) if variable else "exact",
            "quantity_basis": ("declared_" + package["quantity_kind"] + "_package_weight") if variable else "fixed_package",
            "observed_package": deepcopy(package),
            "merchandise_ore": merchandise, "mandatory_deposit_ore": None, "total_payable_ore": None}


def _estimated_product_scope(requirement, observation, approval):
    """Compare regular covering packs in an explicitly approved estimate scope.

    Every candidate must have observable capacity, availability and a regular
    merchandise price. Unknown deposits remain unknown; no payable-price or
    globally cheapest claim follows from this comparison.
    """
    choices = []
    for reference in approval["candidate_refs"]:
        selection = _estimated_single_product(requirement, observation,
                                              {**approval, "candidate_refs": [reference]})
        if selection is None:
            return None
        findings = selection["products"][0].get("dietary_assessments", [])
        dietary_rank = sum(10 if f["condition"] in {"preference_deviation", "sensitivity_conflict"}
                           else 1 if f["condition"] == "unknown" else 0 for f in findings)
        excess = selection["excess_score"]
        choices.append(((dietary_rank, selection["merchandise_ore"],
                         excess is None,
                         _read_fraction(excess) if excess is not None else Fraction(0),
                         selection["package_count"], canonical(reference)), selection))
    return min(choices, key=lambda item: item[0])[1] if choices else None


def _practical_packages(requirement, observation, approval, price_mode):
    """Select observed whole packages without claiming a physical conversion."""
    refs = approval['candidate_refs']
    if 'package_count' not in approval or len(refs) != 1:
        return None
    products = [p for p in observation['products'] if p['product_ref'] == refs[0]]
    if len(products) != 1:
        return None
    product = products[0]
    count = approval['package_count']
    package = product.get('package')
    if (product.get('availability') != 'available'
            or count > product.get('package_limit', {}).get('count', MAX_PACKAGES_PER_REQUIREMENT)):
        return None
    size = _package_quantity(package, requirement['unit'])
    required = _read_fraction(requirement['quantity'], positive=True)
    measured = size is not None and not re.search(r'\b(?:drained|avrent)\b', requirement.get('item', ''), re.I)
    coverage = count * size if measured and 'shared_package' not in approval else None
    if 'max_excess' in approval and (coverage is None or package.get('quantity_kind') in {'minimum', 'expected'}
            or (coverage - required) / required > _read_fraction(approval['max_excess'])):
        return None
    if size is not None and count * size < required:
        return None  # Even the full observed package cannot cover this amount.
    options = product.get('purchase_options', [])
    if not options:
        return None
    try:
        cost = _option_costs(product, count)[count]
    except HouseholdError:
        cost = None
    if cost is None and price_mode == 'estimate' and len(options) == 1:
        option = options[0]
        price_kind = option.get('price_kind')
        amount = option.get('merchandise_ore') if price_kind == 'exact' else option.get('estimated_merchandise_ore')
        if (price_kind in {'exact', 'estimate'} and option.get('eligibility') == 'confirmed'
                and option.get('offer_kind') == 'regular' and option.get('package_count') == 1
                and type(amount) is int and amount >= 0
                and option.get('mandatory_deposit_ore') is None):
            cost = {'merchandise_ore': count * amount,
                    'mandatory_deposit_ore': None, 'total_payable_ore': None,
                    'bundles': [{'option_index': 0, 'package_count': count,
                                 'offer_kind': 'regular', 'price_kind': price_kind}],
                    'price_status': price_kind}
    if cost is None:
        return None
    amounts = {k: cost[k] for k in ('merchandise_ore', 'mandatory_deposit_ore', 'total_payable_ore')}
    warnings = []
    if size is not None and 'shared_package' not in approval:
        needed = _read_fraction(requirement['quantity'], positive=True)
        minimum_count = math.ceil(needed / size)
        if count > minimum_count:
            warnings.append({'reason': 'extra_packages', 'minimum_covering_packages': minimum_count,
                'selected_packages': count,
                'next': 'Explain the additional package need or select the minimum covering count; the ingredient need is unchanged.'})
    return {'products': [{'product_ref': refs[0], 'name': product['name'], 'quantity': count,
                         'dietary_assessments': deepcopy(product.get('dietary_findings', [])),
                         'purchase_options': cost['bundles'],
                         **({'price_status': cost['price_status']} if 'price_status' in cost else {}),
                         **amounts}],
            'coverage_status': 'practical_estimate', 'quantity_basis': approval['quantity_basis'],
            'observed_package': deepcopy(package),
            'observed_package_description': product.get('display', {}).get('package'),
            'coverage': _fraction_json(coverage) if coverage is not None else None,
            'required': deepcopy(requirement['quantity']), 'unit': requirement['unit'],
            'excess_score': None, 'package_count': count,
            **({'quantity_warnings': warnings} if warnings else {}), **amounts}


def _candidate_diagnostics(requirement, observation, approval):
    """Explain observed size/unit/price blockers without inventing conversions."""
    result = []
    for product in observation["products"]:
        if product["product_ref"] not in approval["candidate_refs"]:
            continue
        package = product.get("package")
        detail = {"product_ref": product["product_ref"], "required_unit": requirement["unit"]}
        if not isinstance(package, Mapping) or (package.get("unit") == requirement["unit"]
                                               and _package_quantity(package, requirement["unit"]) is None):
            detail["reason"] = "package_size_unresolved"
        elif _package_quantity(package, requirement["unit"]) is None:
            detail.update(reason="unit_conversion_required", observed_unit=package.get("unit"))
        elif (product.get("package_limit") and math.ceil(_read_fraction(requirement["quantity"], positive=True)
                / _package_quantity(package, requirement["unit"])) > product["package_limit"]["count"]):
            detail.update(reason="package_limit_exceeded", package_limit=deepcopy(product["package_limit"]))
        elif any(option.get("price_kind") == "exact" and option.get("eligibility") == "confirmed"
                 and option.get("mandatory_deposit_ore") is None
                 for option in product.get("purchase_options", [])):
            detail["reason"] = "deposit_unobserved"
        else:
            continue
        result.append(detail)
    return result


def selected_measured_requirements(requirements, ids):
    wanted = set(ids)
    rows = [row for row in requirements if row["requirement_id"] in wanted]
    if not rows or len(rows) != len(ids):
        raise HouseholdError("select only distinct current measured shopping-list ingredient IDs")
    return rows


def build_product_plan(
    *, provider: str, binding: Mapping[str, Any], menu: Mapping[str, Any],
    observations: Mapping[str, Mapping[str, Any]], candidate_approvals: Any,
    hard_product_constraints: Any = None,
    dietary_profile: Any = None,
    ingredient_decisions: Any = None,
    budget_ore: int | None = None,
    price_mode: str = "exact",
    deadline: float | None = None,
    selected_refs: Mapping[str, list[Any]] | None = None,
    selected_requirement_ids: list[str] | None = None,
) -> dict[str, Any]:
    if price_mode not in {"exact", "estimate"}:
        raise HouseholdError("price_mode must be exact or estimate")
    if budget_ore is not None and (type(budget_ore) is not int or not 1 <= budget_ore <= 100_000_000):
        raise HouseholdError("product budget_ore must be a positive integer")
    requirements, structural_unresolved = menu_requirements(menu, ingredient_decisions=ingredient_decisions)
    if selected_requirement_ids is not None:
        requirements = selected_measured_requirements(requirements, selected_requirement_ids)
        # Structural issues have no measured ID and cannot be part of this explicit purchase.
        structural_unresolved = []
    approvals = normalize_approvals(candidate_approvals, {item["requirement_id"] for item in requirements})
    hard_constraints = _normalize_hard_product_constraints(hard_product_constraints)
    ref_owners: dict[str | int, set[str]] = {}
    for requirement_id, approval in approvals.items():
        for reference in approval["candidate_refs"]:
            ref_owners.setdefault(reference, set()).add(requirement_id)
    reused_refs = {
        reference for reference, owners in ref_owners.items() if len(owners) > 1
    }
    shared_groups: dict[tuple[str, ...], dict[str, Any]] = {}
    for approval in approvals.values():
        shared = approval.get("shared_package")
        if not isinstance(shared, Mapping):
            continue
        members = tuple(shared["requirement_ids"])
        shared_groups[members] = deepcopy(dict(shared))
    planned = []
    unresolved = deepcopy(structural_unresolved)
    for requirement in requirements:
        requirement_id = requirement["requirement_id"]
        observation = observations.get(requirement_id)
        item = deepcopy(requirement)
        if requirement_id in approvals:
            item["candidate_approval"] = deepcopy(approvals[requirement_id])
        if not isinstance(observation, Mapping) or observation.get("unavailable_reason"):
            reason = observation["unavailable_reason"] if isinstance(observation, Mapping) else "provider_search_unavailable"
            unresolved.append({"requirement_id": requirement_id, "item": requirement["item"], "reason": reason})
            diagnostic = normalize_provider_failure(observation.get("provider_failure")) if isinstance(observation, Mapping) else None
            if diagnostic:
                unresolved[-1]["provider_failure"] = diagnostic
            item["status"] = "needs_input"
            planned.append(item)
            continue
        approval = approvals.get(requirement_id)
        safe_observation = deepcopy(dict(observation))
        for product in safe_observation.get("products", []):
            product["candidate_approval"] = {
                "requirement_id": requirement_id,
                "candidate_refs": [product["product_ref"]],
                "search_query": product["name"][:150],
            }
        item["observation"] = _canonical_observation(safe_observation)
        if deadline is not None and time.monotonic() >= deadline:
            unresolved.append({"requirement_id": requirement_id, "item": requirement["item"], "reason": "product_planning_deadline"})
            item["status"] = "needs_input"
            planned.append(item)
            continue
        if approval is None:
            from dietary_assessment import assess
            choices = []
            hints = {str(h.get("product_ref")) for h in requirement.get("product_hints", []) if h.get("provider") == provider}
            for product in safe_observation["products"]:
                if (product.get("availability") != "available" or nonfood_candidate(product)
                        or any(f["blocked"] for f in assess(dietary_profile or {"diet": hard_constraints}, product))):
                    continue
                size = _package_quantity(product.get("package"), requirement["unit"])
                if size is None:
                    continue
                count = math.ceil(_read_fraction(requirement["quantity"]) / size)
                if not 1 <= count <= MAX_PACKAGES_PER_REQUIREMENT:
                    continue
                choice = product["candidate_approval"]
                selection = _practical_packages(requirement, safe_observation,
                    {**choice, "package_count": count, "quantity_basis": "observed covering package"}, price_mode)
                if selection:
                    choices.append((str(product["product_ref"]) not in hints, selection["merchandise_ore"],
                        str(product["product_ref"]), choice))
            if choices:
                _, _, _, proposal = min(choices, key=lambda candidate: candidate[:3])
                item["suggested_candidate_approval"] = {**proposal, "search_query": safe_observation["query"]}
            unresolved.append({"requirement_id": requirement_id, "item": requirement["item"], "reason": "exact_candidate_scope_needs_selection"})
            item["status"] = "needs_input"
            planned.append(item)
            continue
        item["candidate_approval"] = deepcopy(approval)
        from dietary_assessment import assess
        product_findings = {p['product_ref']: assess(dietary_profile or {'diet': hard_constraints}, p) for p in safe_observation['products']}
        item['dietary_assessments'] = [f for values in product_findings.values() for f in values]
        filtered = deepcopy(approval)
        nonfood = {p['product_ref'] for p in safe_observation['products'] if nonfood_candidate(p)}
        choice_refs = selected_refs.get(requirement_id, approval['candidate_refs']) if selected_refs is not None else approval['candidate_refs']
        filtered['candidate_refs'] = [ref for ref in choice_refs if ref not in nonfood and not any(f['blocked'] for f in product_findings.get(ref, []))]
        evaluated_observation = deepcopy(safe_observation)
        for product in evaluated_observation['products']:
            product['dietary_findings'] = product_findings[product['product_ref']]
        selection, reason, eligible_count = _select_requirement(requirement, evaluated_observation, filtered)
        if not filtered['candidate_refs']:
            reason = ('candidate_nonfood_product' if set(approval['candidate_refs']) <= nonfood
                      else 'dietary_conflict_no_compatible_candidate')

        if reason == "candidate_price_or_eligibility_unresolved" and price_mode == "estimate":
            estimated = _estimated_product_scope(requirement, evaluated_observation, filtered)
            if estimated is not None:
                selection, reason, eligible_count = estimated, None, len(filtered["candidate_refs"])
        if 'package_count' in filtered and filtered['candidate_refs']:
            practical = _practical_packages(requirement, evaluated_observation, filtered, price_mode)
            selection, reason, eligible_count = (practical, None, 1) if practical is not None else (None, 'practical_package_choice_unavailable', 0)
        item["eligible_candidate_count"] = eligible_count
        if reason is not None:
            problem = {"requirement_id": requirement_id, "item": requirement["item"], "reason": reason}
            diagnostics = _candidate_diagnostics(requirement, evaluated_observation, filtered)
            if diagnostics:
                problem["candidate_diagnostics"] = diagnostics
                convertible = next((row for row in diagnostics
                                    if row.get('reason') == 'unit_conversion_required'
                                    and any(product['product_ref'] == row['product_ref']
                                            and product.get('availability') == 'available'
                                            and product.get('purchase_options')
                                            for product in evaluated_observation['products'])), None)
                if convertible and 'package_count' not in approval:
                    problem['repair'] = {
                        'kind': 'practical_package_estimate',
                        'candidate_ref': convertible['product_ref'],
                        'fields': ['package_count', 'quantity_basis'],
                        'note': ('Choose observed whole packs and state the culinary estimate; coverage remains an estimate. '
                                 'Use price_mode=estimate if only an estimated product price is observed.')}
            unresolved.append(problem)
            item["status"] = "needs_input"
        else:
            item["status"] = "selected"
            item["selection"] = selection
            selection["surplus_quantity"] = None if selection["coverage"] is None else _fraction_json(_read_fraction(selection["coverage"]) - _read_fraction(selection["required"]))
            if (selection["coverage"] is not None
                    and _read_fraction(selection["coverage"]) > 2 * _read_fraction(selection["required"])):
                selection.setdefault("quantity_warnings", []).append({"reason": "oversized_package",
                    "required": deepcopy(selection["required"]), "coverage": deepcopy(selection["coverage"]),
                    "unit": selection["unit"],
                    "next": "Review smaller suitable packs or explain how the surplus will be used; the required quantity is not increased."})
        planned.append(item)
    planned_by_id = {item.get("requirement_id"): item for item in planned}
    allocated_refs: set[str | int] = set()
    for members, shared in shared_groups.items():
        rows = [planned_by_id.get(member) for member in members]
        selections = [row.get("selection") if isinstance(row, Mapping) else None for row in rows]
        reference = approvals[members[0]]["candidate_refs"][0]
        valid_group = all(
            isinstance(row, Mapping)
            and row.get("status") == "selected"
            and isinstance(selection, Mapping)
            and len(selection.get("products", [])) == 1
            and selection["products"][0].get("product_ref") == reference
            and selection["products"][0].get("quantity") == shared["package_count"]
            for row, selection in zip(rows, selections)
        )
        valid_group = valid_group and ref_owners.get(reference) == set(members)
        if valid_group:
            selected_products = [selection["products"][0] for selection in selections]
            comparable_products = [
                {key: value for key, value in product.items() if key != "dietary_assessments"}
                for product in selected_products
            ]
            valid_group = len({canonical(product) for product in comparable_products}) == 1
        if valid_group:
            valid_group = len({
                canonical(selection.get("observed_package"))
                for selection in selections
            }) == 1
        # When the package exposes the same physical dimension as every need,
        # the declared shared count must cover their sum. Other dimensions rely
        # on the user's explicit bounded culinary quantity_basis, just like the
        # existing practical-package contract.
        group_warning = None
        if valid_group:
            units = {row.get("unit") for row in rows}
            package = selections[0].get("observed_package")
            if len(units) == 1:
                unit = next(iter(units))
                size = _package_quantity(package, unit)
                if size is not None:
                    required = sum(
                        (_read_fraction(row["quantity"], positive=True) for row in rows),
                        Fraction(0),
                    )
                    coverage = shared["package_count"] * size
                    valid_group = coverage >= required
                    if coverage > 2 * required and not any(
                            re.search(r"\b(?:drained|avrent)\b", row.get("item", ""), re.I) for row in rows):
                        group_warning = {"reason": "oversized_package", "unit": unit,
                            "required": _fraction_json(required), "coverage": _fraction_json(coverage),
                            "next": "Review a smaller pack or explain the surplus across the shared requirements."}
        if not valid_group:
            for row in rows:
                if isinstance(row, dict) and row.get("status") == "selected":
                    row["status"] = "needs_input"
                    row.pop("selection", None)
            unresolved.append({
                "reason": "shared_package_group_unavailable",
                "requirement_ids": list(members),
                "candidate_ref": reference,
            })
            continue
        owner = min(members)
        allocation = {
            **deepcopy(shared),
            "candidate_ref": reference,
            "owner_requirement_id": owner,
        }
        for row, selection in zip(rows, selections):
            selection["shared_package_allocation"] = deepcopy(allocation)
            selection["counts_toward_cart_and_totals"] = row["requirement_id"] == owner
            if group_warning and row["requirement_id"] == owner:
                selection.setdefault("quantity_warnings", []).append(group_warning)
        allocated_refs.add(reference)

    # An exact SKU selected for several compatible requirements is one stock
    # allocation. Recalculate against their combined quantity so per-line
    # rounding cannot overbuy it. Explicit cross-unit culinary allocations
    # use the shared_package path above.
    selected_ref_owners: dict[str | int, list[dict[str, Any]]] = {}
    for row in planned:
        selection = row.get("selection") if isinstance(row, Mapping) else None
        products = selection.get("products") if isinstance(selection, Mapping) else None
        if row.get("status") == "selected" and isinstance(products, list) and len(products) == 1:
            reference = products[0].get("product_ref")
            if _valid_product_ref(reference):
                selected_ref_owners.setdefault(reference, []).append(row)
    for reference, rows in selected_ref_owners.items():
        if len(rows) < 2 or reference in allocated_refs:
            continue
        members = tuple(sorted(row["requirement_id"] for row in rows))
        group_approvals = [approvals[row["requirement_id"]] for row in rows]
        if any(
            approval.get("candidate_refs") != [reference]
            or any(key in approval for key in ("package_count", "max_excess", "shared_package"))
            for approval in group_approvals
        ):
            continue
        units = {row.get("unit") for row in rows}
        if len(units) != 1:
            continue
        unit = next(iter(units))
        products = []
        for row in rows:
            observed = row.get("observation", {}).get("products", [])
            matches = [product for product in observed if product.get("product_ref") == reference]
            if len(matches) != 1:
                products = []
                break
            product = deepcopy(matches[0])
            product.pop("candidate_approval", None)
            products.append(product)
        if not products or len({canonical(_without_presentation(product)) for product in products}) != 1:
            continue
        required = sum(
            (_read_fraction(row["quantity"], positive=True) for row in rows),
            Fraction(0),
        )
        combined_requirement = {
            "item": " + ".join(row["item"] for row in rows),
            "quantity": _fraction_json(required),
            "unit": unit,
        }
        combined_observation = {"products": [products[0]]}
        combined_approval = {"candidate_refs": [reference]}
        combined, reason, _eligible = _select_requirement(
            combined_requirement, combined_observation, combined_approval,
        )
        if reason == "candidate_price_or_eligibility_unresolved" and price_mode == "estimate":
            combined = _estimated_single_product(
                combined_requirement, combined_observation, combined_approval,
            )
            reason = None if combined is not None else reason
        if reason is not None or combined is None:
            continue
        combined["products"][0]["dietary_assessments"] = deepcopy(
            rows[0]["selection"]["products"][0].get("dietary_assessments", [])
        )
        combined["surplus_quantity"] = (
            None if combined["coverage"] is None
            else _fraction_json(_read_fraction(combined["coverage"]) - required)
        )
        owner = min(members)
        allocation = {
            "source": "internal_shared_allocation",
            "requirement_ids": list(members),
            "candidate_ref": reference,
            "package_count": combined["package_count"],
            "quantity_basis": "combined_compatible_requirement_quantities",
            "combined_required": _fraction_json(required),
            "unit": unit,
            "owner_requirement_id": owner,
        }
        for row in rows:
            row["selection"] = deepcopy(combined)
            row["selection"]["shared_package_allocation"] = deepcopy(allocation)
            row["selection"]["counts_toward_cart_and_totals"] = row["requirement_id"] == owner
        allocated_refs.add(reference)

    # Complex reuse (mixed dimensions, different observed facts, multiple
    # selected SKUs or explicit per-line counts) stays reviewable and unresolved.
    for reference in reused_refs - allocated_refs:
        rows = [
            row for row in planned
            if row.get("status") == "selected"
            and any(product.get("product_ref") == reference for product in row.get("selection", {}).get("products", []))
        ]
        if len(rows) < 2:
            continue
        for row in rows:
            row["status"] = "needs_input"
            row.pop("selection", None)
            unresolved.append({
                "requirement_id": row["requirement_id"],
                "item": row["item"],
                "reason": "candidate_ref_reused_across_requirements",
            })

    # Shared allocations expose the selection on every requirement for review,
    # while exactly one deterministic owner contributes packages and money.
    merchandise = deposit = payable = packages = 0
    exact_known_minimum = 0
    estimated_merchandise = False
    payable_known = True
    excess = Fraction(0)
    for row in planned:
        selection = row.get("selection") if isinstance(row, Mapping) else None
        if not isinstance(selection, Mapping) or selection.get("counts_toward_cart_and_totals") is False:
            continue
        merchandise += selection["merchandise_ore"]
        selection_has_estimate = any(
            product.get("price_status") == "estimate"
            for product in selection.get("products", [])
        )
        estimated_merchandise = estimated_merchandise or selection_has_estimate
        for product in selection.get("products", []):
            if product.get("price_status") != "estimate":
                exact_known_minimum += product["merchandise_ore"]
                if isinstance(product.get("mandatory_deposit_ore"), int):
                    exact_known_minimum += product["mandatory_deposit_ore"]
        if selection["total_payable_ore"] is None:
            payable_known = False
        else:
            deposit += selection["mandatory_deposit_ore"]
            payable += selection["total_payable_ore"]
        packages += selection["package_count"]
        if selection["excess_score"] is not None:
            excess += _read_fraction(selection["excess_score"])
    stock_covers_menu = bool(menu.get("available_ingredients")) and any(
        recipe.get("shopping_requirements") for collection in ("dishes", "salads") for recipe in menu[collection]
    )
    status = "prepared" if (requirements or ingredient_decisions or stock_covers_menu) and not unresolved else "needs_input"
    coverage_kinds = {
        r.get("selection", {}).get("coverage_status")
        for r in planned if r.get("selection", {}).get("coverage_status") not in {None, "exact"}
    }
    estimated_coverage = bool(coverage_kinds)
    search_semantics = sorted({
        row["observation"]["scope"]["semantics"] for row in planned
        if isinstance(row.get("observation", {}).get("scope"), Mapping)
        and isinstance(row["observation"]["scope"].get("semantics"), str)
    })
    plan: dict[str, Any] = {
        "product_plan_version": PRODUCT_PLAN_VERSION,
        "provider": provider,
        "binding": deepcopy(dict(binding)),
        "hard_product_constraints": hard_constraints,
        "ingredient_decisions": deepcopy(ingredient_decisions or []),
        **({"available_ingredients": deepcopy(menu["available_ingredients"])} if menu.get("available_ingredients") else {}),
        "budget_ore": budget_ore,
        "price_mode": price_mode,
        "coverage_status": (
            "practical_estimate" if coverage_kinds == {"practical_estimate"}
            else "variable_weight_estimate" if coverage_kinds and all(
                str(kind).startswith("variable_weight_") for kind in coverage_kinds
            ) else "estimated" if estimated_coverage else "exact"
        ),
        "cost_status": "exact_product_payable" if payable_known and status == "prepared" else "merchandise_estimate_only" if status == "prepared" else "unresolved",
        "status": status,
        "scope": {
            "search_semantics": search_semantics[0] if len(search_semantics) == 1 else "mixed_bounded" if search_semantics else "not_observed",
            "candidate_semantics": "exact_selected_refs_per_requirement",
            "maximum_requirements_per_read_slice": MAX_REQUIREMENTS,
            "maximum_candidates_per_requirement": MAX_CANDIDATES_PER_REQUIREMENT,
            "maximum_combinations_per_requirement": MAX_COMBINATIONS,
        },
        "requirements": planned,
        "unresolved_requirements": unresolved,
        "comparison_claim": (
            f"best dietary fit, then lowest verified total payable amount among the approved, exactly priced candidates observed for {len(requirements)} bounded {provider.upper()} searches"
            if status == "prepared" and payable_known and not estimated_coverage else None
        ),
        "excluded_costs": ["delivery", "cart_level_bags", "cart_level_fees", "checkout_price_drift"],
    }
    exact_floor_exceeded = budget_ore is not None and exact_known_minimum > budget_ore
    if exact_floor_exceeded and status != "prepared":
        plan["budget_status"] = "exceeded"
        plan["unresolved_requirements"].append({
            "reason": "product_budget_exceeded", "budget_ore": budget_ore,
            "known_minimum_ore": exact_known_minimum, "total_payable_ore": None,
        })
    if status == "prepared":
        plan["totals"] = {
            "merchandise_ore": merchandise,
            "mandatory_deposit_ore": deposit if payable_known else None,
            "total_payable_ore": payable if payable_known else None,
            "excess_score": None if estimated_coverage else _fraction_json(excess),
            "package_count": packages,
        }
        if budget_ore is not None:
            plan["merchandise_budget_review"] = {
                "policy": "advisory_estimate", "merchandise_ore": merchandise,
                "comparison": "above" if merchandise > budget_ore else "at" if merchandise == budget_ore else "below",
                "payable_verified": payable_known and not estimated_merchandise,
            }
        plan["budget_status"] = (
            "not_set" if budget_ore is None
            else "exceeded" if exact_floor_exceeded
            else "unverified" if estimated_merchandise
            else "unverified" if not payable_known
            else "exceeded" if merchandise + deposit > budget_ore
            else "within_budget"
        )
        if plan["budget_status"] == "exceeded":
            plan["status"] = "needs_input"
            plan["unresolved_requirements"].append({"reason": "product_budget_exceeded", "budget_ore": budget_ore, "known_minimum_ore": exact_known_minimum, "total_payable_ore": payable if payable_known else None})
    partial_digest = partial_product_plan_digest(plan)
    if partial_digest is not None and status != "prepared":
        plan["partial_product_plan_digest"] = partial_digest
    plan["product_plan_digest"] = product_plan_digest(plan)
    return plan


def validate_product_plan(value: Any, supplied_digest: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise HouseholdError("apply needs the complete server-returned product_plan")
    plan = deepcopy(dict(value))
    digest = plan.get("product_plan_digest")
    if (
        not isinstance(supplied_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", supplied_digest)
        or digest != supplied_digest or product_plan_digest(plan) != supplied_digest
    ):
        raise HouseholdError("product_plan payload or digest changed")
    if plan.get("product_plan_version") != PRODUCT_PLAN_VERSION or plan.get("status") != "prepared":
        raise HouseholdError("only one complete prepared product_plan can be applied")
    return plan


def cart_requirements(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    quantities: dict[str | int, dict[str, Any]] = {}
    for requirement in plan.get("requirements", []):
        selection = requirement.get("selection") if isinstance(requirement, Mapping) else None
        if not isinstance(selection, Mapping):
            raise HouseholdError("prepared product plan has an incomplete selection")
        if selection.get("counts_toward_cart_and_totals") is False:
            continue
        for product in selection.get("products", []):
            if not isinstance(product, Mapping):
                raise HouseholdError("prepared product plan product is invalid")
            reference = product.get("product_ref")
            quantity = product.get("quantity")
            name = product.get("name")
            if (
                not _valid_product_ref(reference) or not isinstance(name, str) or not name
                or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1
            ):
                raise HouseholdError("prepared product plan product is invalid")
            current = quantities.setdefault(reference, {"product_id": reference, "product_name": name, "quantity": 0})
            if current["product_name"] != name:
                raise HouseholdError("prepared product plan product name conflicts")
            current["quantity"] += quantity
    return [quantities[reference] for reference in sorted(quantities, key=_ref_sort_key)]


def partial_cart_requirements(plan: Mapping[str, Any], supplied_digest: Any) -> list[dict[str, Any]]:
    digest = partial_product_plan_digest(plan)
    if (
        not isinstance(supplied_digest, str)
        or re.fullmatch(r"[a-f0-9]{64}", supplied_digest) is None
        or digest != supplied_digest
        or plan.get("partial_product_plan_digest") != supplied_digest
    ):
        raise HouseholdError("partial product selection or digest changed")
    selected_plan = {
        "requirements": [
            requirement for requirement in plan.get("requirements", [])
            if isinstance(requirement, Mapping) and requirement.get("status") == "selected"
        ]
    }
    requirements = cart_requirements(selected_plan)
    if not requirements:
        raise HouseholdError("partial apply needs at least one selected product requirement")
    return requirements

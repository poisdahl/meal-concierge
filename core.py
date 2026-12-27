"""Small, private-state core for one Hermes meal-planning household."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import unicodedata
from typing import Any, Callable, Iterator, Mapping
from zoneinfo import ZoneInfo
from web_recipes import DEFAULT_WEB_SEARCH, validate_web_search
from dietary_guidance import NORWEGIAN_PRESET


def contains_line_controls(value: str) -> bool:
    """Controls that cannot be part of a single-line name or identifier."""
    return any(
        unicodedata.category(ch) in {"Cc", "Cs", "Zl", "Zp"}
        or unicodedata.bidirectional(ch) in {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}
        for ch in value
    )


class HouseholdError(RuntimeError):
    pass


class CheckoutPreconditionError(HouseholdError):
    """Checkout stopped before the final provider control was dispatched."""


class CancellationPreconditionError(HouseholdError):
    """Cancellation stopped before the final provider control was dispatched."""


# Native hosts bind their own journals to the common household format. Promote
# only managed households that actually write evidence a v15 reader ignores.
STATE_VERSION = 15
MANAGED_RECOVERY_STATE_VERSION = 16
CHECKOUT_EVIDENCE_STATE_VERSION = 17
UNATTRIBUTED_CLOSURE_STATE_VERSION = 18


def current_household_format(state: Mapping[str, Any]) -> bool:
    version = state.get("version")
    if type(version) is not int:
        return False
    if version == STATE_VERSION:
        return "requires_managed_recovery" not in state
    if state.get("requires_managed_recovery") is not True:
        return False
    provider = state.get("provider")
    return ((version == MANAGED_RECOVERY_STATE_VERSION and provider in ("oda", "mathem", "meny"))
            or (version == CHECKOUT_EVIDENCE_STATE_VERSION and provider in ("oda", "mathem"))
            or (version == UNATTRIBUTED_CLOSURE_STATE_VERSION and provider == "oda"))


def require_managed_recovery_reader(state: dict[str, Any]) -> None:
    """Raise the minimum reader in the same transaction as the first managed journal.

    Earlier runtimes reject higher versions on open. Keep the marker even
    after reconciliation, as later receipts can still prevent a duplicate.
    """
    if not current_household_format(state) or state.get("provider") not in ("oda", "mathem", "meny"):
        raise HouseholdError("managed recovery requires a current store household")
    state.update(version=max(state["version"], MANAGED_RECOVERY_STATE_VERSION), requires_managed_recovery=True)


def require_checkout_evidence_reader(state: dict[str, Any]) -> None:
    """A v16 reader could ignore a retained order and settle a different purchase."""
    if state.get("provider") not in ("oda", "mathem"):
        raise HouseholdError("checkout evidence requires an Oda or Mathem household")
    require_managed_recovery_reader(state)
    state["version"] = max(state["version"], CHECKOUT_EVIDENCE_STATE_VERSION)


def require_unattributed_closure_reader(state: dict[str, Any]) -> None:
    """Protect the full candidate history and duplicate guards after local closure."""
    if state.get("provider") != "oda":
        raise HouseholdError("unattributed checkout closure requires an Oda household")
    require_managed_recovery_reader(state)
    state["version"] = max(state["version"], UNATTRIBUTED_CLOSURE_STATE_VERSION)


RECIPE_SOURCE_IDS = ("internal", "oda", "meny", "mathem")
RETIRED_RECIPE_SOURCES = ("themealdb", "wikibooks")
DEFAULT_RECIPE_SOURCES = {source: source != "mathem" for source in RECIPE_SOURCE_IDS}
# What a household can prefer or use only occasionally. The bank is split into
# its own saved recipes and each installed collection; "store" is the selected
# store's recipes and "web" is recipe-website discovery.
RECIPE_SOURCE_GROUP = re.compile(r"own|store|web|collection:[^\x00-\x1f\x7f]{1,128}")


def _remove_retired_recipe_sources(profile: Mapping[str, Any]) -> None:
    """Drop obsolete runtime switches from loaded state and old installation defaults."""
    recipes = profile.get("recipes")
    if not isinstance(recipes, dict):
        return
    if isinstance(recipes.get("sources"), dict):
        for source in RETIRED_RECIPE_SOURCES:
            recipes["sources"].pop(source, None)
    for field in ("preferred_sources", "occasional_sources"):
        values = recipes.get(field)
        if isinstance(values, list):
            recipes[field] = [value for value in values if value not in RETIRED_RECIPE_SOURCES]


def recipe_source_preference(recipes: Mapping[str, Any], group: str) -> str:
    """preferred, normal or occasional for one source group of the saved profile."""
    if group in recipes.get("preferred_sources", ()):
        return "preferred"
    return "occasional" if group in recipes.get("occasional_sources", ()) else "normal"


def _validate_recipe_source_preferences(recipes: Mapping[str, Any]) -> None:
    preferred, occasional = (recipes.get(field) for field in ("preferred_sources", "occasional_sources"))
    for values in (preferred, occasional):
        if (not isinstance(values, list) or len(values) > 16
                or any(not isinstance(value, str) or RECIPE_SOURCE_GROUP.fullmatch(value) is None for value in values)
                or len(set(values)) != len(values)):
            raise HouseholdError("recipe source preferences must list distinct sources: own, store, web or collection:<pack_id>")
    if len(preferred) + len(occasional) > 16:
        raise HouseholdError("recipe source preferences can name at most 16 sources in total")
    if set(preferred) & set(occasional):
        raise HouseholdError("a recipe source cannot be both preferred and occasional")

RECURRING_DEFINITION_FIELDS = frozenset({
    "meal_mode",
    "dinner_days",
    "dishes",
    "batch_dishes",
    "portions",
    "prepared_portion_range",
    "cook_days",
    "eat_days",
})
RECURRING_MEAL_FIELDS = RECURRING_DEFINITION_FIELDS | {"recurring_batch_accepted"}
RECURRING_PROFILE_UPDATE_GUIDANCE = (
    "use meal_concierge_profile action=update with one changes.meals object containing "
    "meal_mode, dinner_days, dishes, batch_dishes, portions, prepared_portion_range, "
    "cook_days, eat_days and recurring_batch_accepted"
)


DEFAULT_PROFILE: dict[str, Any] = {
    "meals": {
        "dinner_days": 7,
        "people": 2,
        "guest_meals": 0,
        "portions": 2,
        "dishes": 7,
        "batch_dishes": 0,
        "meal_mode": "fresh",
        "prepared_portion_range": [4, 8],
        "recurring_batch_accepted": False,
        "salads": 0,
        "target_active_minutes": [0, 45],
        "maximum_active_minutes": 60,
        "dinner_time": "18:00",
        "cook_days": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        "eat_days": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        "leftovers": "Plan one different dinner for each dinner day; leftovers are optional lunches, not repeated dinners.",
        "storage": ["fridge"],
        "equipment": ["pot", "pan", "oven"],
    },
    "cuisine": {
        "base_style": "Varied weekday cooking",
        "variation": "Use different main ingredients, formats and cuisines across the requested meals.",
        "wanted": [],
        "flavours": [],
        "quality": "Complete, practical recipes with clear ingredients and steps.",
    },
    "diet": {
        "patterns": deepcopy(NORWEGIAN_PRESET),
        "allergies_or_sensitivities": [],
        "rules": [],
        "uncertainty_permissions": [],
        "avoid": [],
        # Optional numeric goals start disabled; existing saved profiles are retained.
        "prioritise": [],
        "fish_grams_per_person": [],
        "minimum_fish_portions": 0,
        "leafy_green_days": [],
        "minimum_legume_dinners": 0,
        "minimum_wholegrain_or_potato_dinners": 0,
        "minimum_vegetable_types": 0,
        "plate": {"vegetables": 0.0, "protein": 0.0, "wholegrain_or_potato": 0.0},
        "nutrition": "",
        "legumes": "",
        "exceptions": [],
    },
    "products": {
        "priority": [
            "dietary restrictions and preferences",
            "ingredient form, cooking suitability and meaningful meal quality",
            "actual need after checking stock",
            "lowest payable total among suitable choices, allowing for waste and shelf life",
            "unit price when the extra quantity can realistically be used",
            "pay more only for a meaningful benefit; explain material price differences",
        ],
        "prefer_value_brands": [],
        "organic": "",
        "local": "",
        "brands": [],
        "offers": "use when compatible with preferences, shelf life and real need",
        "shelf_life": "buy larger packs only when later use or freezing is realistic",
        "processing": "",
    },
    "pantry": {
        "assume": ["salt", "pepper", "cooking oil"],
        "assumptions_accepted": False,
        "review_interval_days": 56,
        "last_reviewed_on": "",
        "confirm_if_stale": True,
        "breakfast_context": [],
        "notes": [],
    },
    "recipes": {
        "repeat_cooldown_weeks": 6,
        "sources": deepcopy(DEFAULT_RECIPE_SOURCES),
        "web_search": deepcopy(DEFAULT_WEB_SEARCH),
        "preferred_sources": [],
        "occasional_sources": [],
    },
}


DEFAULT_SCHEDULE: dict[str, Any] = {
    "enabled": False,
    "weekday": "Thursday",
    "time": "15:00",
    "timezone": "Europe/Oslo",
    "mode": "draft",
    "delivery": {
        "weekday": "Saturday",
        "preferred_end": "15:00",
        "latest_end": "18:00",
        "strategy": "cheapest",
    },
    "maximum_total": None,
    "auto_checkout": False,
    "cron_job_id": None,
}


def valid_email_address(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 254 and re.fullmatch(
        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+",
        value,
    ) is not None


def checkout_payment_settings(value: Any, provider: str) -> dict[str, Any]:
    """Validate the non-secret payment preference at config/setup/state boundaries."""
    if provider == "none":
        if value not in (None, {}):
            raise HouseholdError("checkout payment requires a connected store")
        return {}
    if value is None:
        value = {"method": "vipps" if provider == "meny" else "saved_card"}
    if not isinstance(value, Mapping) or not set(value).issubset({"method", "card_last4"}):
        raise HouseholdError("checkout_payment needs method and optional card_last4 only")
    methods = {"oda": {"saved_card", "vipps"}, "mathem": {"saved_card"}, "meny": {"vipps"}}
    method = value.get("method")
    if not isinstance(method, str) or method not in methods.get(provider, {"saved_card"}):
        raise HouseholdError(f"checkout_payment method is not supported for {provider}")
    last4 = value.get("card_last4")
    if last4 is not None and (method != "saved_card" or provider != "oda" or not isinstance(last4, str) or re.fullmatch(r"[0-9]{4}", last4) is None):
        raise HouseholdError("checkout_payment card_last4 must be four digits for an Oda saved card")
    return {"method": method, "card_last4": last4}


def initial_state(config: Mapping[str, Any]) -> dict[str, Any]:
    profile = deepcopy(DEFAULT_PROFILE)
    schedule = deepcopy(DEFAULT_SCHEDULE)
    if config.get("provider") == "mathem":
        schedule["timezone"] = "Europe/Stockholm"
        profile["recipes"]["sources"].update(oda=False, meny=False, mathem=True)
    if config.get("provider") == "none":
        profile["recipes"]["sources"].update(oda=False, meny=False, mathem=False)
    overrides = deepcopy(config.get("profile_overrides", {}))
    if isinstance(overrides, Mapping):
        _remove_retired_recipe_sources(overrides)
    _merge(profile, overrides)
    validate_profile(profile)
    return {
        "version": STATE_VERSION,
        "household": str(config["household"]),
        "provider": str(config.get("provider") or "oda").casefold(),
        "profile": profile,
        "checkout_payment": checkout_payment_settings(config.get("checkout_payment"), str(config.get("provider") or "oda").casefold()),
        "product_favorites": [],
        "recurring_items": [],
        "schedule": schedule,
        "email_recipient": None,
        "menu": None,
        "cart_plan": None,
        "setup": {
            "version": 1,
            "status": "needs_review",
            "reviewed_at": None,
            "noninteractive_defaults_applied_at": None,
            **({"store_choice": config["initial_store_choice"]}
               if config.get("provider") == "none" and config.get("initial_store_choice") is not None else {}),
        },
        "pending_checkout": None,
        "delivery_selection": None,
        "pending_cancellation": None,
        "order_change": None,
        "email_jobs": [],
        "recipe_delivery": initial_recipe_delivery(),
        "occurrences": {},
        "batch_outcomes": {"sources": {}, "leftovers": {}},
        "planning_feedback": [],
        "menu_planning": {"locks": {}, "history": {}, "retired": {}, "applied": {}, "outcomes": {}, "prepared": {}},
        "recipe_usage": {},
        "recipe_usage_requests": {},
        "order_snapshots": {},
        "order_snapshot_times": {},
        "order_snapshot_providers": {},
        "protected_results": {},
        "protected_requests": {},
    }


def first_store_state(state: Mapping[str, Any], provider: str) -> dict[str, Any]:
    """Prepare one explicit first store connection; installer owns offline publication."""
    if provider not in {"oda", "mathem", "meny"}:
        raise HouseholdError("first store connection requires oda, mathem or meny")
    if state.get("provider") != "none" or state.get("version") != STATE_VERSION:
        raise HouseholdError("first store connection requires current no-store state")
    if any(state.get(key) for key in (
        "cart_plan", "pending_checkout", "pending_cart_change", "pending_cancellation", "order_change",
        "delivery_selection", "pending_delivery_selection", "last_delivery_receipt", "delivery_receipts",
        "order_snapshots", "order_snapshot_providers", "protected_results", "protected_requests",
        "product_favorites", "recurring_items", "email_jobs",
    )):
        raise HouseholdError("no-store state contains store-bound history; first connection cannot reinterpret it")
    result = deepcopy(dict(state))
    result["provider"] = provider
    result["checkout_payment"] = checkout_payment_settings(None, provider)
    result["profile"]["recipes"]["sources"][provider] = True
    for field in ("store_choice", "store_choice_pending", "oda_recipes_reviewed"):
        result["setup"].pop(field, None)
    result["setup"].update(status="needs_review", reviewed_at=None)
    return result


def initial_recipe_delivery(*, legacy_email: bool = False, legacy: bool = False) -> dict[str, Any]:
    return {"preferences": {
        "chat": {"enabled": not legacy, "pdf": True, "images": True, "show_estimate_labels": True},
        "email": {"enabled": legacy_email, "pdf": False, "images": True, "show_estimate_labels": True},
    }, "paused": False, "legacy_email_disabled": False, "jobs": {}}


def _merge(target: dict[str, Any], changes: Mapping[str, Any]) -> None:
    if not isinstance(changes, Mapping):
        raise HouseholdError("changes must be an object")
    for key, value in changes.items():
        if key not in target:
            raise HouseholdError(f"unknown profile field: {key}")
        if isinstance(target[key], dict):
            if not isinstance(value, Mapping):
                raise HouseholdError(f"profile field {key} must be an object")
            _merge(target[key], value)
        else:
            target[key] = deepcopy(value)


def validate_profile(profile: Mapping[str, Any]) -> None:
    """Validate editable household values at the write boundary."""
    def check(value: Any, default: Any, path: str) -> None:
        if path == "recipes.web_search":
            try:
                validate_web_search(value)
            except ValueError as exc:
                raise HouseholdError(str(exc)) from exc
            return
        if isinstance(default, dict):
            if not isinstance(value, Mapping) or set(value) != set(default):
                raise HouseholdError(f"profile {path} has invalid fields")
            for key, child in default.items():
                check(value[key], child, f"{path}.{key}".strip("."))
        elif isinstance(default, bool):
            if not isinstance(value, bool):
                raise HouseholdError(f"profile {path} must be true or false")
        elif isinstance(default, (int, float)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise HouseholdError(f"profile {path} must be a non-negative finite number")
            if isinstance(default, int) and not isinstance(value, int):
                raise HouseholdError(f"profile {path} must be an integer")
        elif isinstance(default, str):
            if not isinstance(value, str) or len(value) > 4000:
                raise HouseholdError(f"profile {path} must be bounded text")
        elif isinstance(default, list):
            if not isinstance(value, list) or len(value) > 100:
                raise HouseholdError(f"profile {path} must be a bounded list")
            if path in {"diet.rules", "diet.uncertainty_permissions"}:
                from dietary_assessment import validate_rules, validate_permissions
                (validate_rules if path == "diet.rules" else validate_permissions)(value)
                return
            if path == "diet.leafy_green_days":
                if value and (len(value) != 2 or any(type(x) is not int or not 0 <= x <= 7 for x in value)
                              or value[0] > value[1]):
                    raise HouseholdError("profile diet.leafy_green_days must be [minimum, maximum] dinner days per week, from 0 to 7")
                return
            if path == "diet.fish_grams_per_person" and not value:
                return
            numeric = path in {"meals.target_active_minutes", "meals.prepared_portion_range", "diet.fish_grams_per_person"}
            if numeric:
                if len(value) != 2 or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or x < 0 for x in value) or value[0] > value[1]:
                    raise HouseholdError(f"profile {path} must be an ordered pair of non-negative numbers")
            elif any(not isinstance(x, str) or not x.strip() or len(x) > 500 for x in value):
                raise HouseholdError(f"profile {path} must contain bounded non-empty text")
    check(profile, DEFAULT_PROFILE, "")
    _validate_recipe_source_preferences(profile["recipes"])
    pantry = profile["pantry"]
    if not 1 <= pantry["review_interval_days"] <= 366:
        raise HouseholdError("pantry review_interval_days must be from 1 to 366")
    if pantry["last_reviewed_on"]:
        try:
            if date.fromisoformat(pantry["last_reviewed_on"]).isoformat() != pantry["last_reviewed_on"]:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise HouseholdError("pantry last_reviewed_on must use YYYY-MM-DD") from exc
    meals = profile["meals"]
    if meals["meal_mode"] not in {"fresh", "batch", "mixed"}:
        raise HouseholdError("meal_mode must be fresh, batch or mixed")
    if any(type(v) is not int or not 1 <= v <= 100 for v in meals["prepared_portion_range"]):
        raise HouseholdError("prepared_portion_range must be integers from 1 to 100")
    if any(not isinstance(value, int) or isinstance(value, bool) for value in meals["target_active_minutes"]) or meals["target_active_minutes"][1] > meals["maximum_active_minutes"]:
        raise HouseholdError("profile active-time targets must be integers within maximum_active_minutes")
    for field, minimum, maximum in (("people", 1, 100), ("portions", 1, 100), ("dinner_days", 0, 7), ("dishes", 0, 31), ("batch_dishes", 0, 31), ("salads", 0, 31), ("guest_meals", 0, 31), ("maximum_active_minutes", 1, 1440)):
        value = meals[field]
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise HouseholdError(f"profile meals.{field} must be an integer from {minimum} to {maximum}")
    days = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
    for field in ("cook_days", "eat_days"):
        values = [x.casefold() for x in meals[field]]
        if len(values) != len(set(values)) or not set(values).issubset(days):
            raise HouseholdError(f"profile meals.{field} must contain distinct weekdays")
    if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", meals["dinner_time"]) is None:
        raise HouseholdError("profile dinner_time must use HH:MM")
    if any(not 0 <= value <= 1 for value in profile["diet"]["plate"].values()):
        raise HouseholdError("profile plate fractions must be between zero and one")


def validate_diet_restriction_change(
    previous: Mapping[str, Any], candidate: Mapping[str, Any], expected: Mapping[str, Any] | None,
) -> None:
    """Guard list replacements against the locked household's current exclusions."""
    from dietary_assessment import text

    before = previous["diet"]
    after = candidate["diet"]
    if expected is not None:
        current = {field: before[field] for field in ("rules", "allergies_or_sensitivities")}
        if expected != current:
            raise HouseholdError("expected_diet_restrictions differs from the current profile. Read settings again before replacing restrictions.")
        return

    def restrictions(diet):
        return {(rule["kind"], text(rule["term"])) for rule in diet["rules"]
                if rule["kind"] in {"allergy", "sensitivity", "never_buy", "allergy_or_sensitivity"}}

    def legacy(diet):
        return {text(term) for term in diet["allergies_or_sensitivities"]}

    if restrictions(before) - restrictions(after) or legacy(before) - legacy(after):
        raise HouseholdError(
            "Keep existing dietary exclusions when adding rules. For an explicitly requested removal, "
            "send expected_diet_restrictions with both current rules and allergies_or_sensitivities lists."
        )


def finalize_recurring_profile_write(
    previous: Mapping[str, Any], candidate: dict[str, Any], *,
    provided_meal_fields: frozenset[str], setup: bool = False,
) -> None:
    """Validate recurring settings only when this write changes their definition."""
    before = previous["meals"]
    meals = candidate["meals"]
    changed = {field for field in RECURRING_MEAL_FIELDS if before[field] != meals[field]}
    acceptance_explicit = "recurring_batch_accepted" in provided_meal_fields
    if not changed and not acceptance_explicit:
        return
    if setup and (
        before["meal_mode"] != "fresh"
        or meals["meal_mode"] != "fresh"
        or before["recurring_batch_accepted"]
        or meals["recurring_batch_accepted"]
    ):
        raise HouseholdError(f"recurring batch settings require one atomic update; {RECURRING_PROFILE_UPDATE_GUIDANCE}")
    if not acceptance_explicit:
        meals["recurring_batch_accepted"] = False
    elif meals["recurring_batch_accepted"]:
        if meals["meal_mode"] == "fresh":
            raise HouseholdError("fresh mode cannot retain accepted recurring batch settings")
        missing = RECURRING_DEFINITION_FIELDS - provided_meal_fields
        if missing:
            raise HouseholdError(
                "recurring_batch_accepted=true requires the complete recurring definition in the same atomic update; "
                f"missing {', '.join(sorted(missing))}; {RECURRING_PROFILE_UPDATE_GUIDANCE}"
            )

    weekdays = {
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6,
    }
    dinner_days = meals["dinner_days"]
    eating = sorted(weekdays[day.casefold()] for day in meals["eat_days"])
    if not 1 <= dinner_days <= 7 or len(eating) < dinner_days:
        raise HouseholdError("recurring settings need one to seven dinner days covered by eat_days")
    eating = eating[:dinner_days]
    mode = meals["meal_mode"]
    if mode == "fresh":
        if meals["recurring_batch_accepted"]:
            raise HouseholdError("fresh mode cannot retain accepted recurring batch settings")
        if meals["dishes"] != dinner_days or meals["batch_dishes"] != 0:
            raise HouseholdError(
                "fresh recurring settings require one dish per dinner day and batch_dishes=0"
            )
        return
    if not meals["recurring_batch_accepted"]:
        return

    cooking_weekdays = {weekdays[day.casefold()] for day in meals["cook_days"]}
    cooking = [day for day in eating if day in cooking_weekdays]
    if not cooking or cooking[0] != eating[0] or len(cooking) != meals["dishes"]:
        raise HouseholdError(
            "accepted recurring cooking days must start on the first eating day and match dishes"
        )
    count = meals["batch_dishes"]
    if not 1 <= count <= len(cooking) or (mode == "batch" and count != len(cooking)):
        raise HouseholdError(
            "accepted recurring batch count must fit cooking days; batch mode requires every dish to be a batch"
        )
    batch_days = {
        day for index, day in enumerate(cooking)
        if any(day < eating_day < (cooking[index + 1] if index + 1 < len(cooking) else 8)
               for eating_day in eating)
    }
    if len(batch_days) != count:
        raise HouseholdError(
            "accepted recurring batch_dishes must match cooking sessions with dependent eating days"
        )


def recurring_schedule(value: Any, today: date) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not set(value).issubset({"every", "unit", "anchor"}):
        raise HouseholdError("recurring item schedule is invalid")
    result = deepcopy(dict(value))
    unit = result.get("unit")
    if result.get("anchor") is None:
        result["anchor"] = today.isoformat() if unit == "days" else today.strftime("%G-W%V") if unit == "weeks" else today.strftime("%Y-%m")
    try:
        due_recurring({"schedule": result}, today)
    except (TypeError, ValueError) as exc:
        raise HouseholdError("recurring item schedule is invalid") from exc
    return result


def _flush_drive_cache(descriptor: int) -> None:
    """Darwin fsync only reaches the drive queue; require its full barrier."""
    if sys.platform == "darwin":
        fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)


def _atomic_json(path: Path, value: Mapping[str, Any], *, compact: bool = False) -> None:
    # Native recovery can reconstruct the exact indented bytes of a prior
    # checkpoint. Only explicitly opted-in household writes use compact JSON.
    layout = {"separators": (",", ":")} if compact else {"indent": 2}
    try:
        encoded = (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, **layout) + "\n").encode()
    except (TypeError, ValueError, UnicodeError) as exc:
        raise HouseholdError("household state contains an invalid JSON value") from exc
    temp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        offset = 0
        while offset < len(encoded):
            written = os.write(descriptor, encoded[offset:])
            if written <= 0:
                raise OSError("state write made no progress")
            offset += written
        os.fsync(descriptor)
        _flush_drive_cache(descriptor)
        # The file sync does not persist the directory entry changed by rename.
        # Linux and macOS support directory fsync; do not silently continue if
        # the filesystem rejects it. Open before replace so an open failure
        # leaves the prior state intact.
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.replace(temp, path)
            # If this fails, replacement may already be visible. Propagate the
            # error without restoring old state or allowing external dispatch.
            os.fsync(directory)
            # Flush the device again after the rename's directory metadata.
            # Keep the same regular-file descriptor; directories need not
            # support F_FULLFSYNC. Unsupported barriers are errors, not success.
            _flush_drive_cache(descriptor)
        finally:
            os.close(directory)
    except BaseException:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(descriptor)


def _normalized_identity(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _legacy_recipe_key(recipe: Mapping[str, Any]) -> str:
    source = recipe.get("source") if isinstance(recipe.get("source"), Mapping) else {}
    if source.get("publisher") and source.get("external_id"):
        return f"source:{_normalized_identity(source['publisher'])}:{_normalized_identity(source['external_id'])}"
    if source.get("url"):
        return f"source-url:{source['url']}"
    ingredients = recipe.get("ingredients") if isinstance(recipe.get("ingredients"), list) else []
    identity = {
        "name": _normalized_identity(recipe.get("name")),
        "ingredients": sorted(
            _normalized_identity(item.get("item") or item.get("name") if isinstance(item, Mapping) else item)
            for item in ingredients
        ),
    }
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return f"content:{hashlib.sha256(encoded).hexdigest()}"


def _menu_digest(menu: Mapping[str, Any]) -> str:
    content = deepcopy(dict(menu))
    for key in ("menu_id", "revision", "digest", "phase", "order_id"):
        content.pop(key, None)
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _upgrade_legacy_menu(menu: dict[str, Any]) -> None:
    for collection in ("dishes", "salads"):
        recipes = menu.get(collection)
        if not isinstance(recipes, list):
            continue
        for recipe in recipes:
            if not isinstance(recipe, dict):
                continue
            source_defaults = {
                "kind": "unknown", "publisher": None, "title": None, "author": None,
                "url": None, "external_id": None, "relationship": "unknown",
            }
            source = recipe.setdefault("source", {})
            if not isinstance(source, dict):
                source = recipe["source"] = {}
            for key, value in source_defaults.items():
                source.setdefault(key, value)
            rights_defaults = {"storage": "full", "license": None, "license_url": None, "credit": None}
            rights = recipe.setdefault("rights", {})
            if not isinstance(rights, dict):
                rights = recipe["rights"] = {}
            for key, value in rights_defaults.items():
                rights.setdefault(key, value)
            recipe.setdefault("recipe_key", _legacy_recipe_key(recipe))
    digest = _menu_digest(menu)
    menu.setdefault("menu_id", f"menu_legacy_{digest[:16]}")
    menu.setdefault("revision", 1)
    menu["digest"] = digest
    menu.setdefault("phase", "draft")


def _add_legacy_usage(state: dict[str, Any], menu: Mapping[str, Any]) -> None:
    keys = [
        recipe.get("recipe_key")
        for collection in ("dishes", "salads")
        for recipe in (menu.get(collection) if isinstance(menu.get(collection), list) else [])
        if isinstance(recipe, Mapping) and recipe.get("recipe_key")
    ]
    state["recipe_usage"].setdefault(menu["menu_id"], {
        "week": menu.get("week"),
        "status": "ordered" if menu.get("phase") == "ordered" else "planned",
        "recipe_keys": keys,
        "cooked_keys": [],
        "not_cooked_keys": [],
        "cooldown_overrides": {},
        "order_id": menu.get("order_id"),
    })


def _validate_product_items(value: Any, field: str) -> None:
    if not isinstance(value, list):
        raise HouseholdError(f"household {field} must be a list")
    for item in value:
        if not isinstance(item, Mapping):
            raise HouseholdError(f"household {field} item must be an object")
        item_key(item)
        product_name = item.get("product_name")
        quantity = item.get("quantity", 1)
        if not isinstance(product_name, str) or not product_name.strip() or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise HouseholdError(f"household {field} item requires a product name and positive integer quantity")


DELIVERY_SLOT_KEYS = {
    "slot_ref", "provider_slot_id", "start_at", "end_at",
    "price_ore", "price_kind", "selected",
}
RFC3339_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?"
    r"(?:Z|[+-](?:(?:0\d|1[0-3]):[0-5]\d|14:00))$"
)


def validate_delivery_slot(value: Any) -> dict[str, Any]:
    """Return one exact, bounded provider-neutral delivery slot."""

    if not isinstance(value, Mapping) or set(value) != DELIVERY_SLOT_KEYS:
        raise HouseholdError("delivery slot does not match the normalized contract")
    slot = dict(value)
    reference = slot.get("slot_ref")
    if not isinstance(reference, str) or not reference or len(reference.encode("utf-8")) > 500:
        raise HouseholdError("delivery slot reference is invalid")
    provider_id = slot.get("provider_slot_id")
    if provider_id is not None and (
        isinstance(provider_id, bool)
        or not isinstance(provider_id, (str, int))
        or len(str(provider_id).encode("utf-8")) > 500
    ):
        raise HouseholdError("delivery provider slot id is invalid")
    timestamps = []
    for field in ("start_at", "end_at"):
        raw = slot.get(field)
        if (
            not isinstance(raw, str)
            or len(raw) > 64
            or RFC3339_TIMESTAMP.fullmatch(raw) is None
        ):
            raise HouseholdError("delivery slot timestamp is invalid")
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HouseholdError("delivery slot timestamp is invalid") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise HouseholdError("delivery slot timestamp must include an offset")
        timestamps.append(parsed)
    if timestamps[1] <= timestamps[0]:
        raise HouseholdError("delivery slot must end after it starts")
    kind = slot.get("price_kind")
    price = slot.get("price_ore")
    if kind not in {"exact", "from", "unavailable"}:
        raise HouseholdError("delivery slot price kind is invalid")
    if kind == "unavailable":
        if price is not None:
            raise HouseholdError("unavailable delivery price must be null")
    elif isinstance(price, bool) or not isinstance(price, int) or price < 0:
        raise HouseholdError("delivery slot price must be non-negative integer ore")
    if not isinstance(slot.get("selected"), bool):
        raise HouseholdError("delivery slot selected state is invalid")
    return slot


def oslo_local_timestamp(day: date, clock: str) -> str:
    """Create an unambiguous Europe/Oslo RFC3339 timestamp."""

    if not isinstance(clock, str) or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock) is None:
        raise HouseholdError("delivery slot local time is invalid")
    hour, minute = (int(part) for part in clock.split(":"))
    naive = datetime(day.year, day.month, day.day, hour, minute)
    zone = ZoneInfo("Europe/Oslo")
    candidates = []
    for fold in (0, 1):
        candidate = naive.replace(tzinfo=zone, fold=fold)
        if candidate.astimezone(ZoneInfo("UTC")).astimezone(zone).replace(tzinfo=None) == naive:
            candidates.append(candidate)
    offsets = {candidate.utcoffset() for candidate in candidates}
    if len(offsets) != 1:
        raise HouseholdError("delivery slot local time is impossible or ambiguous")
    return candidates[0].isoformat()


def delivery_price_display(slot: Mapping[str, Any]) -> str:
    normalized = validate_delivery_slot(slot)
    if normalized["price_kind"] == "unavailable":
        return "pris ikke tilgjengelig"
    amount = normalized["price_ore"]
    whole, remainder = divmod(amount, 100)
    rendered = f"{whole} kr" if remainder == 0 else f"{whole},{remainder:02d} kr"
    return f"fra {rendered}" if normalized["price_kind"] == "from" else rendered


def delivery_candidate_digest(slots: list[Mapping[str, Any]]) -> str:
    normalized = [validate_delivery_slot(slot) for slot in slots]
    if len({slot["slot_ref"] for slot in normalized}) != len(normalized):
        raise HouseholdError("delivery slot references are not unique")
    candidates = sorted(
        ({**slot, "selected": False} for slot in normalized),
        key=lambda slot: slot["slot_ref"].encode("utf-8"),
    )
    encoded = json.dumps(candidates, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def cheapest_delivery_slot(
    slots: list[Mapping[str, Any]],
    *,
    preferred_end: str | None,
    timezone_name: str = "Europe/Oslo",
) -> dict[str, Any]:
    normalized = [validate_delivery_slot(slot) for slot in slots]
    if not normalized:
        raise HouseholdError("no eligible delivery slots are available")
    if any(slot["price_kind"] != "exact" for slot in normalized):
        raise HouseholdError("eligible delivery prices are not all exact")
    preferred_minutes = None
    if preferred_end is not None:
        if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", preferred_end) is None:
            raise HouseholdError("preferred delivery end is invalid")
        preferred_minutes = int(preferred_end[:2]) * 60 + int(preferred_end[3:])

    zone = ZoneInfo(timezone_name)

    def rank(slot: Mapping[str, Any]) -> tuple[Any, ...]:
        end = datetime.fromisoformat(str(slot["end_at"]).replace("Z", "+00:00")).astimezone(zone)
        start = datetime.fromisoformat(str(slot["start_at"]).replace("Z", "+00:00")).astimezone(zone)
        end_minutes = end.hour * 60 + end.minute
        distance = abs(end_minutes - preferred_minutes) if preferred_minutes is not None else 0
        return (slot["price_ore"], distance, start, slot["slot_ref"].encode("utf-8"))

    return deepcopy(min(normalized, key=rank))


def _validate_delivery_selection(value: Any) -> None:
    if value is None:
        return
    required = {"provider", "scope", "origin", "slot", "candidate_digest", "observed_at"}
    if not isinstance(value, Mapping) or set(value) != required:
        raise HouseholdError("household delivery selection observation is invalid")
    if value.get("provider") not in {"oda", "meny", "mathem"} or value.get("origin") not in {"explicit", "cheapest"}:
        raise HouseholdError("household delivery selection observation is invalid")
    scope = value.get("scope")
    if not isinstance(scope, Mapping) or set(scope) != {"cart_id", "order_id", "occurrence"}:
        raise HouseholdError("household delivery selection scope is invalid")
    for identity in scope.values():
        if identity is not None and (not isinstance(identity, str) or not identity or len(identity) > 128):
            raise HouseholdError("household delivery selection scope is invalid")
    validate_delivery_slot(value.get("slot"))
    digest = value.get("candidate_digest")
    if digest is not None and (not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None):
        raise HouseholdError("household delivery candidate digest is invalid")
    observed = value.get("observed_at")
    if not isinstance(observed, str) or len(observed) > 64:
        raise HouseholdError("household delivery selection timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(observed.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HouseholdError("household delivery selection timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HouseholdError("household delivery selection timestamp is invalid")


def _migrate_state(
    state: dict[str, Any],
    config: Mapping[str, Any],
    before_v6: Callable[[Mapping[str, Any]], None] | None = None,
    before_v7: Callable[[Mapping[str, Any]], None] | None = None,
    before_v8: Callable[[Mapping[str, Any]], None] | None = None,
    before_v9: Callable[[Mapping[str, Any]], None] | None = None,
    before_v10: Callable[[Mapping[str, Any]], None] | None = None,
    before_v11: Callable[[Mapping[str, Any]], None] | None = None,
    before_v12: Callable[[Mapping[str, Any]], None] | None = None,
    before_v13: Callable[[Mapping[str, Any]], None] | None = None,
    before_v14: Callable[[Mapping[str, Any]], None] | None = None,
    before_v15: Callable[[Mapping[str, Any]], None] | None = None,
) -> None:
    original_profile = state.get("profile")
    original_recipes = original_profile.get("recipes") if isinstance(original_profile, dict) else None
    missing_web_settings = not isinstance(original_recipes, dict) or "web_search" not in original_recipes
    missing_source_switches = not isinstance(original_recipes, dict) or "sources" not in original_recipes
    reviewed_setup = isinstance(state.get("setup"), dict) and state["setup"].get("status") == "complete"
    version = state.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise HouseholdError("household state version is invalid")
    if version > STATE_VERSION and not current_household_format(state):
        raise HouseholdError("household state is newer than this meal concierge")
    if version <= STATE_VERSION and "requires_managed_recovery" in state:
        raise HouseholdError("managed recovery requires a newer household state version")
    if version >= 6 and "favorites" in state:
        raise HouseholdError("household state contains the retired favorites key")
    if version == 1:
        profile = state.get("profile")
        if not isinstance(profile, dict):
            raise HouseholdError("household profile is invalid")
        profile.setdefault("recipes", deepcopy(DEFAULT_PROFILE["recipes"]))
        state.setdefault("recipe_usage", {})
        state.setdefault("recipe_usage_requests", {})
        state.setdefault("order_snapshots", {})
        state.setdefault("order_snapshot_times", {})
        state.setdefault("protected_results", {})
        state.setdefault("protected_requests", {})
        if not isinstance(state["recipe_usage"], dict) or not isinstance(state["recipe_usage_requests"], dict) or not isinstance(state["order_snapshots"], dict) or not isinstance(state["order_snapshot_times"], dict):
            raise HouseholdError("household recipe lifecycle state is invalid")
        menu = state.get("menu")
        if isinstance(menu, dict):
            _upgrade_legacy_menu(menu)
            _add_legacy_usage(state, menu)
            if menu.get("order_id"):
                state["order_snapshots"].setdefault(str(menu["order_id"]), deepcopy(menu))
        pending = state.get("pending_checkout")
        if isinstance(pending, dict) and isinstance(pending.get("menu"), dict):
            pending_menu = pending["menu"]
            _upgrade_legacy_menu(pending_menu)
            if isinstance(menu, Mapping) and pending_menu.get("digest") == menu.get("digest"):
                pending["menu"] = pending_menu = deepcopy(menu)
            _add_legacy_usage(state, pending_menu)
            pending.setdefault("menu_ref", {
                "menu_id": pending_menu["menu_id"],
                "revision": pending_menu["revision"],
                "digest": pending_menu["digest"],
            })
        recipient = state.get("email_recipient")
        for job in state.get("email_jobs", []):
            if not isinstance(job, dict):
                continue
            snapshot = state["order_snapshots"].get(str(job.get("order_id") or ""))
            if snapshot:
                job.setdefault("menu_snapshot", deepcopy(snapshot))
            if isinstance(recipient, str) and recipient:
                job.setdefault("recipient_snapshot", recipient)
        state["version"] = 2
    if state["version"] == 2:
        bound_provider = str(state.get("provider") or config.get("provider") or "").casefold()
        email_jobs = state.get("email_jobs")
        order_snapshots = state.get("order_snapshots")
        if not isinstance(email_jobs, list) or not isinstance(order_snapshots, dict):
            raise HouseholdError("household recipe lifecycle state is invalid")
        for job in email_jobs:
            if isinstance(job, dict):
                job.setdefault("provider", bound_provider)
        snapshot_providers = state.setdefault("order_snapshot_providers", {})
        if not isinstance(snapshot_providers, dict):
            raise HouseholdError("household order snapshot providers are invalid")
        for order_id, snapshot in order_snapshots.items():
            matching_providers = {
                job.get("provider")
                for job in email_jobs
                if isinstance(job, dict)
                and job.get("order_id") == order_id
                and isinstance(job.get("provider"), str)
                and job.get("provider") in {"oda", "meny", "mathem"}
                and job.get("menu_snapshot") == snapshot
            }
            snapshot_providers.setdefault(
                order_id, next(iter(matching_providers)) if len(matching_providers) == 1 else bound_provider,
            )
        state["version"] = 3
    if state["version"] == 3:
        state.setdefault("cart_plan", None)
        state["version"] = 4
    if state["version"] == 4:
        profile = state.get("profile")
        recipes = profile.get("recipes") if isinstance(profile, dict) else None
        configured = config.get("profile_overrides") if isinstance(config.get("profile_overrides"), Mapping) else {}
        configured_recipes = configured.get("recipes") if isinstance(configured.get("recipes"), Mapping) else {}
        configured_sources = configured_recipes.get("sources") if isinstance(configured_recipes.get("sources"), Mapping) else {}
        if isinstance(recipes, dict) and "sources" not in recipes:
            recipes["sources"] = {**deepcopy(DEFAULT_RECIPE_SOURCES), **deepcopy(dict(configured_sources))}
        state.setdefault("setup", {
            "version": 1,
            "status": "needs_review",
            "reviewed_at": None,
            "noninteractive_defaults_applied_at": None,
        })
        state["version"] = 5
    if version < 5:
        state.setdefault("favorites", [])
    if state["version"] == 5:
        if before_v6 is not None:
            before_v6(state)
        old_items = state.get("favorites")
        _validate_product_items(old_items, "favorites")
        if "product_favorites" in state:
            new_items = state["product_favorites"]
            _validate_product_items(new_items, "product_favorites")
            old_encoded = json.dumps(old_items, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            new_encoded = json.dumps(new_items, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if old_encoded != new_encoded:
                raise HouseholdError("household v5 favorites conflict with product_favorites")
        state["product_favorites"] = deepcopy(old_items)
        del state["favorites"]
        state["version"] = 6
    if state["version"] == 6:
        if version < 6 and "schedule" not in state:
            state["schedule"] = deepcopy(DEFAULT_SCHEDULE)
        schedule = state.get("schedule")
        if version < 6 and isinstance(schedule, dict) and "delivery" not in schedule:
            schedule["delivery"] = deepcopy(DEFAULT_SCHEDULE["delivery"])
        delivery = schedule.get("delivery") if isinstance(schedule, Mapping) else None
        if not isinstance(delivery, dict):
            raise HouseholdError("household v6 delivery preference is invalid")
        if version < 6:
            delivery.pop("strategy", None)
            state.pop("delivery_selection", None)
        if "strategy" in delivery and delivery.get("strategy") != "keep_selected":
            raise HouseholdError("household v6 delivery strategy conflicts with the migration")
        if state.get("delivery_selection") is not None:
            raise HouseholdError("household v6 delivery selection conflicts with the migration")
        if before_v7 is not None:
            before_v7(state)
        delivery["strategy"] = "keep_selected"
        state["delivery_selection"] = None
        state["version"] = 7
    if state["version"] == 7:
        if before_v8 is not None:
            before_v8(state)
        for job in state.get("email_jobs", []):
            if not isinstance(job, dict):
                continue
            automation_key = job.get("automation_key")
            if isinstance(automation_key, str) and re.fullmatch(r"meal-planner-email-[a-f0-9]{16}", automation_key):
                job["automation_key"] = "meal-concierge-email-" + automation_key.rsplit("-", 1)[-1]
                job["automation_protocol"] = 0
        state["version"] = 8
    if state["version"] == 8:
        if "menu_planning" in state:
            raise HouseholdError("household v8 planning metadata conflicts with migration")
        if before_v9 is not None:
            before_v9(state)
        state["menu_planning"] = {"locks": {}, "history": {}, "retired": {}, "applied": {}, "outcomes": {}}
        state["version"] = 9
    if state["version"] == 9:
        if "planning_feedback" in state:
            raise HouseholdError("household v9 feedback conflicts with migration")
        if before_v10 is not None:
            before_v10(state)
        state["planning_feedback"] = []
        state["version"] = 10
    if state["version"] == 10:
        if "batch_outcomes" in state:
            raise HouseholdError("household v10 batch outcomes conflict with migration")
        if before_v11 is not None:
            before_v11(state)
        state["batch_outcomes"] = {"sources": {}, "leftovers": {}}
        state["version"] = 11
    if state["version"] == 11:
        if before_v12 is not None:
            before_v12(state)
        zone = ZoneInfo(str(state.get("schedule", {}).get("timezone") or "Europe/Oslo"))
        today = datetime.now(zone).date()
        for item in state.get("recurring_items", []):
            item["schedule"] = recurring_schedule(item.get("schedule"), today)
        pending = state.get("pending_checkout")
        if isinstance(pending, dict) and pending.get("status") == "awaiting_confirmation" and pending.get("occurrence") and "automatic_checkout" not in pending and state.get("schedule", {}).get("mode") == "cart_ready":
            pending["automatic_checkout"] = False
        state["version"] = 12
    if state["version"] == 12:
        planning = state.get("menu_planning")
        if not isinstance(planning, dict) or set(planning) != {"locks", "history", "retired", "applied", "outcomes"}:
            raise HouseholdError("household v12 planning metadata conflicts with migration")
        if before_v13 is not None:
            before_v13(state)
        planning["prepared"] = {}
        state["version"] = 13
    if state["version"] == 13:
        if before_v14 is not None:
            before_v14(state)
        profile = state.get("profile")
        recipes = profile.get("recipes") if isinstance(profile, Mapping) else None
        if not isinstance(recipes, dict):
            raise HouseholdError("household recipe profile is invalid")
        for field in ("preferred_sources", "occasional_sources"):
            recipes.setdefault(field, [])
        state["version"] = 14
    if state["version"] == 14:
        if before_v15 is not None:
            before_v15(state)
        if isinstance(state.get("profile"), Mapping):
            _remove_retired_recipe_sources(state["profile"])
        state["version"] = 15
    # Additive migration: do not rewrite legacy settings, frozen email jobs or
    # receipts, and never enqueue an occurrence merely by opening old state.
    state["checkout_payment"] = checkout_payment_settings(state.get("checkout_payment", config.get("checkout_payment")), str(state.get("provider") or config.get("provider") or "oda").casefold())
    delivery = state.setdefault("recipe_delivery", initial_recipe_delivery(
        legacy=True, legacy_email=valid_email_address(state.get("email_recipient"))))
    preferences = delivery.get("preferences") if isinstance(delivery, dict) else None
    if not isinstance(preferences, dict):
        raise HouseholdError("recipe delivery preferences are invalid")
    for channel in ("chat", "email"):
        preference = preferences.get(channel)
        if not isinstance(preference, dict):
            raise HouseholdError("recipe delivery preferences are invalid")
        preference.setdefault("show_estimate_labels", True)
    batch = state.get("batch_outcomes")
    if not isinstance(batch, dict) or set(batch) != {"sources", "leftovers"} or any(not isinstance(v,dict) or len(v)>2000 for v in batch.values()):
        raise HouseholdError("household batch outcomes are invalid")
    if not isinstance(state.get("planning_feedback"), list) or len(state["planning_feedback"]) > 500:
        raise HouseholdError("household planning feedback is invalid")
    planning = state.get("menu_planning")
    if not isinstance(planning, dict) or set(planning) != {"locks", "history", "retired", "applied", "outcomes", "prepared"} or any(not isinstance(v, dict) or len(v) > 2000 for v in planning.values()):
        raise HouseholdError("household planning metadata is invalid")
    _validate_product_items(state.get("product_favorites"), "product_favorites")
    state.setdefault("recipe_usage", {})
    state.setdefault("recipe_usage_requests", {})
    state.setdefault("order_snapshots", {})
    state.setdefault("order_snapshot_times", {})
    state.setdefault("order_snapshot_providers", {})
    state.setdefault("protected_results", {})
    state.setdefault("protected_requests", {})
    state.setdefault("cart_plan", None)
    state.setdefault("delivery_selection", None)
    state.setdefault("setup", {
        "version": 1,
        "status": "needs_review",
        "reviewed_at": None,
        "noninteractive_defaults_applied_at": None,
    })
    recipient = state.get("email_recipient")
    if recipient is not None and not valid_email_address(recipient):
        state["email_recipient"] = None
    for job in state.get("email_jobs", []):
        if not isinstance(job, dict):
            continue
        job_provider = job.get("provider")
        if not isinstance(job_provider, str) or job_provider not in {"oda", "meny", "mathem"}:
            job["status"] = "invalid"
        if not isinstance(job.get("order_id"), str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", job["order_id"]) is None:
            job["status"] = "invalid"
        if not valid_email_address(job.get("recipient_snapshot")):
            job.pop("recipient_snapshot", None)
            if job.get("status") in {"pending", "claimed", "sending"}:
                job["status"] = "invalid"
        delivery_date = job.get("delivery_date")
        try:
            canonical_date = date.fromisoformat(delivery_date).isoformat() if isinstance(delivery_date, str) else None
        except ValueError:
            canonical_date = None
        if canonical_date != delivery_date:
            job["status"] = "invalid"
    profile = state.get("profile")
    if not isinstance(profile, dict):
        raise HouseholdError("household profile is invalid")
    for section, fields in (("meals", ("meal_mode", "prepared_portion_range", "recurring_batch_accepted", "equipment")), ("diet", ("rules", "uncertainty_permissions")), ("pantry", ("assumptions_accepted", "review_interval_days", "last_reviewed_on"))):
        for field in fields:
            profile[section].setdefault(field, deepcopy(DEFAULT_PROFILE[section][field]))
    profile.setdefault("recipes", deepcopy(DEFAULT_PROFILE["recipes"]))
    recipe_profile = profile.get("recipes")
    if not isinstance(recipe_profile, dict):
        raise HouseholdError("household recipe profile is invalid")
    recipe_profile.setdefault("web_search", deepcopy(DEFAULT_WEB_SEARCH))
    if missing_web_settings and reviewed_setup:
        recipe_profile["web_search"]["enabled"] = False
        state["setup"]["status"] = "needs_review"
    _validate_recipe_source_preferences(recipe_profile)
    try:
        validate_web_search(recipe_profile["web_search"])
    except ValueError as exc:
        raise HouseholdError(str(exc)) from exc
    cooldown = recipe_profile.get("repeat_cooldown_weeks")
    if isinstance(cooldown, bool) or not isinstance(cooldown, int) or not 0 <= cooldown <= 260:
        raise HouseholdError("repeat cooldown must be an integer from zero to 260 weeks")
    sources = recipe_profile.setdefault("sources", deepcopy(DEFAULT_RECIPE_SOURCES))
    if missing_source_switches and reviewed_setup:
        recipe_profile["sources"] = sources = {key: key == "internal" for key in RECIPE_SOURCE_IDS}
        state["setup"]["status"] = "needs_review"
    if isinstance(sources, dict) and set(sources) == set(RECIPE_SOURCE_IDS) - {"mathem"}:
        sources["mathem"] = False
    if (
        not isinstance(sources, dict)
        or set(sources) != set(RECIPE_SOURCE_IDS)
        or any(not isinstance(sources[source], bool) for source in RECIPE_SOURCE_IDS)
    ):
        raise HouseholdError("recipe sources must name the supported sources as true or false")
    setup = state.get("setup")
    if not isinstance(setup, dict) or setup.get("version") != 1 or setup.get("status") not in {"needs_review", "complete"}:
        raise HouseholdError("household first-run setup state is invalid")
    if "store_choice" in setup and setup["store_choice"] not in ("none", "oda", "meny", "mathem"):
        raise HouseholdError("unknown household store choice")
    for field in ("store_choice_pending", "oda_recipes_reviewed"):
        if field in setup and type(setup[field]) is not bool:
            raise HouseholdError("household setup review flag is invalid")
    for field in ("reviewed_at", "noninteractive_defaults_applied_at"):
        if setup.get(field) is not None and (not isinstance(setup[field], str) or len(setup[field]) > 100):
            raise HouseholdError("household first-run setup timestamp is invalid")
    if not isinstance(state["recipe_usage"], dict) or not isinstance(state["recipe_usage_requests"], dict) or not isinstance(state["order_snapshots"], dict) or not isinstance(state["order_snapshot_times"], dict) or not isinstance(state["order_snapshot_providers"], dict) or not isinstance(state["protected_results"], dict) or not isinstance(state["protected_requests"], dict):
        raise HouseholdError("household recipe lifecycle state is invalid")
    if any(
        not isinstance(provider, str) or provider not in {"oda", "meny", "mathem"}
        for provider in state["order_snapshot_providers"].values()
    ):
        raise HouseholdError("household order snapshot providers are invalid")
    schedule = state.get("schedule")
    delivery = schedule.get("delivery") if isinstance(schedule, Mapping) else None
    if (
        not isinstance(delivery, Mapping)
        or not set(delivery).issubset({"weekday", "preferred_end", "latest_end", "strategy"})
        or delivery.get("strategy") not in {"keep_selected", "cheapest"}
    ):
        raise HouseholdError("household delivery preference is invalid")
    _validate_delivery_selection(state.get("delivery_selection"))
    cart_plan = state.get("cart_plan")
    if cart_plan is not None:
        if not isinstance(cart_plan, dict) or cart_plan.get("provider") not in {"oda", "meny", "mathem"}:
            raise HouseholdError("household cart plan is invalid")
        if cart_plan.get("status") not in {"active", "needs_input", "ordered"}:
            raise HouseholdError("household cart plan status is invalid")
        if not isinstance(cart_plan.get("menu_ref"), dict):
            raise HouseholdError("household cart plan menu is invalid")
        mappings = (
            cart_plan.get("product_names"), cart_plan.get("baseline_quantities"),
            cart_plan.get("required_quantities"), cart_plan.get("added_quantities"),
            cart_plan.get("last_synced_quantities"),
        )
        if not all(isinstance(value, dict) for value in mappings):
            raise HouseholdError("household cart plan quantities are invalid")
        names, *quantity_maps = mappings
        # Earlier complete removals could leave an unnamed pair of zeroes.
        # Only that inert pair is repairable. Never infer a name or ownership
        # for a live, required or explicitly allocated product.
        remove_empty_cart_entries(cart_plan)
        for product_id in set().union(*(value.keys() for value in mappings)):
            if item_key({"product_id": product_id}) != product_id:
                raise HouseholdError("household cart plan product identity is invalid")
            if not isinstance(names.get(product_id), str) or not names[product_id].strip():
                raise HouseholdError("household cart plan product name is invalid")
            for values in quantity_maps:
                quantity = values.get(product_id, 0)
                if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0 or quantity > 1_000_000:
                    raise HouseholdError("household cart plan quantity is invalid")
        extra_ids = cart_plan.get("start_as_extra_product_ids")
        if not isinstance(extra_ids, list) or not set(extra_ids).issubset(cart_plan["baseline_quantities"]):
            raise HouseholdError("household cart plan starting-quantity mode is invalid")
        for key in ("last_synced_digest", "approved_cart_digest", "pending_cart_digest"):
            digest = cart_plan.get(key)
            if digest is not None and (not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None):
                raise HouseholdError("household cart plan digest is invalid")


def remove_empty_cart_entries(plan: dict[str, Any]) -> None:
    baseline = plan["baseline_quantities"]
    added = plan["added_quantities"]
    if not isinstance(plan.get("supplemental_quantities", {}), dict) or not isinstance(plan.get("start_as_extra_product_ids"), list):
        return
    for key in (baseline.keys() & added.keys()) - plan["product_names"].keys():
        if (type(baseline[key]) is int and baseline[key] == 0
                and type(added[key]) is int and added[key] == 0
                and key not in plan["required_quantities"]
                and key not in plan.get("supplemental_quantities", {})
                and key not in plan["last_synced_quantities"]
                and key not in plan.get("start_as_extra_product_ids", [])
                and item_key({"product_id": key}) == key):
            del baseline[key], added[key]


class StateStore:
    def __init__(self, directory: Path | str, config: Mapping[str, Any], *, compact_writes: bool = False):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.directory, 0o700)
        self.path = self.directory / "state.json"
        self.lock_path = self.directory / "state.lock"
        self.config = dict(config)
        self._compact_writes = False
        from runtime_rollback import note_runtime_open
        note_runtime_open(self.directory)
        if not self.path.exists():
            _atomic_json(self.path, initial_state(self.config))
        configured_provider = str(self.config.get("provider") or "oda").casefold()
        with self.locked() as state:
            source_version = state.get("version", 1)
            if (
                not isinstance(source_version, bool)
                and isinstance(source_version, int)
                and source_version in {1, 2, 3, 4}
            ):
                backup = self.directory / f"state-v{source_version}.backup.json"
                if not backup.exists():
                    _atomic_json(backup, state)
            def backup_v5(value: Mapping[str, Any]) -> None:
                backup = self.directory / "state-v5.backup.json"
                if not backup.exists():
                    _atomic_json(backup, value)

            def backup_v6(value: Mapping[str, Any]) -> None:
                if source_version != 6:
                    return
                backup = self.directory / "state-v6.backup.json"
                if not backup.exists():
                    _atomic_json(backup, value)

            def backup_v7(value: Mapping[str, Any]) -> None:
                if source_version != 7:
                    return
                backup = self.directory / "state-v7.backup.json"
                if not backup.exists():
                    _atomic_json(backup, value)

            def backup_v8(value: Mapping[str, Any]) -> None:
                if source_version != 8:
                    return
                backup = self.directory / "state-v8.backup.json"
                if not backup.exists():
                    _atomic_json(backup, value)

            def backup_v9(value: Mapping[str, Any]) -> None:
                if source_version != 9:
                    return
                backup = self.directory / "state-v9.backup.json"
                if not backup.exists():
                    _atomic_json(backup, value)

            def backup_v10(value: Mapping[str, Any]) -> None:
                if source_version != 10:
                    return
                backup = self.directory / "state-v10.backup.json"
                if not backup.exists():
                    _atomic_json(backup, value)

            def backup_v11(value: Mapping[str, Any]) -> None:
                if source_version == 11:
                    backup = self.directory / "state-v11.backup.json"
                    if not backup.exists():
                        _atomic_json(backup, value)

            def backup_v12(value: Mapping[str, Any]) -> None:
                if source_version == 12:
                    backup = self.directory / "state-v12.backup.json"
                    if not backup.exists():
                        _atomic_json(backup, value)

            def backup_v13(value: Mapping[str, Any]) -> None:
                if source_version == 13:
                    backup = self.directory / "state-v13.backup.json"
                    if not backup.exists():
                        _atomic_json(backup, value)

            def backup_v14(value: Mapping[str, Any]) -> None:
                if source_version == 14:
                    backup = self.directory / "state-v14.backup.json"
                    if not backup.exists():
                        _atomic_json(backup, value)

            _migrate_state(
                state,
                self.config,
                before_v6=backup_v5,
                before_v7=backup_v6,
                before_v8=backup_v7,
                before_v9=backup_v8,
                before_v10=backup_v9,
                before_v11=backup_v10,
                before_v12=backup_v11,
                before_v13=backup_v12,
                before_v14=backup_v13,
                before_v15=backup_v14,
            )
            state_household = state.get("household")
            configured_household = str(self.config["household"])
            if state_household is None:
                state["household"] = configured_household
            elif state_household != configured_household:
                raise HouseholdError(
                    f"household state belongs to {state_household}; use a separate state directory for {configured_household}"
                )
            state_provider = state.get("provider")
            if state_provider is None:
                state["provider"] = configured_provider
            elif state_provider != configured_provider:
                raise HouseholdError(
                    f"household state belongs to provider {state_provider}; use a separate state directory for {configured_provider}"
                )
            from history_retention import track_changes
            track_changes(state)
        # Initialization and schema migrations keep their original encoding.
        self._compact_writes = compact_writes

    @contextmanager
    def locked(self, *, readonly: bool = False) -> Iterator[dict[str, Any]]:
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH if readonly else fcntl.LOCK_EX)
            def number(value):
                parsed = float(value)
                if not math.isfinite(parsed):
                    raise HouseholdError("household state contains an invalid JSON value")
                return parsed
            try:
                state = json.loads(self.path.read_text(encoding="utf-8"), parse_float=number, parse_constant=number)
            except (OSError, json.JSONDecodeError) as exc:
                raise HouseholdError("household state is unreadable") from exc
            if readonly:
                # Each read already owns a freshly decoded object. It cannot
                # alias persisted state, and no mutation comparison is needed.
                yield state
                return
            from history_retention import snapshot_activity, track_changes
            activity = snapshot_activity(state)
            try:
                before = json.dumps(state, ensure_ascii=False, sort_keys=True, allow_nan=False)
            except (TypeError, ValueError, UnicodeError) as exc:
                raise HouseholdError("household state contains an invalid JSON value") from exc
            yield state
            try:
                after = json.dumps(state, ensure_ascii=False, sort_keys=True, allow_nan=False)
            except (TypeError, ValueError, UnicodeError) as exc:
                raise HouseholdError("household state contains an invalid JSON value") from exc
            if before != after:
                try:
                    track_changes(state, before=activity)
                except (TypeError, ValueError, UnicodeError) as exc:
                    raise HouseholdError("household state contains an invalid JSON value") from exc
                if self._compact_writes:
                    _atomic_json(self.path, state, compact=True)
                else:
                    _atomic_json(self.path, state)
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def read(self) -> dict[str, Any]:
        with self.locked(readonly=True) as state:
            return state

    def update_profile(
        self, changes: Mapping[str, Any], *, expected_diet_restrictions: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.locked() as state:
            previous = state["profile"]
            candidate = deepcopy(previous)
            _merge(candidate, changes)
            pantry_changes = changes.get("pantry", {})
            if "assume" in pantry_changes and candidate["pantry"]["assume"] != previous["pantry"]["assume"] and "assumptions_accepted" not in pantry_changes:
                candidate["pantry"]["assumptions_accepted"] = False
                candidate["pantry"]["last_reviewed_on"] = ""
            validate_profile(candidate)
            validate_diet_restriction_change(previous, candidate, expected_diet_restrictions)
            meal_changes = changes.get("meals") if isinstance(changes, Mapping) else None
            finalize_recurring_profile_write(
                previous,
                candidate,
                provided_meal_fields=frozenset(meal_changes) if isinstance(meal_changes, Mapping) else frozenset(),
            )
            state["profile"] = candidate
            if state["provider"] == "none" and "oda" in changes.get("recipes", {}).get("sources", {}):
                state["setup"]["oda_recipes_reviewed"] = True
            return deepcopy(candidate)

    def reset_profile(self, paths: list[str] | None = None, *, include_previous: bool = False) -> dict[str, Any]:
        if (not isinstance(paths, list) or not 1 <= len(paths) <= 100
                or any(not isinstance(path, str) or not path or len(path) > 100 for path in paths)
                or len(set(paths)) != len(paths) or ("*" in paths and paths != ["*"])):
            raise HouseholdError("reset requires explicit profile paths; use ['*'] only to reset the whole profile")
        reset_all = paths == ["*"]
        defaults = initial_state(self.config)["profile"]
        with self.locked() as state:
            previous = state["profile"]
            candidate = deepcopy(previous)
            previous_values = {}
            if reset_all:
                candidate = defaults
                previous_values["*"] = deepcopy(previous)
            else:
                for path in paths:
                    parts = path.split(".")
                    source: Any = defaults
                    target: Any = candidate
                    original: Any = previous
                    for part in parts[:-1]:
                        if not isinstance(source, dict) or part not in source or not isinstance(target, dict) or part not in target:
                            raise HouseholdError(f"unknown profile field: {path}")
                        source, target = source[part], target[part]
                        original = original[part]
                    if not isinstance(source, dict) or parts[-1] not in source or not isinstance(target, dict):
                        raise HouseholdError(f"unknown profile field: {path}")
                    previous_values[path] = deepcopy(original[parts[-1]])
                    target[parts[-1]] = deepcopy(source[parts[-1]])
            if candidate["pantry"]["assume"] != previous["pantry"]["assume"]:
                candidate["pantry"]["assumptions_accepted"] = False
                candidate["pantry"]["last_reviewed_on"] = ""
            validate_profile(candidate)
            finalize_recurring_profile_write(
                previous,
                candidate,
                provided_meal_fields=(
                    RECURRING_MEAL_FIELDS if reset_all else
                    frozenset(path.removeprefix("meals.") for path in paths if path.startswith("meals."))
                ),
            )
            state["profile"] = candidate
            return ({"profile": deepcopy(candidate), "previous_values": previous_values}
                    if include_previous else deepcopy(candidate))


def mask_email(value: str | None) -> str | None:
    if not value or "@" not in value:
        return None
    local, domain = value.rsplit("@", 1)
    return f"{local[:1]}***@{domain[:1]}***.{domain.rsplit('.', 1)[-1]}"


def item_key(item: Mapping[str, Any]) -> str:
    product_id = str(item.get("product_id") or "").strip()
    is_meny_path = (
        len(product_id) <= 512
        and re.fullmatch(r"/varer/(?!kampanjer/)[A-Za-z0-9._~%/-]+-\d{4,14}", product_id) is not None
        and ".." not in product_id
        and "//" not in product_id
    )
    if not product_id.isdigit() and not is_meny_path:
        raise HouseholdError("product_id must be an Oda/Mathem number or MENY product path")
    return product_id


def put_item(items: list[dict[str, Any]], value: Mapping[str, Any]) -> list[dict[str, Any]]:
    product_id = item_key(value)
    product_name = str(value.get("product_name") or "").strip()
    quantity = value.get("quantity", 1)
    if not product_name or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise HouseholdError("product name and positive integer quantity are required")
    normalized = {"product_id": product_id, "product_name": product_name, "quantity": quantity}
    if value.get("product_url"):
        normalized["product_url"] = str(value["product_url"])
    for optional in ("label", "schedule", "last_fulfilled_on"):
        if optional in value:
            normalized[optional] = deepcopy(value[optional])
    return sorted([entry for entry in items if item_key(entry) != product_id] + [normalized], key=item_key)


def remove_item(items: list[dict[str, Any]], product_id: str) -> list[dict[str, Any]]:
    wanted = item_key({"product_id": product_id})
    return [entry for entry in items if item_key(entry) != wanted]


def due_recurring(item: Mapping[str, Any], when: date) -> bool:
    schedule = item.get("schedule")
    if not isinstance(schedule, Mapping):
        raise HouseholdError("recurring item schedule is missing")
    every = schedule.get("every", 1)
    unit = schedule.get("unit")
    if isinstance(every, bool) or not isinstance(every, int) or every < 1 or unit not in {"days", "weeks", "months"}:
        raise HouseholdError("recurring interval is invalid")
    if unit == "days":
        return when >= recurring_due_on(item)
    anchor = schedule.get("anchor")
    if unit == "weeks":
        if anchor is None:
            anchor_date = when - timedelta(days=when.weekday())
        else:
            match = re.fullmatch(r"(\d{4})-W(\d{2})", str(anchor))
            if not match:
                raise HouseholdError("weekly anchor must use YYYY-Www")
            anchor_date = date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)
        current = when - timedelta(days=when.weekday())
        return (current - anchor_date).days >= 0 and ((current - anchor_date).days // 7) % every == 0
    if anchor is None:
        anchor_year, anchor_month = when.year, when.month
    else:
        match = re.fullmatch(r"(\d{4})-(\d{2})", str(anchor))
        if not match or not 1 <= int(match.group(2)) <= 12:
            raise HouseholdError("monthly anchor must use YYYY-MM")
        anchor_year, anchor_month = int(match.group(1)), int(match.group(2))
    delta = (when.year - anchor_year) * 12 + when.month - anchor_month
    return delta >= 0 and delta % every == 0


def recurring_due_on(item: Mapping[str, Any]) -> date:
    """Elapsed schedules stay due until a confirmed purchase fulfills them."""
    schedule = item["schedule"]
    try:
        anchor = date.fromisoformat(schedule["anchor"])
        last = item.get("last_fulfilled_on")
        return date.fromisoformat(last) + timedelta(days=schedule.get("every", 1)) if last else anchor
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise HouseholdError("elapsed recurring dates must use YYYY-MM-DD") from exc


def pantry_review(profile: Mapping[str, Any], when: date) -> dict[str, Any]:
    """A periodic conversation prompt, never an inferred shopping requirement."""
    pantry = profile["pantry"]
    accepted = pantry.get("assumptions_accepted") is True
    reviewed = pantry.get("last_reviewed_on")
    next_review = (date.fromisoformat(reviewed) + timedelta(days=pantry["review_interval_days"])) if reviewed else None
    due = accepted and bool(pantry["assume"]) and pantry["confirm_if_stale"] and (next_review is None or when >= next_review)
    return {
        "assumptions_accepted": accepted, "assume": deepcopy(pantry["assume"]),
        "review_due": bool(due), "next_review_on": next_review.isoformat() if next_review else None,
        "guidance": "During normal shopping, ask once whether any accepted basics need restocking; due does not mean missing." if due else
                    "Ordinary quantities of accepted basics need no repeated stock question; ask about unusually large needs, unsuitable types or reported low stock." if accepted else
                    "The suggested basics are not confirmed stock. Offer the list once and record the user's choice before relying on it.",
    }


def masked_status(state: Mapping[str, Any], integration: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "state_version": state["version"],
        "household": state["household"],
        "integration": dict(integration),
        "auto_checkout": state["schedule"]["auto_checkout"],
        "schedule": deepcopy(state["schedule"]),
        "email_recipient": mask_email(state.get("email_recipient")),
        "product_favorites_count": len(state["product_favorites"]),
        "recurring_items": len(state["recurring_items"]),
        "menu_phase": (state.get("menu") or {}).get("phase"),
        "menu_id": (state.get("menu") or {}).get("menu_id"),
        "cart_plan_status": (state.get("cart_plan") or {}).get("status"),
        "pending_checkout_status": (state.get("pending_checkout") or {}).get("status"),
        "pending_cancellation_status": (state.get("pending_cancellation") or {}).get("status"),
        "order_change_status": (state.get("order_change") or {}).get("status"),
        "configuration_status": (state.get("setup") or {}).get("status"),
        "recipe_sources": deepcopy((state.get("profile") or {}).get("recipes", {}).get("sources", {})),
    }


def cart_contents(cart: Mapping[str, Any], *, require_quantities: bool = False) -> dict[str, Any]:
    """Normalize observed cart lines independently of unavailable checkout amounts."""
    raw_lines: list[Any] = []
    groups = cart.get("groups")
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, Mapping) or not isinstance(group.get("items"), list):
                raise HouseholdError("Cart group is invalid")
            raw_lines.extend(group["items"])
    elif isinstance(cart.get("items"), list):
        raw_lines = list(cart["items"])
    else:
        raise HouseholdError("Cart items are unavailable")

    lines = []
    for item in raw_lines:
        if not isinstance(item, Mapping):
            raise HouseholdError("Cart line is invalid")
        product = item.get("product") if isinstance(item.get("product"), Mapping) else item
        quantity = item.get("quantity", None if require_quantities else 1)
        try:
            numeric_quantity = float(quantity)
        except (TypeError, ValueError, OverflowError):
            numeric_quantity = math.nan
        if (
            isinstance(quantity, bool)
            or not isinstance(quantity, (int, float))
            or not math.isfinite(numeric_quantity)
            or numeric_quantity < 1
            or numeric_quantity > 1_000_000
            or not numeric_quantity.is_integer()
        ):
            raise HouseholdError("Cart quantity is invalid")
        lines.append({
            "product_id": str(product.get("id") or product.get("product_id") or ""),
            "name": str(product.get("name") or product.get("product_name") or ""),
            "quantity": int(numeric_quantity),
            "price": item.get("totalGrossAmount", item.get("price", product.get("price"))),
        })
    if require_quantities:
        units = sum(line["quantity"] for line in lines)
        for key in ("productQuantityCount", "count"):
            if key in cart and (type(cart[key]) is not int or cart[key] != units):
                raise HouseholdError("Cart count is inconsistent with its product quantities")
    return {"items": lines}


def money_cents(value: Any) -> int | None:
    """Round nonnegative provider totals to the nearest cent, ties to even."""
    if (isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal))
            or isinstance(value, str) and "_" in value):
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            return None
        rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    except (ValueError, InvalidOperation):
        return None
    cents = int(rounded * 100)
    # Checkout totals also cross the JavaScript safe-integer boundary.
    return cents if cents <= 2**53 - 1 else None


def cart_summary(cart: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize supported provider carts with strict checkout amount validation."""
    lines = cart_contents(cart)["items"]
    total = cart.get("totalGrossAmount", cart.get("total", cart.get("subtotal")))
    total_minor = money_cents(total.replace(",", ".") if isinstance(total, str) else total)
    if total_minor is None:
        raise HouseholdError("Cart total is unavailable")
    numeric_total = total_minor / 100
    # The public summary stores a JSON number. Preserve the verified cents on reread.
    if money_cents(numeric_total) != total_minor:
        raise HouseholdError("Cart total is unavailable")
    slot = cart.get("deliverySlot", cart.get("delivery"))
    if isinstance(slot, Mapping):
        delivery = {
            "slot_id": slot.get("id", slot.get("slot_id")),
            "display": slot.get("name", slot.get("display")),
            "address": cart.get("deliveryAddress"),
            "unattended": cart.get("isUnattendedDelivery"),
        }
    else:
        delivery = None
    result = {
        "items": lines,
        "count": cart.get("productQuantityCount", cart.get("count")),
        "total": numeric_total,
        "delivery": delivery,
    }
    raw_amounts = cart.get("amounts")
    if raw_amounts is None and "totalGrossAmount" in cart:
        breakdown = cart.get("totalBreakdown")
        amount_keys = {"subtotal", "deliveryFee", "productDiscounts", "couponDiscount",
                       "bottleDeposit", "packaging", "surcharge", "total"}
        # Only the observed complete provider shape establishes an itemization.
        if (isinstance(breakdown, Mapping) and amount_keys <= breakdown.keys()
                and not set(breakdown) - amount_keys - {"surchargeThresholdDescription"}
                and all(breakdown[key] is not None for key in amount_keys)):
            try:
                values = {}
                for key in amount_keys:
                    raw = breakdown[key]
                    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
                        raise ValueError("invalid amount")
                    value = Decimal(str(raw))
                    if not value.is_finite() or (value > 0 if key in {"productDiscounts", "couponDiscount"} else value < 0):
                        raise ValueError("invalid amount")
                    values[key] = value
                if (values["total"] != Decimal(str(total))
                        or sum(value for key, value in values.items() if key != "total") != values["total"]):
                    raise HouseholdError("provider cart breakdown total is inconsistent")
            except (InvalidOperation, ValueError) as exc:
                raise HouseholdError("provider cart breakdown amounts are invalid") from exc
            raw_amounts = {
                "product_subtotal": float(values["subtotal"]),
                "delivery_price": float(values["deliveryFee"]),
                "discounts": float(values["productDiscounts"] + values["couponDiscount"]),
                "deposits": float(values["bottleDeposit"]),
                "bags": float(values["packaging"]),
                "other_fees": {"small_order_surcharge": float(values["surcharge"])},
                "provider_total": numeric_total,
            }
    if raw_amounts is not None:
        amount_keys = {
            "product_subtotal", "delivery_price", "discounts",
            "deposits", "bags", "other_fees", "provider_total",
        }
        if not isinstance(raw_amounts, Mapping) or set(raw_amounts) != amount_keys:
            raise HouseholdError("provider checkout amounts are invalid")
        amounts: dict[str, Any] = {}
        for key in amount_keys:
            amount = raw_amounts.get(key)
            if key == "provider_total":
                if type(amount) not in (int, float) or money_cents(amount) != total_minor:
                    raise HouseholdError("provider checkout total is inconsistent")
                amounts[key] = numeric_total
            elif key == "other_fees":
                if amount is None:
                    amounts[key] = None
                    continue
                if not isinstance(amount, Mapping):
                    raise HouseholdError("provider checkout amounts are invalid")
                if not amount or len(amount) > 20:
                    raise HouseholdError("provider checkout amounts are invalid")
                named_fees: dict[str, float] = {}
                for name, value in amount.items():
                    if (
                        not isinstance(name, str)
                        or not name.strip()
                        or len(name.encode("utf-8")) > 200
                        or isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(float(value))
                        or float(value) < 0
                    ):
                        raise HouseholdError("provider checkout amounts are invalid")
                    normalized_name = " ".join(name.split())
                    if normalized_name in named_fees:
                        raise HouseholdError("provider checkout amounts are invalid")
                    named_fees[normalized_name] = float(value)
                amounts[key] = named_fees
            elif amount is None:
                amounts[key] = None
            elif isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(float(amount)):
                raise HouseholdError("provider checkout amounts are invalid")
            else:
                numeric_amount = float(amount)
                if (key == "discounts" and numeric_amount > 0) or (
                    key != "discounts" and numeric_amount < 0
                ):
                    raise HouseholdError("provider checkout amounts are invalid")
                amounts[key] = numeric_amount
        result["amounts"] = amounts
    elif "totalGrossAmount" in cart:
        result["amounts"] = {
            "product_subtotal": None,
            "delivery_price": None,
            "discounts": None,
            "deposits": None,
            "bags": None,
            "other_fees": None,
            "provider_total": numeric_total,
        }
    return result
